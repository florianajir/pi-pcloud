#!/usr/bin/env python3
"""Post-start for Trackhop: points each person's Trackhop at Lidarr, so they
can send it the songs their syncs cannot find in Navidrome, and turns off the
update check, since the image is pinned here.

Settings are read through the trackhop command inside the container, as the
admin or with --user. Lidarr's key is saved through the API instead, by curl in
the container with its options on stdin: the command takes a value only as an
argument, which Docker repeats in its exec events and the host lists in its
process table. Trackhop has no command or API that lists people, so they are
read from their data folders, the layout its Docker guide documents
(/data/users/<name>). `make people` and
pi-pcloud-people.timer, every morning, also run this, for someone added since.
"""

import json
import re
import subprocess

import pilib
from pilib import (
    LIDARR,
    curl_config,
    die,
    lidarr_api_key,
    log,
    log_debug,
    log_warn,
    resolve_data_location_path,
    service_enabled,
    wait_for_health,
)

TRACKHOP_CONTAINER = "pi-trackhop"
# Trackhop's own rule for a user name, so a stray folder is never passed on.
PERSON_NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,31}")
# The command's exit status when Trackhop refuses it. Without "API and command
# line", a person's key falls through to the admin's Trackhop, which answers
# "The API is off" or, once the admin made a token, asks for that token.
REFUSED = 3
# Hooks run with no timeout of their own, and the command waits up to ten
# minutes for an answer.
CALL_TIMEOUT = 120


class TrackhopError(Exception):
    def __init__(self, message: str, returncode: int):
        super().__init__(message)
        self.returncode = returncode


def in_container(*args: str, stdin: str = "") -> str:
    try:
        proc = pilib.docker("exec", "-i", TRACKHOP_CONTAINER, *args, input=stdin, timeout=CALL_TIMEOUT)
    except subprocess.TimeoutExpired as exc:
        raise TrackhopError(f"{args[0]} did not answer within {CALL_TIMEOUT} s", -1) from exc
    if proc.returncode != 0:
        raise TrackhopError(" ".join(out.strip() for out in (proc.stderr, proc.stdout) if out.strip()), proc.returncode)
    return proc.stdout


def trackhop(person: str | None, *args: str) -> str:
    who = ["--user", person] if person else []
    return in_container("trackhop", "--json", *who, *args)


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


def disable_update_check(current: dict) -> None:
    if current.get("updatesCheck") is False:
        log_debug("Trackhop's update check is already off")
        return
    trackhop(None, "settings", "set", "updatesCheck", "false")
    log("Turned off Trackhop's update check")


def save_lidarr_link(person: str | None, key: str) -> None:
    """One PATCH, since Trackhop drops a saved key when the address changes. It
    opens the API with the key Trackhop leaves for the command line in the
    person's folder (cli.json) at each start."""
    folder = "/data" if person is None else f"/data/users/{person}"
    try:
        local = json.loads(in_container("cat", f"{folder}/cli.json"))
        url, token = local["url"], local["key"]
    except (json.JSONDecodeError, KeyError, TypeError) as exc:
        raise TrackhopError(f"{folder}/cli.json holds no address and key ({type(exc).__name__})", -1) from exc
    config = curl_config(
        [f"Authorization: Bearer {token}", "Content-Type: application/json"],
        json.dumps({"lidarrUrl": LIDARR, "lidarrApiKey": key}),
        url=f"{url}/api/v1/settings",
        request="PATCH",
    )
    in_container("curl", "-sS", "--fail-with-body", "--max-time", "30", "--config", "-", stdin=config)


def ensure_lidarr_link(person: str | None, current: dict, key: str) -> None:
    if current.get("lidarrUrl") == LIDARR and current.get("lidarrApiKeySet"):
        log_debug(f"{label(person)} is already linked to Lidarr")
        return
    # Automatic sending stays off: Lidarr fetches the whole album of each song
    # sent, so each person picks what to send.
    save_lidarr_link(person, key)
    log(f"Pointed {label(person)} at Lidarr")


def main() -> int:
    if not wait_for_health(TRACKHOP_CONTAINER):
        die("Trackhop did not become healthy")
    try:
        # Each call to the command starts a Java process, over a second on a Pi.
        admin_settings = settings(None)
        disable_update_check(admin_settings)
        # A disabled Lidarr is never linked, and a link already saved stays:
        # Trackhop then reports each failed send itself.
        if not service_enabled("lidarr"):
            log_debug("lidarr is not enabled; Trackhop sends missing songs nowhere")
            return 0
        key = lidarr_api_key()
        ensure_lidarr_link(None, admin_settings, key)
        for person in people():
            try:
                ensure_lidarr_link(person, settings(person), key)
            except TrackhopError as exc:
                if exc.returncode != REFUSED:
                    raise
                log_warn(f"Cannot point {label(person)} at Lidarr ({exc}): is their 'API and command line' unticked?")
    except (TrackhopError, json.JSONDecodeError) as exc:
        die(f"Trackhop bootstrap failed: {exc}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
