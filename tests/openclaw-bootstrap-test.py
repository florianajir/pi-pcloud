#!/usr/bin/env python3
"""openclaw-bootstrap.py when a step is refused: the gateway comes back and
every other step still runs, then the script fails. CI's stack boot depends on
that status to refuse an image whose commands or API changed.

And who the family room's calendar is shared with, against a stand-in for
Nextcloud."""

import json
import re
import subprocess
import tempfile
from pathlib import Path
from unittest import mock
from urllib.parse import unquote

from testlib import check, exit_and_stderr, finish, load_script

bootstrap = load_script("openclaw-bootstrap.py")
CurlError = bootstrap.CurlError


def run_main(reindex_status, refused=(), rooms=True, nextcloud=True):
    """main() with a memory scope that changed, Nextcloud's container up and
    the steps in `refused` failing: (exit status, the steps taken)."""
    steps = []
    bootstrap.FAILURES.clear()

    def step(name, result=None):
        def run(*_args, **_kwargs):
            steps.append(name)
            if name in refused:
                bootstrap.fail(f"{name} refused")
            return result

        return run

    def docker(*args):
        steps.append(f"docker {args[0]}")
        return subprocess.CompletedProcess(args, 0, "", "")

    with tempfile.TemporaryDirectory() as work:
        stubs = {
            "assistant_data_dir": lambda: Path(work),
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
            "ensure_family_collections": step("calendar"),
            "ensure_assistant_rooms": step("rooms", ({}, rooms)),
            "sync_from_lldap": step("people", False),
            "delete_departed_secrets": step("departed"),
            "ensure_family_room": step("family room", False),
            **{name: lambda *_args: False for name in ("ensure_plugins", "ensure_bot_account")},
            "runs_stale_config": lambda: False,
        }
        for name, stub in stubs.items():
            setattr(bootstrap, name, stub)
        bootstrap.pilib.wait_for_container = bootstrap.pilib.wait_for_health = lambda *_args: True
        bootstrap.pilib.container_is_running = lambda _name: True
        bootstrap.pilib.service_enabled = lambda _service: nextcloud
        status, _ = exit_and_stderr(bootstrap.main)
        return status, steps, (Path(work) / bootstrap.MEMORY_SCOPE_FILE).exists()


