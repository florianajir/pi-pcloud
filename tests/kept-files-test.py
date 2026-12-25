#!/usr/bin/env python3
"""The Python hooks that write a file once and keep it - a generated password,
the family room's ID, who already got the morning photos - when that file is
there but cannot be read: they fail and leave it alone, where taking it for
missing would write a new one over it. A missing one still gets created."""

import json
import tempfile
from pathlib import Path
from unittest import mock

from testlib import check, exit_and_stderr, finish, load_script

pilib = load_script("pilib.py")
pre_start = load_script("openclaw-pre-start.py")
bootstrap = load_script("openclaw-bootstrap.py")
morning_photos = load_script("openclaw-morning-photos-bootstrap.py")
paperless = load_script("paperless-pre-start.py")
beszel = load_script("beszel-agent-bootstrap.py")

# Opens, then fails every read with EIO as a dying disk does, for root too.
FAILING_DISK = Path("/proc/self/mem")
ALICE = {"id": "alice", "agent": "alice", "name": "Alice"}


def check_refused(what, path, hook):
    """hook() fails and leaves `path` alone when reading it fails."""
    path.unlink(missing_ok=True)
    path.symlink_to(FAILING_DISK)
    status, log = exit_and_stderr(hook)
    check(status == 1 and f"cannot read {path}" in log, f"{what} that cannot be read fails: exit {status}, {log}")
    check(path.is_symlink(), f"{what} that cannot be read is left alone")


def check_read_json(work):
    path = work / "state.json"

    def read():
        return pilib.read_json(path, {})

    check(read() == {}, "a missing file is the default")
    path.write_text('{"kept": 1}', encoding="utf-8")
    check(read() == {"kept": 1}, "one that is there is its content")
    for damaged in ("", '{"kept": 1', '["kept"]', "null"):
        path.write_text(damaged, encoding="utf-8")
        status, log = exit_and_stderr(read)
        check(status == 1 and f"cannot read {path}" in log, f"one holding {damaged!r} fails: exit {status}, {log}")
    check_refused("a JSON file", path, read)


def check_assistant_env(work):
    path = work / "openclaw.env"
    with mock.patch.multiple(
        pre_start, OPENCLAW_ENV_FILE=path, gateway_key=lambda _consumer: "sk-stub", fix_ownership=lambda _path: None
    ):
        pre_start.ensure_env_file()
        first = path.read_text(encoding="utf-8")
        check(all(len(line.split("=", 1)[1]) == 64 for line in first.splitlines()[:2]), "missing passwords are made")
        pre_start.ensure_env_file()
        check(path.read_text(encoding="utf-8") == first, "and kept by the next run")
        check_refused("the assistant's env file", path, pre_start.ensure_env_file)


def check_assistant_config(work):
    """main() up to the config it renders, for the family room it is given."""
    rendered = []
    with mock.patch.multiple(
        pre_start,
        assistant_data_dir=lambda: work / "openclaw",
        get_env_value=lambda _key: "",
        ensure_env_file=lambda: None,
        assistant_people=lambda: [ALICE],
        service_enabled=lambda _service: False,
        render_config=lambda _people, _host, _timezone, room, **_: rendered.append(room) or {},
        ensure_plugin_dir=lambda *_args: None,
    ):
        pre_start.main()
        room_file = work / "openclaw" / "family-room.json"
        room_file.write_text(json.dumps({"room_id": "!family"}), encoding="utf-8")
        pre_start.main()
        check(rendered == ["", "!family"], f"the config names the family room once there is one: {rendered}")
        check_refused("the family room's file", room_file, pre_start.main)
        check(len(rendered) == 2, "and no config is rendered without the room")


