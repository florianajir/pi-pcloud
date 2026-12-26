#!/usr/bin/env python3
"""Post-start for Immich: the dashboards' API key, and one per person for the
family assistant.

Homepage's widget and Grafana's Storage row read /api/server/statistics, which
Immich answers to an administrator alone, with a key that opens nothing else.

config/openclaw/plugins/immich reads each person's photos with a key of that
person's own, limited to what it calls, so it sees their photos and nobody
else's.

The assistant's only while it runs: the people are those openclaw-bootstrap.py
caches from LLDAP, and each key goes to the directory compose mounts into the
gateway. An Immich account exists only after its owner's first sign-in, so
pi-pcloud-people.timer also runs this every morning. Between
openclaw-bootstrap.py, which caches the people, and
openclaw-morning-photos-bootstrap.py, which gives whoever has a key their
morning job, in scripts/run-hooks.sh. Idempotent: whoever has a key is skipped.
"""

import pilib
from immich_server_lib import CONTAINER, IMMICH, mint_key
from openclaw_lib import assistant_people, assistant_secret_dir, hand_to_gateway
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

KEY_NAME = "Family assistant (OpenClaw)"
# What config/openclaw/plugins/immich calls, and nothing more.
PERMISSIONS = "asset.read,asset.view,album.read,person.read,user.read"
# The dashboards', in the settings of the first administrator.
DASHBOARD_KEY_NAME = "Dashboards"
DASHBOARD_PERMISSION = "server.statistics"
FIRST_ADMIN_SQL = """
SELECT email FROM "user" WHERE "isAdmin" AND "deletedAt" IS NULL ORDER BY "createdAt" LIMIT 1;
"""


def mint_assistant_key(person, key_file):
    """False when the person has an Immich account and got no key for it."""

    def store(secret):
        pilib.write_file_atomic(key_file, secret)
        # Already 0600: write_file_atomic writes through mkstemp.
        hand_to_gateway(key_file, f"{person['agent']}'s Immich key")
        log(f"Minted {person['agent']}'s Immich key for the assistant")

    return mint_key(person["agent"], person["email"], KEY_NAME, PERMISSIONS, store) is not False


def ensure_assistant_keys():
    """The people left without one although they have an Immich account."""
    if not service_enabled("openclaw"):
        log_debug("the assistant is off; no Immich key to mint for it")
        return []
    people = [person for person in assistant_people() if person.get("email")]
    key_dir = assistant_secret_dir("immich")
    if not people or key_dir is None:
        log_debug("no one to mint an Immich key for, or the key directory is not readable by this user")
        return []
    if all(has_secret_file(key_dir / person["agent"]) for person in people):
        log_debug("everyone has their Immich key")
        return []
    left_out = []
    # Also taken by openclaw-morning-photos-bootstrap.py: a timer's run that lands
    # on a start's would otherwise mint a second key for the same person.
    with directory_lock(key_dir):
        for person in people:
            key_file = key_dir / person["agent"]
            if not has_secret_file(key_file) and not mint_assistant_key(person, key_file):
                left_out.append(person["agent"])
    return left_out


def dashboard_key_answer(secret):
    """As immich_server_lib.key_answer, with the page the dashboards read."""
    return docker_curl_status("GET", f"{IMMICH}/server/statistics", [f"x-api-key: {secret}"])[0]


def ensure_dashboard_key():
    """False when the dashboards are left without a key. One that works is kept,
    whoever made it."""
    current = pilib.widget_secret("immich_api_key")
    answer = dashboard_key_answer(current) if current else 401
    if answer == 200:
        log_debug("the dashboards' Immich key is in place")
        return True
    if answer not in (401, 403):
        log_error("Immich did not answer the dashboards' key; it was left as it is")
        return False
    found = pilib.postgres_sql("immich", FIRST_ADMIN_SQL)
    if found.returncode != 0:
        log_error("could not read Immich's administrators: psql failed")
        return False
    email = found.stdout.strip()
    if not email:
        log_debug("Immich has no administrator yet; no key for the dashboards")
        return True

    def store(secret):
        pilib.store_widget_secret("immich_api_key", secret)
        log("Stored an Immich key for Homepage and Grafana")

    minted = mint_key(
        "the dashboards", email, DASHBOARD_KEY_NAME, DASHBOARD_PERMISSION, store, answer_to=dashboard_key_answer
    )
    return minted is not False


def main():
    if not pilib.container_is_running(CONTAINER):
        log_debug(f"{CONTAINER} is not running; no Immich key to mint")
        return
    if not pilib.wait_for_health(CONTAINER):
        die(f"{CONTAINER} is not healthy; no Immich key was checked or minted")
    left_out = ensure_assistant_keys()
    if not ensure_dashboard_key():
        left_out.append("the dashboards")
    if left_out:
        die(f"no working Immich key for {', '.join(left_out)}")


if __name__ == "__main__":
    main()
