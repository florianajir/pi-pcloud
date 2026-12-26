#!/usr/bin/env python3
"""Post-start for Yuvomi: creates its first administrator, through the endpoint
its setup page posts to, and gives them EMAIL's address.

Until an account exists, that page makes an administrator of whoever opens it
first. Yuvomi reads no group from Authelia: it links an administrator to the
first sign-in through Authelia with the same address, then closes password
sign-in (AUTH_ALLOW_PASSWORD_LOGIN). So nobody needs this account's password,
and no copy of PASSWORD is left there for a rotation to miss.
"""

import json
import re
import secrets

import pilib
from pilib import CurlError, die, docker_curl, docker_curl_json, log, log_debug, log_warn, required, wait_for_health

CONTAINER = "pi-yuvomi"
API = "http://pi-yuvomi:3000/api/v1"
JSON = ("-H", "Content-Type: application/json")
# Yuvomi sets its session cookie on a secure connection alone.
OVER_TLS = ("-H", "X-Forwarded-Proto: https")
# What Yuvomi accepts; the name shows only in its settings.
USERNAME = re.compile(r"[a-zA-Z0-9._-]{3,64}")


def create_account(credentials: dict) -> None:
    account = credentials | {"display_name": credentials["username"], "timezone": pilib.get_env_value("TIMEZONE")}
    # `fr` for fr-FR; Yuvomi refuses a language it lacks, and defaults to English.
    language = pilib.get_env_value("DEFAULT_LANGUAGE").partition("-")[0]
    try:
        docker_curl(*JSON, f"{API}/auth/setup", body=json.dumps(account | {"language": language}))
    except CurlError:
        docker_curl(*JSON, f"{API}/auth/setup", body=json.dumps(account))


def sign_in(credentials: dict) -> tuple[str, ...]:
    """The headers of a session."""
    answer = docker_curl("-i", *JSON, *OVER_TLS, f"{API}/auth/login", body=json.dumps(credentials))
    cookies = dict(re.findall(r"^set-cookie: ([^=\s]+)=([^;\s]*)", answer, re.IGNORECASE | re.MULTILINE))
    if "csrf-token" not in cookies:
        die("Yuvomi's sign-in returned no session; its API changed")
    cookie = "; ".join(f"{name}={value}" for name, value in cookies.items())
    return (*JSON, *OVER_TLS, "-H", f"Cookie: {cookie}", "-H", f"X-CSRF-Token: {cookies['csrf-token']}")


def create_administrator() -> None:
    name, email = required("ADMIN_USER"), required("EMAIL")
    credentials = {
        "username": name if USERNAME.fullmatch(name) else "admin",
        "password": secrets.token_urlsafe(32),
    }
    create_account(credentials)
    session = sign_in(credentials)
    saved = docker_curl_json(*session, "-X", "PATCH", f"{API}/auth/me/profile", body=json.dumps({"email": email}))
    if saved["user"]["email"] != email:
        die("Yuvomi did not keep its administrator's address")
    docker_curl(*session, f"{API}/auth/logout", body="{}")
    log(f"Created Yuvomi's administrator, {credentials['username']}")


def main() -> int:
    if not wait_for_health(CONTAINER):
        die("Yuvomi did not become healthy")
    try:
        if docker_curl_json(f"{API}/version")["setup_required"]:
            create_administrator()
        if docker_curl_json(f"{API}/auth/oidc/config")["password_login_enabled"]:
            log_warn(
                "Yuvomi's administrator has yet to sign in: open it with EMAIL's account. If that account is no "
                "administrator there, start over with an empty DATA_LOCATION/yuvomi"
            )
        else:
            log_debug("Yuvomi's administrator signs in through Authelia")
    except CurlError as exc:
        die(f"Yuvomi's API: {exc}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
