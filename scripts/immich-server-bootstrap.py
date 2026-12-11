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
import os
import secrets
import subprocess

import pilib
from pilib import (
    OPENCLAW_UID,
    assistant_people,
    assistant_secret_dir,
    die,
    directory_lock,
    has_secret_file,
    log,
    log_debug,
    log_warn,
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
# Inside Immich, on its own port, with a call the plugin makes. Prints the
# HTTP status, or 0 when Immich did not answer at all.
TRY_KEY = """
const key = (await new Response(process.stdin).text()).trim();
const status = await fetch("http://localhost:2283/api/search/metadata", {
  method: "POST",
  headers: { "x-api-key": key, "content-type": "application/json" },
  body: JSON.stringify({ size: 1 }),
  signal: AbortSignal.timeout(30000),
}).then((response) => response.status, () => 0);
console.log(status);
"""


def key_answer(secret):
    """200 when the key works, 401/403 when Immich refuses it, 0 when it did
    not answer."""
    try:
        proc = subprocess.run(
            ["docker", "exec", "-i", CONTAINER, "node", "--input-type=module", "-e", TRY_KEY],
            input=secret,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return 0
    try:
        return int(proc.stdout.strip().splitlines()[-1])
    except (IndexError, ValueError):
        return 0


def mint_key(person, key_file):
    """False when Immich refused a key it was given: the bump that changed how
    keys are stored. Immich not answering is not that: the key is dropped and
    the next run tries again."""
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
        log_warn(f"could not mint {person['agent']}'s Immich key: psql failed")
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
            log_warn(f"could not write {person['agent']}'s Immich key: {exc.strerror}")
        else:
            # Already 0600: write_file_atomic writes through mkstemp.
            try:
                os.chown(key_file, OPENCLAW_UID, OPENCLAW_UID)
            except OSError:
                log_warn(f"could not hand {person['agent']}'s Immich key to the gateway's uid; it cannot read it")
            log(f"Minted {person['agent']}'s Immich key for the assistant")
            return True
    # A key that is not kept is dropped: the next run mints another, and they
    # would pile up in the person's Immich settings.
    if pilib.postgres_sql("immich", DROP_SQL, key_id=key_id).returncode != 0:
        log_warn(f"could not drop the untried key {key_id}; {person['agent']} can delete it in Immich")
    if answer in (401, 403):
        log_warn(f"Immich refused the key minted for {person['agent']}: has it changed how it stores keys?")
        return False
    if answer != 200:
        log_warn(f"Immich did not answer the key minted for {person['agent']}; the next run retries")
    return True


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
    if not pilib.wait_for_health(CONTAINER):
        log_warn(f"{CONTAINER} is not healthy; the next run mints the assistant's keys")
        return
    # Also taken by openclaw-bootstrap.py's morning photos: a timer's run that
    # lands on a start's would otherwise mint a second key for the same person.
    with directory_lock(key_dir):
        for person in people:
            key_file = key_dir / person["agent"]
            if not has_secret_file(key_file) and not mint_key(person, key_file):
                die(f"could not give the assistant an Immich key for {person['agent']}")


if __name__ == "__main__":
    main()
