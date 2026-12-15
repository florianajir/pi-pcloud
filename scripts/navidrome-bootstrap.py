#!/usr/bin/env python3
"""Post-start for Navidrome: create its first admin from .env's ADMIN_USER and
PASSWORD, through the endpoint its first-run page posts to.

Until an admin exists, Navidrome offers that page to whoever opens it first.
/auth/createAdmin answers 403 once one exists; the hook then checks that
ADMIN_USER signs in, so an account claimed from the LAN before it ran is loud.
scripts/rotate-password.sh changes this account's password with PASSWORD.
"""

import json

import pilib
from pilib import die, docker_curl, log, log_debug, wait_for_health

CONTAINER = "pi-navidrome"
NAVIDROME = "http://pi-navidrome:4533"


def post_status(path: str, credentials: dict) -> str:
    # --no-fail: a 401 or 403 is an answer here, not an error.
    return docker_curl(
        "-o", "/dev/null", "-w", "%{http_code}", "--no-fail",
        "-X", "POST", "-H", "Content-Type: application/json", f"{NAVIDROME}{path}",
        body=json.dumps(credentials),
    ).strip()


def main() -> int:
    user = pilib.get_env_value("ADMIN_USER")
    password = pilib.get_env_value("PASSWORD")
    if not (user and password):
        die("ADMIN_USER or PASSWORD is not set in .env; cannot create Navidrome's admin")
    if not wait_for_health(CONTAINER):
        die("Navidrome did not become healthy")

    credentials = {"username": user, "password": password}
    try:
        status = post_status("/auth/createAdmin", credentials)
        if status == "200":
            log(f"Created Navidrome's admin account {user}")
            return 0
        if status != "403":
            die(f"Navidrome's createAdmin answered HTTP {status}")
        login = post_status("/auth/login", credentials)
    except pilib.CurlError as exc:
        die(f"could not reach Navidrome: {exc}")
    if login != "200":
        die(
            f"Navidrome already has an admin, but {user} cannot sign in with PASSWORD (HTTP {login}): "
            "the first-run page was claimed before this hook ran, or the password was changed in Navidrome"
        )
    log_debug(f"Navidrome's admin {user} already exists")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