class FakeNextcloud:
    """One family collection's CalDAV answers, and the writes it was sent."""

    CROWD = tuple(f"member{number}@example.com" for number in range(12))
    ACCOUNTS = ("alice@example.com", "bob@example.com", "Carol@example.com", *CROWD)

    def __init__(self):
        self.shares, self.writes, self.made = None, [], ""

    def __call__(self, secret, method, body):
        if secret != "app-password":
            return 401, ""
        if method == "PROPFIND":
            return (404, "") if self.shares is None else (207, self.invites())
        self.writes.append(method)
        if method == "MKCALENDAR":
            self.shares, self.made = {}, body
            return 201, ""
        changes = re.findall(r"<oc:(set|remove)><d:href>principal:principals/users/([^<]+)</d:href>(.*?)</oc:", body)
        if len(changes) > 10:
            return 400, ""
        for verb, account, rest in changes:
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
    # Its own copy: run_main() stubs the function tested here.
    bootstrap = load_script("openclaw-bootstrap.py")
    alice, bob, carol, newcomer, deleted = (
        {"id": name, "agent": name, "email": f"{name}@example.com"}
        for name in ("alice", "bob", "carol", "newcomer", "deleted")
    )
    with tempfile.TemporaryDirectory() as work:
        secrets = Path(work) / "secrets"
        secrets.mkdir()
        # newcomer has not signed in to Nextcloud yet.
        for agent in ("family", "alice", "bob", "carol", "deleted"):
            (secrets / agent).write_text("app-password", encoding="utf-8")
        (Path(work) / "family-room.json").write_text(json.dumps({"room_id": "!family"}), encoding="utf-8")
        nextcloud, tasks = FakeNextcloud(), FakeNextcloud()
        selected = set()
        bootstrap.assistant_data_dir = lambda: Path(work)
        bootstrap.assistant_secret_dir = lambda _plugin: secrets
        bootstrap.family_dav = lambda collection, *sent: (
            nextcloud if collection == bootstrap.FAMILY_CALENDAR else tasks
        )(*sent)
        bootstrap.pilib.service_enabled = lambda service: service in selected
        occ_calls = []

        def occ(*args):
            occ_calls.append(args)
            return subprocess.CompletedProcess(args, 0, "", "")

        bootstrap.occ = occ

        def run(people):
            """(whether nothing failed, what Nextcloud was sent)."""
            nextcloud.writes.clear()
            bootstrap.FAILURES.clear()
            bootstrap.ensure_family_collections(people)
            return not bootstrap.FAILURES, list(nextcloud.writes)

        both = {"alice@example.com": True, "bob@example.com": True}
        result = run([alice, bob, newcomer])
        check(result == (True, ["MKCALENDAR", "POST"]), f"the calendar is created, then shared: {result}")
        check(nextcloud.shares == both, f"with everyone who has a Nextcloud account: {nextcloud.shares}")
        default = ("user:setting", "family-assistant", "dav", "defaultCalendar", "family")
        check(occ_calls == [default], f"and made the room's default calendar: {occ_calls}")
        result = run([alice, bob])
        check(result == (True, []), f"a second run writes nothing: {result}")
        check(tasks.shares is None, "without Yuvomi, there is no list of tasks")
        selected.add("yuvomi")
        result = run([alice, bob, newcomer])
        check((result, tasks.shares) == ((True, []), both), f"with it, one is shared with the same: {tasks.shares}")
        check("VTODO" in tasks.made and "VEVENT" in nextcloud.made, f"for tasks, not events: {tasks.made}")
        check(occ_calls == [default], f"and the calendar stays the room's default: {occ_calls}")
        nextcloud.shares["bob@example.com"] = False
        run([alice, bob])
        check(nextcloud.shares == both, f"a read-only share is made writable again: {nextcloud.shares}")
        nextcloud.shares["Carol@example.com"] = True
        result = run([alice, bob, carol])
        check(result == (True, []), f"an account spelled in another case is left alone: {result}")
        selected.clear()
        run([bob, carol])
        left = [*nextcloud.shares, *tasks.shares]
        check("alice@example.com" not in left, f"someone gone from LLDAP loses both, even without Yuvomi: {left}")
        result = run([bob, carol, deleted])
        check(result == (True, ["POST"]), f"an account Nextcloud no longer has does not fail the run: {result}")
        crowd = [{"id": email, "agent": email.split("@")[0], "email": email} for email in FakeNextcloud.CROWD]
        for person in crowd:
            (secrets / person["agent"]).write_text("app-password", encoding="utf-8")
        result = run([bob, carol, *crowd])
        check(result == (True, ["POST", "POST"]), f"more people than one request takes are shared in several: {result}")
        check(set(FakeNextcloud.CROWD) <= set(nextcloud.shares), f"none of them left out: {nextcloud.shares}")
        result = run([])
        check(result == (True, []), f"an empty people list unshares nothing: {result}")
        kept = (dict(nextcloud.shares), dict(tasks.shares))
        result = run([{"id": "admin", "agent": "admin", "email": "admin@example.com"}])
        seen = (nextcloud.shares, tasks.shares)
        check((result, seen) == ((True, []), kept), f"nor does LLDAP's admin alone, added to an empty group: {seen}")
        (secrets / "family").write_text("revoked", encoding="utf-8")
        result = run([alice, bob])
        check(result == (False, []), f"a refused app password is reported: {result}")


def failures_of(step, **stubs):
    """What one step of the bootstrap records as failed, and what it returns."""
    bootstrap = load_script("openclaw-bootstrap.py")
    with (
        tempfile.TemporaryDirectory() as work,
        mock.patch.multiple(
            bootstrap,
            **{"assistant_data_dir": lambda: Path(work), "fix_ownership": lambda _path: None, **stubs},
        ),
    ):
        returned = getattr(bootstrap, step[0])(*step[1:])
    return bootstrap.FAILURES, returned


