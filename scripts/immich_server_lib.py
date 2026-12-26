"""Minting an Immich API key for someone, for the scripts that hand one to
another service.

Immich's API mints a key only for the account that asks, so the row goes in
through Immich's database, as its ApiKeyService writes it (the secret's
SHA-256), and each key is tried against Immich before it is used: a release that
changes how keys are stored fails here rather than in the service given one.
"""

import hashlib
import json
import secrets

import pilib
from pilib import CurlError, docker_curl_status, log_debug, log_error

CONTAINER = "pi-immich"
IMMICH = "http://immich-server:2283/api"
MINT_SQL = """
INSERT INTO api_key (name, key, "userId", permissions)
SELECT :'key_name', decode(:'key_hash', 'hex'), id, string_to_array(:'permissions', ',')::varchar[]
FROM "user" WHERE lower(email) = lower(:'email') AND "deletedAt" IS NULL
RETURNING id;
"""
DROP_SQL = "DELETE FROM api_key WHERE id = :'key_id';\n"


def key_answer(secret: str) -> int:
    """200 when the key works, 401/403 when Immich refuses it, 0 when it did
    not answer. Tried with a call that asset.read opens."""
    status, _ = docker_curl_status(
        "POST",
        f"{IMMICH}/search/metadata",
        [f"x-api-key: {secret}", "Content-Type: application/json"],
        json.dumps({"size": 1}),
    )
    return status


def mint_key(who: str, email: str, name: str, permissions: str, use, answer_to=key_answer) -> bool | None:
    """Calls use(secret) with a key that works, of the account with this address.
    None when it has no Immich account yet, False when it has one and use() did
    not get its key, or raised. <name> is what the person sees under API keys in
    Immich's account settings, where they can delete it. answer_to(secret) tries
    the key, with a call its permissions open."""
    secret = secrets.token_urlsafe(32)
    proc = pilib.postgres_sql(
        "immich",
        MINT_SQL,
        key_name=name,
        key_hash=hashlib.sha256(secret.encode()).hexdigest(),
        permissions=permissions,
        email=email,
    )
    if proc.returncode != 0:
        log_error(f"could not mint {who}'s Immich key: psql failed")
        return False
    key_id = proc.stdout.strip()
    if not key_id:
        log_debug(f"{who} has no Immich account yet")
        return None
    answer = answer_to(secret)
    if answer == 200:
        try:
            use(secret)
        except (OSError, CurlError) as exc:
            log_error(f"could not hand over {who}'s Immich key: {exc}")
        else:
            return True
    elif answer in (401, 403):
        log_error(f"Immich refused the key minted for {who}: has it changed how it stores keys?")
    else:
        log_error(f"Immich did not answer the key minted for {who}")
    # A key that is not used is dropped: the next run mints another, and they
    # would pile up in the person's Immich settings.
    if pilib.postgres_sql("immich", DROP_SQL, key_id=key_id).returncode != 0:
        log_error(f"could not drop the unused key {key_id}; it can be deleted in Immich")
    return False
