#!/usr/bin/env python3
"""Post-start for Yuvomi: creates its first administrator, through the endpoint
its setup page posts to, gives them EMAIL's address, and connects what else the
stack runs: the Family calendar, an Immich album for the screensaver, Paperless,
the assistant, and the public holidays of DEFAULT_LANGUAGE's country.

Until an account exists, that page makes an administrator of whoever opens it
first. Yuvomi reads no group from Authelia: it links an administrator to the
first sign-in through Authelia with the same address, then closes password
sign-in (AUTH_ALLOW_PASSWORD_LOGIN). So nobody needs this account's password,
and no copy of PASSWORD is left there for a rotation to miss.

All of it is connected in that account's only session. A later run could do it
with an API token alone, and only one with every right of an administrator can.
Hence after the hooks of what it connects, in scripts/run-hooks.sh.
"""

import json
import re
import secrets

import immich_server_lib as immich
import paperless_lib as paperless
import pilib
from openclaw_lib import (
    FAMILY_AGENT,
    FAMILY_CALENDAR_URI,
    FAMILY_NEXTCLOUD_ACCOUNT,
    NEXTCLOUD,
    assistant_secret_dir,
    hand_to_gateway,
    mint_app_password,
    occ,
)
from pilib import (
    CurlError,
    die,
    docker,
    docker_curl,
    docker_curl_json,
    log,
    log_debug,
    log_error,
    log_warn,
    required,
    service_enabled,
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
IMMICH_BY_HAND = "give Yuvomi an Immich key and an album by hand (docs/INSTALLATION.md)"
PAPERLESS_BY_HAND = "add Paperless to Yuvomi by hand (docs/INSTALLATION.md)"
ASSISTANT_BY_HAND = "give the assistant a token of Yuvomi by hand (docs/AI.md)"
# The name of its key and of its album, in EMAIL's Immich account. What Yuvomi's
# screensaver calls, and the album's creation.
IMMICH_NAME = "Yuvomi"
IMMICH_PERMISSIONS = "asset.read,asset.view,album.create"
# Reading comes with writing.
ASSISTANT_SCOPES = ["meals:write", "shopping:write", "tasks:write"]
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


def wait_for_route(service: str, url: str, by_hand: str) -> None:
    # On a fresh install, Traefik may still be waiting for its certificate.
    if not wait_until(f"{service}, as Yuvomi reaches it", lambda: yuvomi_reaches(url), 60, 2):
        die(f"Yuvomi cannot reach {url}: {by_hand}")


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
    wait_for_route("Nextcloud", f"{nextcloud}/status.php", BY_HAND)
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


def connect_immich(session: tuple[str, ...]) -> None:
    """An album of its own, empty until someone fills it: without one, the
    screensaver shows everyone any photo of the account the key belongs to."""
    if not pilib.container_is_running(immich.CONTAINER):
        log_debug("Immich is not running; Yuvomi's screensaver has no photos")
        return
    if not wait_for_health(immich.CONTAINER):
        die(f"Immich did not become healthy, so Yuvomi has none of its photos: {IMMICH_BY_HAND}")
    address = f"https://immich.{required('HOST_NAME')}"
    wait_for_route("Immich", f"{address}/api/server/ping", IMMICH_BY_HAND)

    def give(key: str) -> None:
        album = docker_curl_json(
            *JSON, "-H", f"x-api-key: {key}", f"{immich.IMMICH}/albums", body=json.dumps({"albumName": IMMICH_NAME})
        )
        settings = {"url": address, "apiKey": key, "albumId": album["id"]}
        docker_curl(*session, "-X", "PUT", f"{API}/screensaver/config", body=json.dumps(settings))
        log(f"Connected Yuvomi's screensaver to the '{IMMICH_NAME}' album of EMAIL's Immich account")

    given = immich.mint_key("Yuvomi", required("EMAIL"), IMMICH_NAME, IMMICH_PERMISSIONS, give)
    if given is None:
        log(f"EMAIL's account has yet to sign in to Immich: {IMMICH_BY_HAND}")
    elif not given:
        die(f"Yuvomi has no Immich key: {IMMICH_BY_HAND}")


def connect_paperless(session: tuple[str, ...]) -> None:
    """With the token of EMAIL's account: Yuvomi lets its administrators alone
    search Paperless, and shows the others what they link."""
    if not pilib.container_is_running(paperless.CONTAINER):
        log_debug("Paperless is not running; Yuvomi has no documents to link")
        return
    if not wait_for_health(paperless.CONTAINER, paperless.HEALTH_RETRIES):
        die(f"Paperless did not become healthy, so Yuvomi is not connected to it: {PAPERLESS_BY_HAND}")
    address = f"https://docs.{required('HOST_NAME')}"
    wait_for_route("Paperless", address, PAPERLESS_BY_HAND)
    token = paperless.account_token(required("EMAIL"), "Yuvomi's token")
    if not token:
        log(f"EMAIL's account has yet to sign in to Paperless: {PAPERLESS_BY_HAND}")
        return
    account = {"provider": "paperless", "name": "Paperless", "base_url": address, "api_token": token}
    try:
        docker_curl(*session, f"{API}/documents/dms/accounts", body=json.dumps(account))
    except CurlError as exc:
        die(f"Yuvomi could not add Paperless ({exc}): {PAPERLESS_BY_HAND}")
    log("Connected Yuvomi to Paperless")


def connect_assistant(session: tuple[str, ...]) -> None:
    """With an account of its own, and a token limited to what its tools do: an
    administrator's would show it the tasks they keep private."""
    if not service_enabled("openclaw"):
        log_debug("The assistant is off; it has no use for Yuvomi's lists")
        return
    token_dir = assistant_secret_dir("yuvomi")
    if token_dir is None:
        die(f"The assistant's token directory is not readable by this user: {ASSISTANT_BY_HAND}")
    member = {"username": "assistant", "display_name": "Assistant", "password": secrets.token_urlsafe(32)}
    try:
        account = docker_curl_json(*session, f"{API}/auth/users", body=json.dumps(member))["user"]
        wanted = {"name": "Family assistant", "scopes": ASSISTANT_SCOPES, "subject_user_id": account["id"]}
        token = docker_curl_json(*session, f"{API}/auth/api-tokens", body=json.dumps(wanted))["token"]
    except CurlError as exc:
        die(f"Yuvomi gave the assistant no token ({exc}): {ASSISTANT_BY_HAND}")
    token_file = token_dir / FAMILY_AGENT
    # Already 0600: write_file_atomic writes through mkstemp.
    pilib.write_file_atomic(token_file, token)
    hand_to_gateway(token_file, "Yuvomi's token")
    log("Connected the assistant to Yuvomi's lists, tasks and meals")


def show_public_holidays(session: tuple[str, ...]) -> None:
    # `FR` for fr-FR. Not compared with the countries Yuvomi lists: without
    # OpenHolidays, which it asks again later, they are down to six.
    country = pilib.get_env_value("DEFAULT_LANGUAGE").partition("-")[2]
    if not re.fullmatch("[A-Z]{2}", country):
        log_debug("DEFAULT_LANGUAGE names no country; Yuvomi shows no public holidays")
        return
    choice = json.dumps({"holiday_country": country, "holiday_show_public": True})
    try:
        docker_curl(*session, "-X", "PUT", f"{API}/preferences", body=choice)
    except CurlError as exc:
        die(f"Yuvomi could not set its public holidays ({exc}): choose a country in its settings")
    log(f"Set the country of Yuvomi's public holidays to {country}")


def connect_services(session: tuple[str, ...]) -> bool:
    """Whether all went well. One that fails must not cost the others: this
    session is the only one."""
    connected = True
    links = (connect_family_calendar, connect_immich, connect_paperless, connect_assistant, show_public_holidays)
    for connect in links:
        try:
            connect(session)
        except SystemExit:
            connected = False
        except Exception as exc:
            # Its type alone: the message of a timeout holds the command.
            log_error(f"{connect.__name__}: {type(exc).__name__}")
            connected = False
    return connected


def main() -> int:
    connected = True
    if not wait_for_health(CONTAINER):
        die("Yuvomi did not become healthy")
    try:
        if docker_curl_json(f"{API}/version")["setup_required"]:
            session = create_administrator()
            try:
                connected = connect_services(session)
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
    if not connected:
        die("What failed above is not tried again: Yuvomi lets nobody but its administrators connect it")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