def answer(returncode=0, stdout=""):
    return subprocess.CompletedProcess([], returncode, stdout, "")


def check_people():
    def no_answer():
        raise CurlError([], 7, "Failed to connect")

    failures, changed = failures_of(("sync_from_lldap",), lldap_users=no_answer)
    check(len(failures) == 1 and "LLDAP" in failures[0], f"LLDAP not answering is a failure: {failures}")
    check(changed is False, "  and restarts nothing: the cached people stay")

    accounts = {
        "alice": ["household", "admin"],
        "bob": ["household", "app-immich"],
        "guest": ["app-immich", "app-chat"],
        "operator": ["admin", "lldap_admin"],
        "nobody": [],
        "authelia": ["lldap_strict_readonly"],
    }
    users = [
        {"id": uid, "email": "", "displayName": "", "groups": [{"displayName": group} for group in groups]}
        for uid, groups in accounts.items()
    ]
    answered = {person["id"]: person["admin"] for person in bootstrap.people_from(users)}
    check(answered == {"alice": True, "bob": False}, f"the assistant answers the household alone: {answered}")
    admins = bootstrap.admins_from(users)
    check(admins == ["alice", "operator"], f"its Control UI admits every administrator all the same: {admins}")


def check_render_retried():
    """Someone leaves the household, and the run that takes it in fails to render the config."""
    bootstrap = load_script("openclaw-bootstrap.py")
    users = [{"id": "alice", "email": "", "displayName": "", "groups": [{"displayName": "household"}]}]
    rendered = []

    def refused():
        raise SystemExit(1)

    with (
        tempfile.TemporaryDirectory() as work,
        mock.patch.multiple(
            bootstrap,
            assistant_data_dir=lambda: Path(work),
            fix_ownership=lambda _path: None,
            lldap_users=lambda: users,
            render_config=refused,
        ),
    ):
        status, _ = exit_and_stderr(bootstrap.sync_from_lldap)
        check(status == 1, "a config that cannot be rendered fails the run")
        bootstrap.render_config = lambda: rendered.append("config")
        bootstrap.sync_from_lldap()
        check(rendered == ["config"], "  and the next run renders it, although the people did not change again")


def check_family_room():
    """The room's steps against a Matrix that refuses one of them."""
    people = [{"id": "alice"}, {"id": "newcomer"}]

    def run(refused=None, signs_in=True, state=None):
        def matrix_api(_token, method, path, _body=None):
            action = {"createRoom": "create", "m.room.power_levels": "rank", "invite": "invite"}.get(
                path.rsplit("/", 1)[-1]
            )
            if action and action == refused and method != "GET":
                return 403, {"errcode": "M_FORBIDDEN"}
            if "/state/m.room.member/" in path:
                return 404, {}
            return 200, {"room_id": "!family"} if action == "create" else {}

        return failures_of(
            ("ensure_family_room", "chat.test.local", "unused", people),
            matrix_api=matrix_api,
            matrix_account_exists=lambda user_id: "newcomer" not in user_id,
            matrix_login=lambda *_args: "token" if signs_in else "",
            matrix_logout=lambda _token: None,
            render_config=lambda: None,
            **({"family_room_state": lambda: dict(state)} if state else {}),
        )

    failures, created = run()
    check(created and not failures, f"someone with no Matrix account yet fails nothing: {failures}")
    existing = {"room_id": "!family", "invited": [], "bot_demoted": True}
    for name, case in {
        "a bot that cannot sign in": {"signs_in": False},
        "a room Matrix refuses": {"refused": "create"},
        "a rank it does not lower": {"refused": "rank"},
        "an invitation it refuses": {"refused": "invite", "state": existing},
    }.items():
        failures, _ = run(**case)
        check(len(failures) == 1, f"{name} is a failure: {failures}")


