#!/usr/bin/env python3
"""Post-start for Immich: an API key per person for the family assistant.

config/openclaw/plugins/immich reads each person's photos with a key of that
person's own, limited to what it calls, so it sees their photos and nobody
else's.

Only while the assistant runs: the people are those openclaw-bootstrap.py
caches from LLDAP, and each key goes to the directory compose mounts into the
gateway. An Immich account exists only after its owner's first sign-in, so
pi-pcloud-people.timer also runs this every morning. Between
openclaw-bootstrap.py, which caches the people, and
openclaw-morning-photos-bootstrap.py, which gives whoever has a key their
morning job, in scripts/run-hooks.sh. Idempotent: a person with a key is
skipped.
"""

import pilib
from immich_server_lib import CONTAINER, mint_key
from openclaw_lib import assistant_people, assistant_secret_dir, hand_to_gateway
from pilib import (
    die,
    directory_lock,
    has_secret_file,
    log,
    log_debug,
    service_enabled,
)

KEY_NAME = "Family assistant (OpenClaw)"
# What config/openclaw/plugins/immich calls, and nothing more.
PERMISSIONS = "asset.read,asset.view,album.read,person.read,user.read"


def mint_assistant_key(person, key_file):
    """False when the person has an Immich account and got no key for it."""

    def store(secret):
        pilib.write_file_atomic(key_file, secret)
        # Already 0600: write_file_atomic writes through mkstemp.
        hand_to_gateway(key_file, f"{person['agent']}'s Immich key")
        log(f"Minted {person['agent']}'s Immich key for the assistant")

    return mint_key(person["agent"], person["email"], KEY_NAME, PERMISSIONS, store) is not False


def main():
    if not service_enabled("openclaw"):
        log_debug("the assistant is off; no Immich key to mint")
        return
    people = [person for person in assistant_people() if person.get("email")]
    key_dir = assistant_secret_dir("immich")
    if not people or key_dir is None:
        log_debug("no one to mint an Immich key for, or the key directory is not readable by this user")
        return
    if not pilib.container_is_running(CONTAINER):
        log_debug(f"{CONTAINER} is not running; no Immich key to mint")
        return
    if all(has_secret_file(key_dir / person["agent"]) for person in people):
        log_debug("everyone has their Immich key")
        return
    if not pilib.wait_for_health(CONTAINER):
        die(f"{CONTAINER} is not healthy; no Immich key was minted for the assistant")
    left_out = []
    # Also taken by openclaw-morning-photos-bootstrap.py: a timer's run that lands
    # on a start's would otherwise mint a second key for the same person.
    with directory_lock(key_dir):
        for person in people:
            key_file = key_dir / person["agent"]
            if not has_secret_file(key_file) and not mint_assistant_key(person, key_file):
                left_out.append(person["agent"])
    if left_out:
        die(f"could not give the assistant an Immich key for {', '.join(left_out)}")


if __name__ == "__main__":
    main()
