#!/usr/bin/env python3
"""Post-start for Yuvomi: creates its first administrator, through the endpoint
its setup page posts to, gives them EMAIL's address, and connects the Family
calendar.

Until an account exists, that page makes an administrator of whoever opens it
first. Yuvomi reads no group from Authelia: it links an administrator to the
first sign-in through Authelia with the same address, then closes password
sign-in (AUTH_ALLOW_PASSWORD_LOGIN). So nobody needs this account's password,
and no copy of PASSWORD is left there for a rotation to miss.

The calendar is connected in that account's only session. A later run could do it
with an API token alone, and only one with every right of an administrator can.
"""

import json
import re
import secrets

import pilib
from openclaw_lib import FAMILY_CALENDAR_URI, FAMILY_NEXTCLOUD_ACCOUNT, NEXTCLOUD, mint_app_password, occ
from pilib import (
    CurlError,
    die,
    docker,
    docker_curl,
    docker_curl_json,
    log,
    log_debug,
    log_warn,
    required,
    wait_for_health,
    wait_until,
)

CONTAINER = "pi-yuvomi"
API = "http://pi-yuvomi:3000/api/v1"
JSON = ("-H", "Content-Type: application/json")
# Yuvomi sets its session cookie on a secure connection alone.
OVER_TLS = ("-H", "X-Forwarded-Proto: https")
# What Yuvomi accepts; the name shows only in its settings.
USERNAME = re.compile(r"[a-zA-Z0-9._-]{3,64}")
BY_HAND = "connect a calendar by hand (docs/INSTALLATION.md)"
# Run in Yuvomi's image, which has neither curl nor wget.
FETCH = """fetch(process.argv[1], {signal: AbortSignal.timeout(5000)})
    .then(answer => process.exit(answer.ok ? 0 : 1), () => process.exit(1))"""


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


def create_administrator() -> tuple[str, ...]:
    """The headers of their session."""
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
    log(f"Created Yuvomi's administrator, {credentials['username']}")
    return session


def yuvomi_reaches(url: str) -> bool:
    return docker("exec", CONTAINER, "node", "-e", FETCH, url).returncode == 0


def connect_family_calendar(session: tuple[str, ...]) -> None:
    """With the account that owns it (openclaw-bootstrap.py): its app password
    opens that calendar, where a person's would open their whole Nextcloud."""
    running = pilib.container_is_running(NEXTCLOUD)
    if running and not wait_for_health(NEXTCLOUD):
        die(f"Nextcloud did not become healthy, so Yuvomi has no Family calendar: {BY_HAND}")
    if not running or occ("user:info", FAMILY_NEXTCLOUD_ACCOUNT).returncode != 0:
        log(f"Nextcloud has no Family calendar: {BY_HAND}")
        return
    nextcloud = f"https://nextcloud.{required('HOST_NAME')}"
    # On a fresh install, Traefik may still be waiting for its certificate.
    if not wait_until("Nextcloud, as Yuvomi reaches it", lambda: yuvomi_reaches(f"{nextcloud}/status.php"), 60, 2):
        die(f"Yuvomi cannot reach {nextcloud}: {BY_HAND}")
    password = mint_app_password(FAMILY_NEXTCLOUD_ACCOUNT, "Yuvomi")
    if not password:
        die(f"Nextcloud gave no app password for the Family calendar: {BY_HAND}")
    account = {
        "name": "Nextcloud",
        "caldavUrl": f"{nextcloud}/remote.php/dav",
        "username": FAMILY_NEXTCLOUD_ACCOUNT,
        "password": password,
    }
    accounts = f"{API}/calendar/caldav/accounts"
    try:
        added = docker_curl_json(*session, accounts, body=json.dumps(account))["data"]
        # The account also sees the calendars people show the family room, which
        # they did not choose to show here.
        path = f"/{FAMILY_NEXTCLOUD_ACCOUNT}/{FAMILY_CALENDAR_URI}/"
        family = next((calendar["url"] for calendar in added["calendars"] if calendar["url"].endswith(path)), None)
        if not family:
            die(f"Yuvomi found no Family calendar in Nextcloud: {BY_HAND}")
        choice = json.dumps({"calendarUrl": family, "enabled": True})
        docker_curl(*session, "-X", "PATCH", f"{accounts}/{added['accountId']}/calendars", body=choice)
    except CurlError as exc:
        die(f"Yuvomi could not connect the Family calendar ({exc}): {BY_HAND}")
    log("Connected Yuvomi to the Family calendar")


def main() -> int:
    if not wait_for_health(CONTAINER):
        die("Yuvomi did not become healthy")
    try:
        if docker_curl_json(f"{API}/version")["setup_required"]:
            session = create_administrator()
            try:
                connect_family_calendar(session)
            finally:
                docker_curl(*session, f"{API}/auth/logout", body="{}")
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