def check_family_room(work):
    created = []

    def hook():
        return bootstrap.ensure_family_room("chat.test.local", "unused", [ALICE])

    with mock.patch.multiple(
        bootstrap,
        assistant_data_dir=lambda: work,
        fix_ownership=lambda _path: None,
        matrix_account_exists=lambda _user: True,
        matrix_login=lambda *_args: "token",
        matrix_logout=lambda _token: None,
        create_family_room=lambda _token, invitees: created.append(invitees) or "!family",
        demote_bot=lambda *_args: True,
        render_config=lambda: None,
    ):
        check(hook() and not hook(), "the family room is created once")
        check_refused("the family room's file", work / "family-room.json", hook)
        check(len(created) == 1, f"and no second room is: {created}")


def check_morning_photos(work):
    created = []

    def hook():
        return morning_photos.ensure_morning_photos([ALICE], work)

    with mock.patch.multiple(
        morning_photos,
        assistant_data_dir=lambda: work / "openclaw",
        get_env_value=lambda _key: "test.local",
        has_secret_file=lambda _path: True,
        ensure_assistant_rooms=lambda _server, _people: ({"@alice:chat.test.local": "!alice"}, True),
        create_job=lambda agent, *_args: created.append(agent) or "job",
        fix_ownership=lambda _path: None,
    ):
        check(hook() and hook() and created == ["alice"], f"a person gets their job once: {created}")
        check_refused("the record of who got one", work / "openclaw" / "morning-photos.json", hook)
        check(created == ["alice"], f"and nobody gets a second one: {created}")


def check_paperless_sign_in(path):
    """Paperless's settings of the sign-in through Authelia, once Authelia has
    no client secret for it any more."""
    rendered = path.read_text(encoding="utf-8")
    nothing_there = mock.patch.object(pilib, "authelia_secret", lambda _file: "")
    with nothing_there, mock.patch.object(paperless, "get_oidc_secret", pilib.get_oidc_secret):
        status, log = exit_and_stderr(paperless.main)
        kept = status == 0 and path.read_text(encoding="utf-8") == rendered
        check(kept and "keeping the copy" in log, f"without a client secret, the one rendered is kept: {log}")
        path.unlink()
        status, log = exit_and_stderr(paperless.main)
        check(status == 1 and path.name in log, f"  and with none rendered, the hook fails: exit {status}, {log}")


def check_paperless(work):
    for source in (work / "redis" / "redis-password", work / "postgres-secrets" / "roles" / "paperless"):
        source.parent.mkdir(parents=True)
        source.write_text("stub", encoding="utf-8")
    path = work / "paperless-secrets" / "secret_key"
    with mock.patch.multiple(
        paperless,
        resolve_data_location_path=lambda: work,
        get_env_value=lambda _key: "",
        get_oidc_secret=lambda _client: "stub",
        container_is_running=lambda _name: False,
        fix_ownership=lambda _path: None,
    ):
        paperless.main()
        first = path.read_text(encoding="utf-8")
        paperless.main()
        check(len(first) == 64 and path.read_text(encoding="utf-8") == first, "Paperless's key is generated, then kept")
        check_paperless_sign_in(work / "paperless-secrets" / "socialaccount_providers.json")
        check_refused("Paperless's key", path, paperless.main)


def check_beszel_agent(work):
    path = work / "agent.env"
    path.write_text("LOG_LEVEL=debug\nTOKEN=\n", encoding="utf-8")
    agent_env = beszel.AgentEnv(path)

    def hook():
        agent_env.set("TOKEN", "stub")

    with mock.patch.object(beszel.pilib, "fix_ownership", lambda _path: None):
        hook()
        check(path.read_text(encoding="utf-8") == "LOG_LEVEL=debug\nTOKEN=stub\n", "the agent keeps its other lines")
        check_refused("the agent's env file", path, hook)


def main():
    for case in (
        check_read_json,
        check_assistant_env,
        check_assistant_config,
        check_family_room,
        check_morning_photos,
        check_paperless,
        check_beszel_agent,
    ):
        with tempfile.TemporaryDirectory() as work:
            (Path(work) / "openclaw").mkdir()
            case(Path(work))
    finish()


if __name__ == "__main__":
    main()
