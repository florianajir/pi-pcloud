#!/usr/bin/env python3
"""Which room scripts/openclaw-bootstrap.py takes for each person's
conversation with the assistant - where the morning photos go, and what it
lists first in the bot's m.direct - against a stand-in Matrix server."""

import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
spec = importlib.util.spec_from_file_location("openclaw_bootstrap", ROOT / "scripts" / "openclaw-bootstrap.py")
bootstrap = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bootstrap)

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


def main():
    bootstrap.matrix_api = fake_matrix_api
    mapped = {ALICE: ["!alice-weekly"], BOB: ["!bob-weekly-gone", "!bob-dm"]}
    rooms = bootstrap.assistant_rooms("token", BOT, PEOPLE, SERVER, mapped)
    cases = {
        "the encrypted two-person room, never the weekly check's or a plain one": rooms.get(ALICE) == "!alice-dm",
        "of two, the one m.direct already lists": rooms.get(BOB) == "!bob-dm",
        "nobody without a conversation with the assistant": CAROL not in rooms,
        "nobody outside the family, and not the family room": set(rooms) == {ALICE, BOB},
    }
    failures = [name for name, ok in cases.items() if not ok]
    for name in failures:
        print(f"FAIL {name}: {rooms}")
    if failures:
        print(f"openclaw-rooms-test: {len(failures)} failed")
        sys.exit(1)
    print(f"openclaw-rooms-test: {len(cases)} passed")


if __name__ == "__main__":
    main()
