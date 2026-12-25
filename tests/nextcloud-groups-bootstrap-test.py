#!/usr/bin/env python3
"""The families scripts/nextcloud-groups-bootstrap.py copies from LLDAP to
Nextcloud, before it hides them from each other: a doubt about LLDAP's answer
takes nobody out of a group, and a failure leaves sharing open. Nextcloud is a
stand-in for the occ commands the hook runs, LLDAP one for its answer."""

import json
import re
from subprocess import CompletedProcess

from testlib import ROOT, check, exit_and_stderr, finish, load_script

hook = load_script("nextcloud-groups-bootstrap.py")

ASSISTANT = hook.FAMILY_NEXTCLOUD_ACCOUNT
PEOPLE = ["Ann@example.com", "ben@example.com", "cleo@example.com", "zoe@example.com", ASSISTANT, "admin"]
FAMILIES = {
    "admin": ["ann@example.com"],
    "app-nextcloud": ["cleo@example.com"],
    "household": ["ann@example.com", "ben@example.com", "unseen@example.com"],
    "family-test": ["Cleo@example.com"],
}
COPIED = {"household": ["Ann@example.com", "ben@example.com", ASSISTANT], "family-test": ["cleo@example.com"]}


class Nextcloud:
    """Its accounts, groups and sharing setting, behind occ."""

    def __init__(self, groups=None, refuses=""):
        self.groups = {"admin": ["admin"], **{name: list(users) for name, users in (groups or {}).items()}}
        self.setting = None
        self.refuses = refuses
        self.writes = []

    def docker(self, *args):
        assert args[:4] == ("exec", hook.CONTAINER, "php", "occ"), args
        command, *arguments = args[4:]
        if command == self.refuses:
            return CompletedProcess(args, 1, "", f"{command} refused")
        return CompletedProcess(args, 0, getattr(self, command.replace(":", "_"))(*arguments) or "", "")

    def user_list(self, *_options):
        return json.dumps({name: name for name in PEOPLE})

    def group_list(self, *_options):
        return json.dumps(self.groups)

    def group_add(self, name):
        self.writes.append(f"create {name}")
        self.groups[name] = []

    def group_adduser(self, name, *accounts):
        self.writes.append(f"add to {name}")
        self.groups[name] += accounts

    def group_removeuser(self, name, *accounts):
        self.writes.append(f"remove from {name}")
        self.groups[name] = [account for account in self.groups[name] if account not in accounts]

    def config_app_get(self, *arguments):
        return f"{self.setting or arguments[-1].partition('=')[2]}\n"

    def config_app_set(self, *arguments):
        self.writes.append("share within groups")
        self.setting = arguments[-1].partition("=")[2]


def run(nextcloud, families):
    """main() with that answer from LLDAP, an exception being one it raises:
    its status and its messages."""

    def answer(*_args):
        if isinstance(families, Exception):
            raise families
        return {
            "groups": [
                {
                    "displayName": name,
                    "users": [{"id": email.split("@")[0].lower(), "email": email} for email in emails],
                }
                for name, emails in families.items()
            ]
        }

    hook.pilib.container_is_running = lambda _name: True
    hook.pilib.wait_for_health = lambda _name: True
    hook.docker, hook.lldap_sign_in, hook.lldap_graphql = nextcloud.docker, lambda: "token", answer
    return exit_and_stderr(hook.main)


def families_of(nextcloud):
    return {name: sorted(users) for name, users in nextcloud.groups.items() if name != "admin"}


