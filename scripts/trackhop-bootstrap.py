#!/usr/bin/env python3
"""Post-start for Trackhop: points each person's Trackhop at Lidarr, so the
songs their syncs cannot find in Navidrome are sent there, and turns off the
update check, since the image is pinned here.

Everything goes through the trackhop command inside the container, as the admin
or with --user. Trackhop has no command or API that lists people, so they are
read from their data folders, the layout its Docker guide documents
(/data/users/<name>). Someone added later is configured at the next start, or by
re-running `make enable` on trackhop.
"""

import json
import re
import subprocess

import pilib
from pilib import (
    PROJECT_DIR,
    die,
    log,
    log_debug,
    log_warn,
    resolve_data_location_path,
    service_enabled,
    wait_for_health,
)

TRACKHOP_CONTAINER = "pi-trackhop"
LIDARR_URL = "http://pi-lidarr:8686"
LIDARR_ENV_FILE = PROJECT_DIR / "config" / "lidarr" / "lidarr.env"
# Trackhop's own rule for a user name, so a stray folder is never passed on.
PERSON_NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,31}")


class TrackhopError(Exception):
    pass


def trackhop(person: str | None, *args: str) -> str:
    who = ["--user", person] if person else []
    proc = subprocess.run(
        ["docker", "exec", TRACKHOP_CONTAINER, "trackhop", "--json", *who, *args],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise TrackhopError((proc.stderr or proc.stdout).strip())
    return proc.stdout


def settings(person: str | None) -> dict:
    return json.loads(trackhop(person, "settings"))


def label(person: str | None) -> str:
    return f"{person}'s Trackhop" if person else "the admin's Trackhop"


def people() -> list[str]:
    users_dir = resolve_data_location_path() / "trackhop" / "users"
    try:
        names = sorted(entry.name for entry in users_dir.iterdir() if entry.is_dir())
    except FileNotFoundError:
        return []
    except OSError as exc:
        die(f"Cannot list Trackhop's people in {users_dir}: {exc}")
    return [name for name in names if PERSON_NAME.fullmatch(name)]


def disable_update_check() -> None:
    if settings(None).get("updatesCheck") is False:
        log_debug("Trackhop's update check is already off")
        return
    trackhop(None, "settings", "set", "updatesCheck", "false")
    log("Turned off Trackhop's update check")


def ensure_lidarr_link(person: str | None, key: str) -> None:
    current = settings(person)
    if current.get("lidarrUrl") == LIDARR_URL and current.get("lidarrApiKeySet"):
        log_debug(f"{label(person)} already sends missing songs to Lidarr")
        return
    # Setting the address drops a saved key, so the key goes second. Automatic
    # sending is switched on only with the link: someone who turns it off later
    # keeps it off.
    trackhop(person, "settings", "set", "lidarrUrl", LIDARR_URL)
    trackhop(person, "settings", "set", "lidarrApiKey", key)
    trackhop(person, "settings", "set", "lidarrAutoSend", "true")
    log(f"Pointed {label(person)} at Lidarr")


def main() -> int:
    if not wait_for_health(TRACKHOP_CONTAINER):
        die("Trackhop did not become healthy")
    try:
        disable_update_check()
        # A disabled Lidarr is never linked, and a link already saved stays:
        # Trackhop then reports each failed send itself.
        if not service_enabled("lidarr"):
            log_debug("lidarr is not enabled; Trackhop sends missing songs nowhere")
            return 0
        key = pilib.read_env_value_from_file(LIDARR_ENV_FILE, "LIDARR__AUTH__APIKEY")
        if not key:
            die(f"no LIDARR__AUTH__APIKEY in {LIDARR_ENV_FILE}; lidarr-pre-start.sh writes it")
        ensure_lidarr_link(None, key)
        for person in people():
            try:
                ensure_lidarr_link(person, key)
            except TrackhopError as exc:
                if "API is off" not in str(exc):
                    raise
                log_warn(f"Cannot point {label(person)} at Lidarr: their 'API and command line' is unticked")
    except (TrackhopError, json.JSONDecodeError) as exc:
        die(f"Trackhop bootstrap failed: {exc}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
