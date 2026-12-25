#!/usr/bin/env python3
"""Which room openclaw_lib.assistant_rooms takes for each person's conversation
with the assistant - where the morning photos go, and what
openclaw-bootstrap.py lists first in the bot's m.direct - against a stand-in
Matrix server. And what the hooks learn when that server refuses the bot."""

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

    check(set(rooms() or {}) == {ALICE, BOB}, "the bot lists the conversations it found")
    check(rooms(token="") is None, "a bot that cannot sign in is not one without conversations")
    check(rooms(direct_status=403) is None, "nor is one Matrix does not let list them")

    with mock.patch.multiple(
        morning_photos,
        assistant_data_dir=lambda: Path("/nonexistent"),
        get_env_value=lambda _key: "",
        has_secret_file=lambda _path: True,
        ensure_assistant_rooms=lambda *_args: None,
    ):
        done = morning_photos.ensure_morning_photos([{"id": "alice", "agent": "alice"}], Path("/nonexistent"))
    check(done is False, "and the morning photos are then left to the next run, as a failure")


def main():
    check_refusals()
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
