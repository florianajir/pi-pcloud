#!/usr/bin/env python3
"""Which room openclaw_lib.assistant_rooms takes for each person's conversation
with the assistant - where the morning photos go, and what
openclaw-bootstrap.py lists first in the bot's m.direct - against a stand-in
Matrix server. What the hooks learn when that server refuses the bot. And whose
morning photos are deleted."""

import json
import subprocess
import tempfile
from pathlib import Path
from unittest import mock

from testlib import check, finish, load_script

openclaw_lib = load_script("openclaw_lib.py")
morning_photos = load_script("openclaw-morning-photos-bootstrap.py")

SERVER = "chat.test.local"
BOT = f"@assistant:{SERVER}"
ALICE = f"@alice:{SERVER}"
BOB = f"@bob:{SERVER}"
CAROL = f"@carol:{SERVER}"
PEOPLE = [{"id": "alice"}, {"id": "bob"}, {"id": "carol"}]
# room ID: (joined members, encrypted)
ROOMS = {
    "!family": ([BOT, ALICE, BOB, CAROL], True),
    "!alice-weekly": ([BOT, ALICE], False),
    "!alice-dm": ([BOT, ALICE], True),
    "!alice-test": ([BOT, ALICE], False),
    "!bob-old": ([BOT, BOB], True),
    "!bob-dm": ([BOT, BOB], True),
    "!carol-weekly": ([BOT, CAROL], False),
    "!stranger-dm": ([BOT, f"@stranger:{SERVER}"], True),
    "!left": ([BOT], True),
}


def fake_matrix_api(_token, method, path, _body=None):
    if path.endswith("/joined_rooms"):
        return 200, {"joined_rooms": list(ROOMS)}
    room_id = next(room for room in ROOMS if f"/rooms/{room}/" in path.replace("%21", "!"))
    members, encrypted = ROOMS[room_id]
    if path.endswith("/joined_members"):
        return 200, {"joined": {member: {} for member in members}}
    if path.endswith("/state/m.room.encryption"):
        return (200, {"algorithm": "m.megolm.v1.aes-sha2"}) if encrypted else (404, {})
    raise AssertionError(f"unexpected {method} {path}")


def check_refusals():
    def rooms(token="token", direct_status=200):
        def matrix_api(token, method, path, body=None):
            if path.endswith("/account_data/m.direct"):
                return (direct_status if method == "PUT" else 200), {}
            return fake_matrix_api(token, method, path, body)

        with mock.patch.multiple(
            openclaw_lib,
            assistant_matrix_password=lambda: "unused",
            matrix_login=lambda *_args: token,
            matrix_logout=lambda _token: None,
            matrix_api=matrix_api,
        ):
            return openclaw_lib.ensure_assistant_rooms(SERVER, PEOPLE)

    found, listed = rooms()
    check(set(found) == {ALICE, BOB} and listed, f"the bot lists the conversations it found: {found}, {listed}")
    check(rooms(token="") == ({}, False), "a bot that cannot sign in is not one without conversations")
    check(rooms(direct_status=403) == (found, False), "one Matrix does not let list them still names them")

    created = []
    people = [{"id": "alice", "agent": "alice"}, {"id": "bob", "agent": "bob"}]
    with (
        tempfile.TemporaryDirectory() as work,
        mock.patch.multiple(
            morning_photos,
            assistant_data_dir=lambda: Path(work),
            get_env_value=lambda _key: "test.local",
            has_secret_file=lambda _path: True,
            ensure_assistant_rooms=lambda *_args: ({ALICE: "!alice-dm"}, False),
            create_job=lambda agent, *_args: created.append(agent) or "job",
            fix_ownership=lambda _path: None,
        ),
    ):
        done = morning_photos.ensure_morning_photos(people, Path(work))
    check(created == ["alice"], f"the morning photos go to the conversations found all the same: {created}")
    check(done is False, "  and the hook then fails, for the next run to retry")


def check_departed_jobs():
    not_found = json.dumps({"ok": False, "error": {"message": "Automation not found: bob-job. Run it again."}})
    refused = json.dumps({"ok": False, "error": {"message": "gateway closed"}})
    given = {"alice": "alice-job", "bob": "bob-job"}

    def run(people, returncode=0, stdout='{"ok": true, "removed": true}'):
        """(whether it went well, the jobs deleted, what stays recorded)"""
        asked = []

        def docker(*args, **_kwargs):
            asked.append(args[args.index("rm") + 1])
            return subprocess.CompletedProcess(args, returncode, stdout, "refused")

        with (
            tempfile.TemporaryDirectory() as work,
            mock.patch.multiple(
                morning_photos, assistant_data_dir=lambda: Path(work), fix_ownership=lambda _path: None
            ),
            mock.patch.object(morning_photos.pilib, "docker", docker),
        ):
            state_file = Path(work) / morning_photos.STATE_FILE
            state_file.write_text(json.dumps(given), encoding="utf-8")
            done = morning_photos.delete_departed_jobs(people)
            return done, asked, json.loads(state_file.read_text(encoding="utf-8"))

    alice, bob = {"id": "alice", "agent": "alice"}, {"id": "bob", "agent": "bob"}
    left = {"alice": "alice-job"}
    for name, result, expected in (
        ("someone who left loses their job, and nobody else does", run([alice]), (True, ["bob-job"], left)),
        ("so does someone who had stopped theirs", run([alice], 1, not_found), (True, ["bob-job"], left)),
        ("a job that stays is recorded, for the next run", run([alice], 1, refused), (False, ["bob-job"], given)),
        ("an empty list deletes nothing", run([]), (True, [], given)),
        ("nor does LLDAP's administrator alone", run([{"id": "admin", "agent": "admin"}]), (True, [], given)),
        ("nor does a list without a change", run([alice, bob]), (True, [], given)),
    ):
        check(result == expected, f"{name}: {result}")


def main():
    check_refusals()
    check_departed_jobs()
    openclaw_lib.matrix_api = fake_matrix_api
    mapped = {ALICE: ["!alice-weekly"], BOB: ["!bob-weekly-gone", "!bob-dm"]}
    rooms = openclaw_lib.assistant_rooms("token", BOT, PEOPLE, SERVER, mapped)
    cases = {
        "the encrypted two-person room, never the weekly check's or a plain one": rooms.get(ALICE) == "!alice-dm",
        "of two, the one m.direct already lists": rooms.get(BOB) == "!bob-dm",
        "nobody without a conversation with the assistant": CAROL not in rooms,
        "nobody outside the family, and not the family room": set(rooms) == {ALICE, BOB},
    }
    for name, ok in cases.items():
        check(ok, f"{name}: {rooms}")
    finish()


if __name__ == "__main__":
    main()