class FamilyRoom:
    """The room's members, {user ID: membership}, against its steps for a
    household that changes; `silent` is the account Matrix does not answer for."""

    ID = "!family:chat.test.local"

    def __init__(self, invited, members, silent=""):
        self.state = {"room_id": self.ID, "invited": invited, "bot_demoted": True}
        self.members, self.silent, self.sign_ins, self.saves = members, silent, 0, 0

    def matrix_api(self, _token, method, path, body=None):
        if method == "POST" and path.endswith("/invite"):
            self.members[body["user_id"]] = "invite"
            return 200, {}
        user_id = unquote(path.rsplit("/", 1)[-1])
        if user_id == self.silent:
            return 0, {}
        membership = self.members.get(user_id)
        return (200, {"membership": membership}) if membership else (404, {})

    def matrix_login(self, *_args):
        self.sign_ins += 1
        return "token"

    def save(self, state):
        self.state, self.saves = dict(state), self.saves + 1

    def start(self, *uids):
        """One start with these people: (failures, warnings)."""
        warnings = []
        failures, _ = failures_of(
            ("ensure_family_room", "chat.test.local", "unused", [{"id": uid} for uid in uids]),
            matrix_api=self.matrix_api,
            matrix_account_exists=lambda _user_id: True,
            matrix_login=self.matrix_login,
            matrix_logout=lambda _token: None,
            family_room_state=lambda: dict(self.state),
            save_family_room_state=self.save,
            log_warn=warnings.append,
        )
        return failures, warnings


def check_leaving_the_family_room():
    alice, bob = "@alice:chat.test.local", "@bob:chat.test.local"
    room = FamilyRoom([alice, bob], {alice: "join", bob: "join"})
    for start in ("first", "next"):
        failures, warnings = room.start("alice")
        named = len(warnings) == 1 and f"`!admin users force-leave-room {bob} {room.ID}`" in warnings[0]
        check(named and not failures, f"the {start} start says how to remove a member who left: {warnings} {failures}")
    check(room.saves == 1, f"  and records it once: {room.state}")
    room.members[bob] = "leave"
    check(room.start("alice") == ([], []), "nothing more is said once they are out of the room")
    room.start("alice", "bob")
    check(room.members[bob] == "invite", f"someone who returns is invited again: {room.state}")
    _, warnings = room.start("alice")
    check(
        len(warnings) == 1 and f"`!admin users reject-invites {bob}`" in warnings[0],
        f"an invitation not accepted yet can still be: {warnings}",
    )

    room = FamilyRoom([alice, bob], {alice: "leave", bob: "join"})
    check(room.start("alice", "bob") == ([], []) and not room.sign_ins, "a member who left the room alone stays out")
    for people in ((), ("admin",)):
        room.start(*people)
        check(not room.state.get("departed"), f"a list of {people} makes nobody leave: {room.state}")
    room = FamilyRoom([alice, bob], {alice: "join", bob: "join"}, silent=bob)
    failures, _ = room.start("alice")
    check(len(failures) == 1 and room.state["departed"] == [bob], f"Matrix not answering is a failure: {failures}")

    room = FamilyRoom([], {alice: "leave", bob: "join"})
    room.start("alice", "bob")
    check(room.members[alice] == "leave", "a state file written again by hand invites back nobody who left the room")


def check_departed_secrets():
    with tempfile.TemporaryDirectory() as work:
        dirs = {plugin: Path(work) / plugin for plugin in bootstrap.PER_PERSON_DIRS}

        def kept(*uids):
            failures_of(
                ("delete_departed_secrets", [{"id": uid, "agent": uid} for uid in uids]),
                assistant_secret_dir=lambda plugin: dirs[plugin] if dirs[plugin].is_dir() else None,
            )
            return {name: {file.name for file in path.iterdir()} for name, path in dirs.items() if path.is_dir()}

        everyone = {"alice", "bob", ".bob.x1y2z3", "family"}
        dirs["nextcloud"].mkdir()
        dirs["immich"].mkdir()
        for name in everyone:
            for plugin in ("nextcloud", "immich"):
                (dirs[plugin] / name).write_text("key", encoding="utf-8")
        for people in ((), ("admin",)):
            left = kept(*people)
            check(left == {"nextcloud": everyone, "immich": everyone}, f"a list of {people} deletes no key: {left}")
        left = kept("alice")
        check(
            left == {"nextcloud": {"alice", "family"}, "immich": {"alice", "family"}},
            f"someone who left loses their keys, copies included, and nobody else does: {left}",
        )


