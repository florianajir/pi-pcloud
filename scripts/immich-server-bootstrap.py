#!/usr/bin/env python3
"""Post-start for Immich: an API key per person for the family assistant.

config/openclaw/plugins/immich reads each person's photos with a key of that
person's own, limited to what it calls, so it sees their photos and nobody
else's. Immich's API mints a key only for the account that asks, so the row
goes in through Immich's database, as its ApiKeyService writes it (the secret's
SHA-256), and each key is tried against Immich before it is kept: a release
that changes how keys are stored fails here rather than in the plugin.

Only while the assistant runs: the people are those openclaw-bootstrap.py
caches from LLDAP, and each key goes to the directory compose mounts into the
gateway. An Immich account exists only after its owner's first sign-in, so
openclaw-immich.timer also runs this every morning. Between openclaw-bootstrap.py,
which caches the people, and openclaw-morning-photos-bootstrap.py, which gives
whoever has a key their morning job, in scripts/run-hooks.sh. Idempotent: a
person with a key is skipped.
"""

import hashlib
import json
import secrets

import pilib
from openclaw_lib import assistant_people, assistant_secret_dir, delete_departed_secrets, hand_to_gateway
from pilib import (
    die,
    directory_lock,
    docker_curl_status,
    has_secret_file,
    log,
    log_debug,
    log_error,
    service_enabled,
)

CONTAINER = "pi-immich"
# What the person sees under API keys in Immich's account settings, where they
# can delete it.
KEY_NAME = "Family assistant (OpenClaw)"
# What config/openclaw/plugins/immich calls, and nothing more.
PERMISSIONS = "asset.read,asset.view,album.read,person.read,user.read"
MINT_SQL = """
INSERT INTO api_key (name, key, "userId", permissions)
SELECT :'key_name', decode(:'key_hash', 'hex'), id, string_to_array(:'permissions', ',')::varchar[]
FROM "user" WHERE lower(email) = lower(:'email') AND "deletedAt" IS NULL
RETURNING id;
"""
DROP_SQL = "DELETE FROM api_key WHERE id = :'key_id';\n"


def key_answer(secret):
    """200 when the key works, 401/403 when Immich refuses it, 0 when it did
    not answer. Tried with a call the plugin makes."""
    status, _ = docker_curl_status(
        "POST",
        "http://immich-server:2283/api/search/metadata",
        [f"x-api-key: {secret}", "Content-Type: application/json"],
        json.dumps({"size": 1}),
    )
    return status


def mint_key(person, key_file):
    """False when the person has an Immich account and got no key for it."""
    secret = secrets.token_urlsafe(32)
    proc = pilib.postgres_sql(
        "immich",
        MINT_SQL,
        key_name=KEY_NAME,
        key_hash=hashlib.sha256(secret.encode()).hexdigest(),
        permissions=PERMISSIONS,
        email=person["email"],
    )
    if proc.returncode != 0:
        log_error(f"could not mint {person['agent']}'s Immich key: psql failed")
        return False
    key_id = proc.stdout.strip()
    if not key_id:
        log_debug(f"{person['agent']} has no Immich account yet")
        return True
    answer = key_answer(secret)
    if answer == 200:
        try:
            pilib.write_file_atomic(key_file, secret)
        except OSError as exc:
            log_error(f"could not write {person['agent']}'s Immich key: {exc.strerror}")
        else:
            # Already 0600: write_file_atomic writes through mkstemp.
            hand_to_gateway(key_file, f"{person['agent']}'s Immich key")
            log(f"Minted {person['agent']}'s Immich key for the assistant")
            return True
    elif answer in (401, 403):
        log_error(f"Immich refused the key minted for {person['agent']}: has it changed how it stores keys?")
    else:
        log_error(f"Immich did not answer the key minted for {person['agent']}")
    # A key that is not kept is dropped: the next run mints another, and they
    # would pile up in the person's Immich settings.
    if pilib.postgres_sql("immich", DROP_SQL, key_id=key_id).returncode != 0:
        log_error(f"could not drop the unused key {key_id}; {person['agent']} can delete it in Immich")
    return False


def main():
    if not service_enabled("openclaw"):
        log_debug("the assistant is off; no Immich key to mint")
        return
    everyone = assistant_people()
    key_dir = assistant_secret_dir("immich")
    if not everyone or key_dir is None:
        log_debug("no one to mint an Immich key for, or the key directory is not readable by this user")
        return
    with directory_lock(key_dir):
        delete_departed_secrets(key_dir, everyone, "Immich key")
    people = [person for person in everyone if person.get("email")]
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
            if not has_secret_file(key_file) and not mint_key(person, key_file):
                left_out.append(person["agent"])
    if left_out:
        die(f"could not give the assistant an Immich key for {', '.join(left_out)}")


if __name__ == "__main__":
    main()
