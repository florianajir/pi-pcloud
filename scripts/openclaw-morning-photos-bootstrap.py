#!/usr/bin/env python3
"""Post-start for OpenClaw: each person's morning photos from a year ago.

One automation job per person who has an Immich key and has written to the
assistant, at 08:00 in TIMEZONE, delivered to that conversation by its room ID:
by their Matrix ID it would follow the bot's m.direct, where the weekly check's
room may come first. Its message is a marker that
config/openclaw/plugins/immich's before_agent_reply hook answers with the
photos, so the run never reaches the model.

Created once: a person who moves or stops their job, through their assistant,
keeps it that way, since the record of who already got one is what stops it
coming back. After openclaw-bootstrap.py, which caches the people, and
immich-server-bootstrap.py, which mints the keys, in scripts/run-hooks.sh; and
every morning from openclaw-immich.timer, for whoever signed in to Immich or
wrote to the assistant since the last run. Idempotent.
"""

import json
import subprocess

import pilib
from pilib import (
    assistant_people,
    assistant_secret_dir,
    die,
    directory_lock,
    ensure_assistant_rooms,
    fix_ownership,
    get_env_value,
    has_secret_file,
    log,
    log_debug,
    log_warn,
    resolve_data_location_path,
)

CONTAINER = "pi-openclaw"
IMMICH = "pi-immich"
STATE_FILE = "morning-photos.json"
JOB_NAME = "Morning photos from a year ago"
JOB_CRON = "0 8 * * *"
# config/openclaw/plugins/immich's MORNING_MARKER.
JOB_MARKER = "[immich:on-this-day]"


def morning_photos_command(agent, room_id, timezone):
    """The CLI call that creates one person's job. tests/openclaw-config-contract.py
    checks every flag against the pinned image."""
    return [
        "node", "openclaw.mjs", "automations", "add",
        "--agent", agent, "--name", JOB_NAME,
        "--cron", JOB_CRON, "--tz", timezone, "--exact",
        "--session", "isolated", "--message", JOB_MARKER, "--tools", "",
        "--announce", "--channel", "matrix", "--to", f"room:{room_id}",
        "--declaration-key", f"pi-pcloud:morning-photos:{agent}", "--json",
    ]  # fmt: skip


def create_job(agent, room_id, timezone):
    """The job's id, or "" when it could not be created."""
    try:
        proc = subprocess.run(
            ["docker", "exec", CONTAINER, *morning_photos_command(agent, room_id, timezone)],
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
    except subprocess.TimeoutExpired:
        log_warn(f"creating {agent}'s morning photos timed out")
        return ""
    try:
        added = json.loads(proc.stdout) if proc.returncode == 0 else {}
    except json.JSONDecodeError:
        added = {}
    if not isinstance(added, dict):
        added = {}
    job_id = added.get("id") or (added.get("job") or {}).get("id") or ""
    if not job_id:
        log_warn(f"could not create {agent}'s morning photos: {proc.stderr.strip()[-300:]}")
    return job_id


def ensure_morning_photos(people, key_dir):
    """False when someone's job could not be created. The jobs created before
    a failure are recorded all the same, so the next run does not add them
    twice."""
    state_file = resolve_data_location_path() / "openclaw" / STATE_FILE
    try:
        given = json.loads(state_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        given = {}
    server_name = f"chat.{get_env_value('HOST_NAME') or 'pi.lan'}"
    timezone = get_env_value("TIMEZONE") or "Europe/Paris"
    waiting = [p for p in people if p["agent"] not in given and has_secret_file(key_dir / p["agent"])]
    if not waiting:
        return True
    rooms = ensure_assistant_rooms(server_name, waiting)
    ok = True
    created = False
    for person in waiting:
        room_id = rooms.get(f"@{person['id']}:{server_name}")
        if not room_id:
            continue
        job_id = create_job(person["agent"], room_id, timezone)
        if not job_id:
            ok = False
            continue
        given[person["agent"]] = job_id
        created = True
        log(f"Created {person['agent']}'s morning photos, at 08:00")
    if created:
        pilib.write_file_atomic(state_file, json.dumps(given, indent=2) + "\n")
        fix_ownership(state_file)
    return ok


def main():
    key_dir = assistant_secret_dir("immich")
    if not (pilib.container_is_running(CONTAINER) and pilib.container_is_running(IMMICH)) or key_dir is None:
        log_debug("the assistant or Immich is not running, or the key directory is not readable by this user")
        return
    # Also taken by immich-server-bootstrap.py: a timer's run that lands on a
    # start's would otherwise add a second job for the same person.
    with directory_lock(key_dir):
        ok = ensure_morning_photos(assistant_people(), key_dir)
    if not ok:
        die("could not create someone's morning photos; the next run tries again")


if __name__ == "__main__":
    main()