def check_app_passwords():
    people = [{"agent": name, "email": f"{name}@example.com"} for name in ("alice", "bob", "newcomer")]
    asked = []

    def occ(_command, account):
        return answer(1 if "newcomer" in account else 0)

    def refuse(account, _name):
        asked.append(account)
        return ""

    failures, _ = failures_of(("ensure_nextcloud_app_passwords", people), occ=occ, mint_app_password=refuse)
    check(len(failures) == 2, f"each app password Nextcloud refuses is a failure, no account yet is not: {failures}")
    check(asked == ["alice@example.com", "bob@example.com"], f"  and one refused does not stop the next: {asked}")


def check_room_key_backup():
    def run(*statuses, healthy=True, bootstrap_status=0):
        """The gateway gives `statuses` in turn, then repeats the last."""
        statuses = list(statuses)

        def docker(*args, **_kwargs):
            if args[-1] == "bootstrap":
                return answer(bootstrap_status)
            return statuses.pop(0) if len(statuses) > 1 else statuses[0]

        with mock.patch.object(bootstrap.pilib, "wait_for_health", lambda _name: healthy):
            failures, _ = failures_of(
                ("ensure_room_key_backup",),
                docker=docker,
                docker_inspect=lambda *_args: "today",
                ROOM_KEY_STATUS_INTERVAL=0,
            )
        return failures

    active, missing, refused = answer(stdout="Backup: active"), answer(stdout="Backup: missing"), answer(returncode=1)
    check(not run(active), "a backup in place fails nothing")
    check(not run(missing), "nor does one just created")
    check(not run(refused, refused, active), "nor does a bot that takes a moment to log in")
    for name, failures in {
        "a backup that cannot be created": run(missing, bootstrap_status=1),
        "a status the gateway never gives": run(refused),
        "a status it no longer spells that way": run(answer(stdout="Key backup: none")),
        "a gateway that is not healthy": run(active, healthy=False),
    }.items():
        check(len(failures) == 1, f"{name} is a failure: {failures}")


def main():
    check_family_calendar()
    check_people()
    check_render_retried()
    check_family_room()
    check_leaving_the_family_room()
    check_departed_secrets()
    check_app_passwords()
    check_room_key_backup()
    everything = [
        "people", "departed", "family room", "stop", "reindex", "docker start", "rules", "nextcloud", "calendar",
        "rooms",
    ]  # fmt: skip
    status, steps, recorded = run_main(reindex_status=0)
    check(status == 0 and recorded, f"a rebuilt index is recorded and succeeds: exit {status}, recorded {recorded}")
    check(steps == everything, f"the steps around a rebuild: {steps}")
    status, steps, recorded = run_main(reindex_status=1)
    check(status == 1, f"a refused rebuild fails the bootstrap: exit {status}")
    check(not recorded, "a refused rebuild leaves the scope unrecorded, so the next start retries")
    check(steps == everything, f"a refused rebuild skips no other step: {steps}")
    for refused in ("people", "family room", "nextcloud", "calendar"):
        status, steps, _ = run_main(reindex_status=0, refused=(refused,))
        check(status == 1, f"{refused}, when refused, fails the bootstrap: exit {status}")
        check(steps == everything, f"{refused}, when refused, skips no other step: {steps}")
    status, steps, _ = run_main(reindex_status=0, rooms=False)
    check(status == 1 and steps == everything, f"so does Matrix refusing the bot: exit {status}, {steps}")
    status, steps, _ = run_main(reindex_status=0, nextcloud=False)
    check(status == 0, f"a Nextcloud being disabled fails nothing: exit {status}")
    check(not {"nextcloud", "calendar"} & set(steps), f"nor is it set up again while still up: {steps}")
    finish()


if __name__ == "__main__":
    main()
