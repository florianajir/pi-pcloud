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
coming back. Both go once the assistant no longer answers them.

After openclaw-bootstrap.py, which caches the people, and
immich-server-bootstrap.py, which mints the keys, in scripts/run-hooks.sh; and
every morning from openclaw-immich.timer, for whoever signed in to Immich or
wrote to the assistant since the last run. Idempotent.
"""

import json
import subprocess

import pilib
from openclaw_lib import assistant_data_dir, assistant_people, assistant_secret_dir, ensure_assistant_rooms
from pilib import (
    die,
    directory_lock,
    fix_ownership,
    get_env_value,
    has_secret_file,
    log,
    log_debug,
    log_warn,
    read_json,
)

CONTAINER = "pi-openclaw"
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
        proc = pilib.docker("exec", CONTAINER, *morning_photos_command(agent, room_id, timezone), timeout=120)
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


def delete_job_command(job_id):
    """tests/openclaw-config-contract.py checks this one too."""
    return ["node", "openclaw.mjs", "automations", "rm", job_id, "--json"]


def delete_job(agent, job_id):
    """Whether the job is gone, which it already is when its owner stopped it."""
    try:
        proc = pilib.docker("exec", CONTAINER, *delete_job_command(job_id), timeout=120)
    except subprocess.TimeoutExpired:
        log_warn(f"deleting {agent}'s morning photos timed out")
        return False
    if proc.returncode == 0 or "Automation not found" in proc.stdout:
        log(f"Deleted {agent}'s morning photos: the assistant no longer answers them")
        return True
    log_warn(f"could not delete {agent}'s morning photos: {proc.stderr.strip()[-300:]}")
    return False


def record(state_file, given):
    pilib.write_file_atomic(state_file, json.dumps(given, indent=2) + "\n")
    fix_ownership(state_file)


def delete_departed_jobs(people):
    """False when the job of someone the assistant no longer answers could not
    be deleted. An empty list deletes nothing, as in delete_departed_secrets."""
    state_file = assistant_data_dir() / STATE_FILE
    given = read_json(state_file, {})
    departed = given.keys() - {person["agent"] for person in people} if people else set()
    deleted = {agent for agent in sorted(departed) if delete_job(agent, given[agent])}
    if deleted:
        record(state_file, {agent: job_id for agent, job_id in given.items() if agent not in deleted})
    return deleted == departed


def ensure_morning_photos(people, key_dir):
    """False when someone's job could not be created, or Matrix refused the
    bot. The jobs created all the same are recorded, so the next run does not
    add them twice."""
    state_file = assistant_data_dir() / STATE_FILE
    given = read_json(state_file, {})
    server_name = f"chat.{get_env_value('HOST_NAME') or 'pi.lan'}"
    timezone = get_env_value("TIMEZONE") or "Europe/Paris"
    waiting = [p for p in people if p["agent"] not in given and has_secret_file(key_dir / p["agent"])]
    if not waiting:
        return True
    rooms, ok = ensure_assistant_rooms(server_name, waiting)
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
        record(state_file, given)
    return ok


def main():
    key_dir = assistant_secret_dir("immich")
    if not (pilib.container_is_running(CONTAINER) and pilib.service_enabled("immich-server")) or key_dir is None:
        log_debug("the assistant is not running, Immich is off, or the key directory is not readable by this user")
        return
    people = assistant_people()
    # Also taken by immich-server-bootstrap.py: a timer's run that lands on a
    # start's would otherwise add a second job for the same person.
    with directory_lock(key_dir):
        deleted = delete_departed_jobs(people)
        created = ensure_morning_photos(people, key_dir)
    if not (deleted and created):
        die("could not create or delete someone's morning photos; the next run tries again")


if __name__ == "__main__":
    main()
