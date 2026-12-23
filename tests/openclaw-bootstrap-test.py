#!/usr/bin/env python3
"""openclaw-bootstrap.py when the memory indexes cannot be rebuilt or the
family room's calendar set up: the gateway comes back and every other step
still runs, then the script fails. CI's stack boot depends on that status to
refuse an image whose memory command or calendar sharing changed.

And who the family room's calendar is shared with, against a stand-in for
Nextcloud."""

import json
import re
import subprocess
import tempfile
from pathlib import Path

from testlib import check, exit_and_stderr, finish, load_script

bootstrap = load_script("openclaw-bootstrap.py")


def run_main(reindex_status, calendar_ready=True):
    """main() with a memory scope that changed: (exit status, the steps taken)."""
    steps = []

    def step(name, result=None):
        return lambda *_args, **_kwargs: steps.append(name) or result

    def docker(*args):
        steps.append(f"docker {args[0]}")
        return subprocess.CompletedProcess(args, 0, "", "")

    with tempfile.TemporaryDirectory() as work:
        stubs = {
            "data_dir": lambda: Path(work),
            "docker": docker,
            "stop_gateway": step("stop", True),
            "run_reindex": step("reindex", subprocess.CompletedProcess([], reindex_status, "", "refused")),
            "memory_scope": lambda: "scope",
            "get_env_value": lambda _key: "test.local",
            "assistant_matrix_password": lambda: "unused",
            "assistant_people": list,
            "fix_ownership": lambda _path: None,
            "ensure_household_rules": step("rules"),
            "ensure_nextcloud_app_passwords": step("nextcloud"),
            "ensure_family_calendar": lambda _people: steps.append("calendar") or calendar_ready,
            "ensure_assistant_rooms": step("rooms"),
            **{
                name: lambda *_args: False
                for name in ("ensure_plugins", "ensure_bot_account", "sync_from_lldap", "ensure_family_room")
            },
            "runs_stale_config": lambda: False,
        }
        for name, stub in stubs.items():
            setattr(bootstrap, name, stub)
        bootstrap.pilib.wait_for_container = bootstrap.pilib.wait_for_health = lambda *_args: True
        status, _ = exit_and_stderr(bootstrap.main)
        return status, steps, (Path(work) / bootstrap.MEMORY_SCOPE_FILE).exists()


class FakeNextcloud:
    """The family calendar's CalDAV answers, and the writes it was sent."""

    ACCOUNTS = ("alice@example.com", "bob@example.com", "Carol@example.com")

    def __init__(self):
        self.shares, self.writes = None, []

    def __call__(self, secret, method, body):
        if secret != "app-password":
            return 401, ""
        if method == "PROPFIND":
            return (404, "") if self.shares is None else (207, self.invites())
        self.writes.append(method)
        if method == "MKCALENDAR":
            self.shares = {}
            return 201, ""
        for verb, account, rest in re.findall(
            r"<oc:(set|remove)><d:href>principal:principals/users/([^<]+)</d:href>(.*?)</oc:", body
        ):
            if verb == "remove":
                del self.shares[account]
            elif account in self.ACCOUNTS:
                self.shares[account] = "read-write" in rest
        return 200, ""

    def invites(self):
        users = "".join(
            f"<oc:user><d:href>principal:principals/users/{account}</d:href>"
            f"<oc:access><oc:{'read-write' if can_write else 'read'}/></oc:access></oc:user>"
            for account, can_write in self.shares.items()
        )
        return f"<d:multistatus {bootstrap.XMLNS}><oc:invite>{users}</oc:invite></d:multistatus>"


def check_family_calendar():
    def person(name, email):
        return {"id": name, "agent": name, "email": email}

    everyone = [
        person("alice", "alice@example.com"),
        person("bob", "bob@example.com"),
        person("carol", "carol@example.com"),
        person("newcomer", "newcomer@example.com"),
        person("deleted", "deleted@example.com"),
    ]
    with tempfile.TemporaryDirectory() as work:
        secrets = Path(work) / "secrets"
        secrets.mkdir()
        # newcomer has not signed in to Nextcloud yet.
        for agent in ("family", "alice", "bob", "carol", "deleted"):
            (secrets / agent).write_text("app-password", encoding="utf-8")
        (Path(work) / "family-room.json").write_text(json.dumps({"room_id": "!family"}), encoding="utf-8")
        nextcloud = FakeNextcloud()
        bootstrap.data_dir = lambda: Path(work)
        bootstrap.assistant_secret_dir = lambda _plugin: secrets
        bootstrap.pilib.container_is_running = lambda _name: True
        bootstrap.family_calendar = nextcloud

        def run(people):
            nextcloud.writes.clear()
            return bootstrap.ensure_family_calendar(people), list(nextcloud.writes)

        both = {"alice@example.com": True, "bob@example.com": True}
        result = run(everyone[:2] + everyone[3:4])
        check(result == (True, ["MKCALENDAR", "POST"]), f"the calendar is created, then shared: {result}")
        check(nextcloud.shares == both, f"with everyone who has a Nextcloud account: {nextcloud.shares}")
        result = run(everyone[:2])
        check(result == (True, []), f"a second run writes nothing: {result}")
        nextcloud.shares["bob@example.com"] = False
        run(everyone[:2])
        check(nextcloud.shares == both, f"a read-only share is made writable again: {nextcloud.shares}")
        nextcloud.shares["Carol@example.com"] = True
        result = run(everyone[:3])
        check(result == (True, []), f"an account spelled in another case is left alone: {result}")
        run(everyone[1:3])
        check("alice@example.com" not in nextcloud.shares, f"someone gone from LLDAP loses it: {nextcloud.shares}")
        result = run(everyone[1:3] + everyone[4:])
        check(result == (True, ["POST"]), f"an account Nextcloud no longer has does not fail the run: {result}")
        result = run([])
        check(result == (True, []), f"an empty people list unshares nothing: {result}")
        (secrets / "family").write_text("revoked", encoding="utf-8")
        result = run(everyone)
        check(result == (False, []), f"a refused app password is reported: {result}")


def main():
    # First: run_main() replaces the function it tests.
    check_family_calendar()
    everything = ["stop", "reindex", "docker start", "rules", "nextcloud", "calendar", "rooms"]
    status, steps, recorded = run_main(reindex_status=0)
    check(status == 0 and recorded, f"a rebuilt index is recorded and succeeds: exit {status}, recorded {recorded}")
    check(steps == everything, f"the steps around a rebuild: {steps}")
    status, steps, recorded = run_main(reindex_status=1)
    check(status == 1, f"a refused rebuild fails the bootstrap: exit {status}")
    check(not recorded, "a refused rebuild leaves the scope unrecorded, so the next start retries")
    check(steps == everything, f"a refused rebuild skips no other step: {steps}")
    status, steps, _ = run_main(reindex_status=0, calendar_ready=False)
    check(status == 1, f"a calendar that cannot be set up fails the bootstrap: exit {status}")
    check(steps == everything, f"a calendar that cannot be set up skips no other step: {steps}")
    finish()


if __name__ == "__main__":
    main()
