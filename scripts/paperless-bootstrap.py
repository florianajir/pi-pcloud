#!/usr/bin/env python3
"""Post-start for Paperless-ngx: an API token per person for the family
assistant.

config/openclaw/plugins/paperless searches the documents with the token of the
person who asks, so Paperless's own permissions decide what they see: all of
them for an administrator, what an administrator granted for anyone else. The
accounts come from SSO and have no local password, so `POST /api/token/` cannot
issue one; Django REST framework's `drf_create_token`, which Paperless ships
with the token authentication it accepts, returns the account's token and
creates it when there is none. It never replaces one: an app the person signed
in with keeps working, and a token they regenerate in Paperless reaches the
assistant on the next run.

An account exists only after its owner's first sign-in, so openclaw-paperless.timer also
runs this every morning. After openclaw-bootstrap.py, which caches the people,
in scripts/run-hooks.sh. Idempotent: a file already holding the token is left
alone.
"""

import os
import re
import subprocess

import pilib
from pilib import (
    OPENCLAW_UID,
    assistant_people,
    assistant_secret_dir,
    die,
    directory_lock,
    log,
    log_debug,
    log_warn,
    service_enabled,
)

CONTAINER = "pi-paperless"
# The image's s6 environment, which a bare `docker exec` lacks: without it
# Django finds no PAPERLESS_SECRET_KEY and refuses to start.
MANAGE = ["docker", "exec", "-w", "/usr/src/paperless/src", CONTAINER, "/command/with-contenv"]
MANAGE += ["s6-setuidgid", "paperless", "python3", "manage.py"]
GENERATED = re.compile(r"^Generated token (\S+) for user ", re.MULTILINE)


def account_token(person):
    """The account's token, None when the person has not signed in yet."""
    try:
        proc = subprocess.run(
            [*MANAGE, "drf_create_token", person["id"]], capture_output=True, text=True, timeout=180, check=False
        )
    except subprocess.TimeoutExpired:
        die(f"Paperless did not answer for {person['agent']}'s token in time")
    # drf_create_token's own message: any other "does not exist" (a missing
    # table after a failed migration) is a failure, not a person to skip.
    if proc.returncode != 0 and f"user {person['id']} does not exist" in proc.stderr:
        return None
    match = GENERATED.search(proc.stdout)
    if proc.returncode != 0 or match is None:
        # Never the output itself: on success it holds the token.
        die(f"drf_create_token failed for {person['agent']} (exit {proc.returncode}): has Paperless dropped it?")
    return match.group(1)


def write_token(person, token_file, token):
    try:
        current = token_file.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        current = ""
    if current == token:
        log_debug(f"{person['agent']}'s Paperless token is in place")
        return
    pilib.write_file_atomic(token_file, token)
    # Already 0600: write_file_atomic writes through mkstemp.
    try:
        os.chown(token_file, OPENCLAW_UID, OPENCLAW_UID)
    except OSError:
        log_warn(f"could not hand {person['agent']}'s Paperless token to the gateway's uid; it cannot read it")
    log(f"Gave the assistant {person['agent']}'s Paperless token")


def main():
    if not service_enabled("openclaw"):
        log_debug("the assistant is off; no Paperless token to hand over")
        return
    people = assistant_people()
    token_dir = assistant_secret_dir("paperless")
    if not people or token_dir is None:
        log_debug("no one to give a Paperless token, or the token directory is not readable by this user")
        return
    if not pilib.container_is_running(CONTAINER):
        log_debug(f"{CONTAINER} is not running; no Paperless token to hand over")
        return
    if not pilib.wait_for_health(CONTAINER):
        log_warn(f"{CONTAINER} is not healthy; the next run hands over the assistant's tokens")
        return
    # A timer's run that lands on a start's would otherwise write the same file twice.
    with directory_lock(token_dir):
        for person in people:
            token = account_token(person)
            if token is None:
                log_debug(f"{person['agent']} has no Paperless account yet")
                continue
            write_token(person, token_dir / person["agent"], token)


if __name__ == "__main__":
    main()
