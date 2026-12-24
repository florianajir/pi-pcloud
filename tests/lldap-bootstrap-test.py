#!/usr/bin/env python3
"""Who scripts/lldap-bootstrap.py puts in LLDAP's `admin` group: its `admin`
account while the group is empty, and nobody once it has a member. LLDAP is a
stand-in on loopback, which refuses a call as the real one does: with a 200."""

import json
import sys
import tempfile
from pathlib import Path

from testlib import JsonStub, check, exit_and_stderr, finish, load_script, serve

bootstrap = load_script("lldap-bootstrap.py")
pilib = sys.modules["pilib"]

PASSWORD, TOKEN = "rotated", "token"


class Lldap(JsonStub):
    """Its sign-in and its GraphQL API, over {group: members}."""

    groups, writes, refused = {}, [], ""

    def do_POST(self):
        request = json.loads(self.body())
        if self.path == "/auth/simple/login":
            accepted = request == {"username": "admin", "password": PASSWORD}
            self.answer(200 if accepted else 401, {"token": TOKEN} if accepted else "Authentication error")
        elif self.headers["Authorization"] != f"Bearer {TOKEN}":
            self.answer(401, "Unauthorized")
        else:
            self.answer(200, self.graphql(request["query"], request["variables"]))

    def graphql(self, query, variables):
        names = list(self.groups)
        if self.refused and self.refused in query:
            return {"data": None, "errors": [{"message": f"{self.refused} refused"}]}
        if "createGroup" in query:
            self.writes.append("create")
            self.groups[variables["name"]] = []
            return {"data": {"createGroup": {"id": len(names), "users": []}}}
        if "addUserToGroup" in query:
            self.writes.append("add")
            self.groups[names[variables["group"]]].append(variables["user"])
            return {"data": {"addUserToGroup": {"ok": True}}}
        return {
            "data": {
                "groups": [
                    {"id": names.index(name), "displayName": name, "users": [{"id": user} for user in users]}
                    for name, users in self.groups.items()
                ]
            }
        }


def run(groups, refused=""):
    """main() on an LLDAP with these groups: its status, its messages, the
    writes it made and the groups it leaves."""
    Lldap.groups = {name: list(users) for name, users in groups.items()}
    Lldap.writes, Lldap.refused = [], refused
    status, messages = exit_and_stderr(bootstrap.main)
    return status, messages, Lldap.writes, Lldap.groups


def main():
    work = tempfile.TemporaryDirectory()
    secret = Path(work.name) / "authelia-config" / "secrets" / "ldap_password"
    secret.parent.mkdir(parents=True)
    secret.write_text(PASSWORD)
    pilib.resolve_data_location_path = lambda: Path(work.name)
    pilib.LLDAP = serve(Lldap)
    bootstrap.wait_for_health = lambda _container: True

    status, _, writes, left = run({"lldap_admin": ["admin"]})
    check(
        (status, writes, left) == (0, ["create", "add"], {"lldap_admin": ["admin"], "admin": ["admin"]}),
        f"a missing group is created, with LLDAP's admin in it: {status} {writes} {left}",
    )

    status, messages, writes, left = run(left)
    check((status, messages, writes) == (0, "", []), f"a second start does nothing: {status} {messages} {writes}")

    status, _, writes, left = run({"admin": [], "family": ["alice"]})
    check(
        (status, writes, left) == (0, ["add"], {"admin": ["admin"], "family": ["alice"]}),
        f"an empty group gets LLDAP's admin, and no other group changes: {status} {writes} {left}",
    )

    status, _, writes, left = run({"admin": ["alice"]})
    check(
        (status, writes, left) == (0, [], {"admin": ["alice"]}),
        f"a group with a member stays as it is: {status} {writes} {left}",
    )

    for refused in ("createGroup", "addUserToGroup"):
        status, messages, _, _ = run({}, refused)
        check(
            status == 1 and f"{refused} refused" in messages,
            f"the hook fails when LLDAP refuses {refused}, and says why: {status} {messages}",
        )

    secret.write_text("outdated")
    status, messages, writes, _ = run({})
    check(
        status == 1 and "401" in messages and writes == [],
        f"the hook fails when LLDAP refuses the sign-in: {status} {messages}",
    )

    finish()


if __name__ == "__main__":
    main()