def check_copies():
    nextcloud = Nextcloud()
    status, messages = run(nextcloud, FAMILIES)
    check(status == 0, f"a first start succeeds: {messages}")
    seen = families_of(nextcloud)
    check(seen == COPIED, f"the families alone are copied, whatever the case, with the assistant at home: {seen}")
    check(nextcloud.groups["admin"] == ["admin"], f"Nextcloud's admins stay as they are: {nextcloud.groups['admin']}")
    check(nextcloud.setting == "yes", "people then share within their groups")
    check(nextcloud.writes[-1] == "share within groups", f"which comes last: {nextcloud.writes}")

    nextcloud.writes.clear()
    seen = (*run(nextcloud, FAMILIES), nextcloud.writes)
    check(seen == (0, "", []), f"the next start writes nothing and says nothing: {seen}")

    moved = {**FAMILIES, "household": ["ann@example.com"], "family-test": ["ben@example.com", "cleo@example.com"]}
    run(nextcloud, moved)
    seen = families_of(nextcloud)
    wanted = {"household": ["Ann@example.com", ASSISTANT], "family-test": ["ben@example.com", "cleo@example.com"]}
    check(seen == wanted, f"someone moved in LLDAP moves in Nextcloud: {seen}")

    run(nextcloud, {**moved, "family-test": []})
    check(families_of(nextcloud)["family-test"] == [], "a family that LLDAP names empty loses its members")

    nextcloud = Nextcloud({"family-old": ["cleo@example.com", "zoe@example.com"], "friends": ["ben@example.com"]})
    run(nextcloud, FAMILIES)
    seen = families_of(nextcloud)
    check(seen["family-old"] == ["zoe@example.com"], f"a family gone from LLDAP loses who has another there: {seen}")
    check(seen["friends"] == ["ben@example.com"], f"and a group that is no family keeps everyone: {seen}")


def check_doubts():
    # What lldap-bootstrap.py makes of a household that was deleted or emptied.
    nextcloud = Nextcloud(COPIED)
    run(nextcloud, {"household": ["admin@example.com"], "family-test": ["ben@example.com"]})
    seen = families_of(nextcloud)
    wanted = {"household": ["Ann@example.com", ASSISTANT], "family-test": ["ben@example.com"]}
    check(seen == wanted, f"a household LLDAP lost keeps who has no other family: {seen}")

    answers = {
        "an LLDAP that does not answer": hook.CurlError([], 7, "connection refused"),
        "an LLDAP without a household": {"family-test": ["cleo@example.com"]},
        "an LLDAP whose household is empty": {**FAMILIES, "household": []},
    }
    for case, answer in answers.items():
        nextcloud = Nextcloud(COPIED)
        status, messages = run(nextcloud, answer)
        check(status == 1 and "ERROR" in messages, f"{case} fails the hook: {status} {messages}")
        check(not nextcloud.writes, f"{case} changes nothing in Nextcloud: {nextcloud.writes}")

    for command in ("user:list", "group:list", "group:add", "group:adduser"):
        nextcloud = Nextcloud(refuses=command)
        status, messages = run(nextcloud, FAMILIES)
        check(status == 1 and command in messages, f"occ refusing {command} fails the hook: {status} {messages}")
        check(nextcloud.setting is None, f"{command} refused, so someone may miss their group: sharing stays open")

    nextcloud = Nextcloud(COPIED, refuses="config:app:set")
    status, _ = run(nextcloud, FAMILIES)
    check(status == 1, "occ refusing the sharing setting fails the hook")


def check_sign_in_agrees():
    """What a sign-in lets in, by the filter of the other hook."""
    text = (ROOT / "scripts/nextcloud-oidc-bootstrap.sh").read_text(encoding="utf-8")
    pattern = re.search(r"--group-whitelist-regex='/(.+)/'", text)[1]
    for name in ("household", "family-test", "app-nextcloud", "family-", "households", "my-family-test"):
        copied, let_in = bool(hook.FAMILY.fullmatch(name)), bool(re.search(pattern, name))
        check(copied == let_in, f"{name}: the hook copies it ({copied}) as a sign-in lets it in ({let_in})")
    check(re.search(pattern, "admin"), "a sign-in still follows LLDAP's `admin`")


def main():
    check_copies()
    check_doubts()
    check_sign_in_agrees()
    finish()


if __name__ == "__main__":
    main()
