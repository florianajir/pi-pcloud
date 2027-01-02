#!/usr/bin/env python3
"""Post-start for Yuvomi: creates its first administrator, through the endpoint
its setup page posts to, then names LLDAP's administrators who are not its own,
brings everyone's photo from there, and connects what else the stack runs: a quick link
to each service of the hub, the Family calendar and tasks, the contacts people
share, an Immich album for the screensaver, Paperless, the assistant, and the
public holidays of DEFAULT_LANGUAGE's country.

Until an account exists, that page makes an administrator of whoever opens it
first. The one made here is LLDAP's `admin`: Yuvomi links it to the first
sign-in through Authelia with its address, EMAIL, then closes password sign-in
(AUTH_ALLOW_PASSWORD_LOGIN). So nobody needs this account's password, and no
copy of PASSWORD is left there for a rotation to miss.

Nobody has signed in to anything when a new install first runs this. Hence the
token it keeps, with an administrator's rights: each later run, every morning
too, connects whoever has signed in since, and finds what they share. The
assistant alone is connected at the first run, since Yuvomi lets no token make another.
"""

import json
import re
import secrets
from pathlib import Path

import immich_server_lib as immich
import paperless_lib as paperless
import pilib
from openclaw_lib import (
    FAMILY_AGENT,
    FAMILY_CALENDAR_URI,
    FAMILY_NEXTCLOUD_ACCOUNT,
    FAMILY_TASKS_URI,
    NEXTCLOUD,
    assistant_secret_dir,
    hand_to_gateway,
    mint_app_password,
    occ,
)
from pilib import (
    ADMIN_GROUP,
    LLDAP_ADMIN,
    CurlError,
    bearer_api,
    die,
    directory_lock,
    docker,
    docker_curl,
    docker_curl_json,
    fix_ownership,
    lldap_graphql,
    lldap_sign_in,
    log,
    log_debug,
    log_error,
    log_warn,
    read_if_exists,
    read_json,
    required,
    service_enabled,
    wait_for_health,
    wait_until,
    write_file_atomic,
)

CONTAINER = "pi-yuvomi"
API = "http://pi-yuvomi:3000/api/v1"
JSON = ("-H", "Content-Type: application/json")
# Yuvomi sets its session cookie on a secure connection alone.
OVER_TLS = ("-H", "X-Forwarded-Proto: https")
HUB_SERVICES = pilib.PROJECT_DIR / "config" / "hub" / "services.json"
TOKEN_BY_HAND = "give it another (docs/TROUBLESHOOTING.md, Yuvomi)"
ASSISTANT_BY_HAND = "give the assistant a token of Yuvomi by hand (docs/AI.md)"
# The name of its key and of its album, in an administrator's Immich account.
# What Yuvomi's screensaver calls, and the album's creation.
IMMICH_NAME = "Yuvomi"
IMMICH_PERMISSIONS = "asset.read,asset.view,album.create"
# Reading comes with writing.
ASSISTANT_SCOPES = ["meals:write", "pantry:read", "shopping:write", "tasks:write", "waste:read"]
CALDAV_ACCOUNTS = f"{API}/calendar/caldav/accounts"
CONTACTS = f"{API}/contacts/cardav"
# The address books Nextcloud makes in every account: all its accounts, and whom
# the person wrote to lately.
GENERATED_BOOK = re.compile("/z-(server|app)-generated--")
# What Yuvomi takes, in characters of the image's data URL.
PHOTO_LIMIT = 768 * 1024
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
    email = required("EMAIL")
    credentials = {"username": LLDAP_ADMIN, "password": secrets.token_urlsafe(32)}
    create_account(credentials)
    session = sign_in(credentials)
    saved = docker_curl_json(*session, "-X", "PATCH", f"{API}/auth/me/profile", body=json.dumps({"email": email}))
    if saved["user"]["email"] != email:
        die("Yuvomi did not keep its administrator's address")
    log(f"Created Yuvomi's administrator, {LLDAP_ADMIN}")
    return session


def keep_token(session: tuple[str, ...], token_file: Path) -> None:
    # Without scopes: Yuvomi takes no other where it asks for an administrator.
    token = docker_curl_json(*session, f"{API}/auth/api-tokens", body=json.dumps({"name": "Pi Pcloud"}))["token"]
    # Already 0600: write_file_atomic writes through mkstemp.
    write_file_atomic(token_file, token)
    fix_ownership(token_file)


def read_lldap() -> tuple[list[dict], dict[tuple[str, str], str]]:
    """Its administrators, and {(username, address): photo} of everyone."""
    query = "{ groups { displayName users { id email } } users { id email avatar } }"
    found = lldap_graphql(lldap_sign_in(), query)
    members = [user for group in found["groups"] if group["displayName"] == ADMIN_GROUP for user in group["users"]]
    administrators = sorted((user for user in members if user["email"]), key=lambda user: user["id"])
    people = [user for user in found["users"] if user["email"] and user["avatar"]]
    return administrators, {(user["id"].lower(), user["email"].lower()): user["avatar"] for user in people}


def people_signed_in(auth: tuple[str, ...]) -> dict[tuple[str, str], dict]:
    """{(username, address): account}. Someone of LLDAP is recognised by both,
    since anyone may change the address in their own account, and never in one
    that has a password: a member can make those for guests, under any name and
    address."""
    return {
        (account["username"].lower(), (account["email"] or "").lower()): account
        for account in docker_curl_json(*auth, f"{API}/auth/users")["data"]
        if account["sso_only"] and not account["deactivated_at"]
    }


def name_waiting_administrators(auth: tuple[str, ...], administrators: list[dict]) -> None:
    """Yuvomi reads no group from Authelia, makes a member of whoever signs in,
    and lets no token appoint an administrator."""
    wanted = {(user["id"].lower(), user["email"].lower()) for user in administrators}
    names, addresses = ({user[key].lower() for user in administrators} for key in ("id", "email"))
    for (name, address), account in people_signed_in(auth).items():
        if account["role"] == "admin":
            continue
        if (name, address) in wanted:
            log_warn(
                f"{name} is an administrator in LLDAP and a member in Yuvomi: to make them one there too, an "
                "administrator of Yuvomi turns on System admin, under Settings > Household > Members"
            )
        elif name in names or address in addresses:
            log_warn(
                f"{name} has the username or the address of one of LLDAP's administrators in Yuvomi, not both: "
                "if it is theirs, make it an administrator in Yuvomi's settings"
            )


def give_photos(auth: tuple[str, ...], photos: dict[tuple[str, str], str], record: Path) -> None:
    """Yuvomi takes none from a sign-in. To whoever has none there, and once
    each: one they remove does not come back."""
    given = read_json(record, [])
    for person, account in people_signed_in(auth).items():
        name = person[0]
        if person not in photos or account["avatar_data"] or f"photo of {name}" in given:
            continue
        # LLDAP takes no other format.
        photo = f"data:image/jpeg;base64,{photos[person]}"
        if len(photo) > PHOTO_LIMIT:
            log_warn(f"{name}'s photo in LLDAP is over the 575 KB Yuvomi takes: put a smaller one in either")
            continue
        docker_curl(*auth, "-X", "PATCH", f"{API}/auth/users/{account['id']}", body=json.dumps({"avatar_data": photo}))
        remember(record, f"photo of {name}")
        log(f"Gave {name} their photo of LLDAP in Yuvomi")


def add_quick_links(auth: tuple[str, ...], record: Path) -> None:
    """One on Yuvomi's home for each service of the hub that is enabled. Once
    each: one they remove does not come back, unless its service was disabled
    since."""
    added = read_json(record, [])
    missing, disabled = [], []
    for service in read_json(HUB_SERVICES, []):
        if "yuvomi" in service["profiles"]:
            continue
        link = f"quick link to {service['host']}"
        enabled = service_enabled(",".join(service["profiles"]))
        if enabled and link not in added:
            missing.append(service)
        elif not enabled and link in added:
            disabled.append(link)
    if disabled:
        write_record(record, [done for done in added if done not in disabled])
    if not missing:
        return
    links = f"{API}/quick-links"
    by_hand = [link["url"] for link in docker_curl_json(*auth, links)["data"]]
    language = pilib.get_env_value("DEFAULT_LANGUAGE").partition("-")[0]
    for service in missing:
        host, name = service["host"], service["name"]
        # With the slash Yuvomi adds.
        url = f"https://{host}.{required('HOST_NAME')}/"
        if url not in by_hand:
            link = {"name": name.get(language, name["en"]), "url": url, "icon_name": service["icon"]}
            docker_curl(*auth, links, body=json.dumps(link))
            log(f"Added a quick link to {host} to Yuvomi's home")
        remember(record, f"quick link to {host}")


def yuvomi_reaches(url: str) -> bool:
    return docker("exec", CONTAINER, "node", "-e", FETCH, url).returncode == 0


def wait_for_route(service: str, url: str) -> None:
    # On a fresh install, Traefik may still be waiting for its certificate.
    if not wait_until(f"{service}, as Yuvomi reaches it", lambda: yuvomi_reaches(url), 60, 2):
        die(f"Yuvomi cannot reach {url}")


def family_nextcloud() -> str | None:
    """Nextcloud's address, when it runs and has the account of the family
    room's agent (openclaw-bootstrap.py)."""
    if not pilib.container_is_running(NEXTCLOUD):
        log_debug("Nextcloud is not running; Yuvomi has nothing of it to show")
        return None
    if not wait_for_health(NEXTCLOUD):
        die("Nextcloud did not become healthy, so Yuvomi shows nothing of it")
    if occ("user:info", FAMILY_NEXTCLOUD_ACCOUNT).returncode != 0:
        log_debug(f"Nextcloud has no {FAMILY_NEXTCLOUD_ACCOUNT} account yet")
        return None
    address = f"https://nextcloud.{required('HOST_NAME')}"
    wait_for_route("Nextcloud", f"{address}/status.php")
    return address


def family_login() -> dict[str, str]:
    """With an app password, which opens what is this account's or shared with
    it, where a person's would open their whole Nextcloud."""
    password = mint_app_password(FAMILY_NEXTCLOUD_ACCOUNT, "Yuvomi")
    if not password:
        die("Nextcloud gave no app password for Yuvomi")
    return {"name": "Nextcloud", "username": FAMILY_NEXTCLOUD_ACCOUNT, "password": password}


def family_accounts(auth: tuple[str, ...]) -> list[tuple[int, bool]]:
    """(id, whether it shows a calendar) of Yuvomi's CalDAV accounts for the
    family room's agent."""
    found = []
    for account in docker_curl_json(*auth, CALDAV_ACCOUNTS)["data"]:
        if account["username"] == FAMILY_NEXTCLOUD_ACCOUNT:
            calendars = docker_curl_json(*auth, f"{CALDAV_ACCOUNTS}/{account['id']}/calendars")["data"]
            found.append((account["id"], any(calendar["enabled"] for calendar in calendars)))
    return found


def connect_family_calendar(auth: tuple[str, ...], _owners: list[dict]) -> bool:
    for account, shows_one in family_accounts(auth):
        if shows_one:
            return True
        # Left by a run that broke off: Yuvomi adds an account with none shown.
        docker_curl(*auth, "-X", "DELETE", f"{CALDAV_ACCOUNTS}/{account}")
    nextcloud = family_nextcloud()
    if not nextcloud:
        return False
    account = family_login() | {"caldavUrl": f"{nextcloud}/remote.php/dav"}
    added = docker_curl_json(*auth, CALDAV_ACCOUNTS, body=json.dumps(account))["data"]
    # The account also sees the calendars people show the family room, which
    # they did not choose to show here.
    path = f"/{FAMILY_NEXTCLOUD_ACCOUNT}/{FAMILY_CALENDAR_URI}/"
    family = next((calendar["url"] for calendar in added["calendars"] if calendar["url"].endswith(path)), None)
    if not family:
        die("Yuvomi found no Family calendar in Nextcloud")
    choice = json.dumps({"calendarUrl": family, "enabled": True})
    docker_curl(*auth, "-X", "PATCH", f"{CALDAV_ACCOUNTS}/{added['accountId']}/calendars", body=choice)
    log("Connected Yuvomi to the Family calendar")
    return True


def connect_family_tasks(auth: tuple[str, ...], _owners: list[dict]) -> bool:
    """In the account that shows the calendar: the next run removes one that
    shows none, and the tasks with it."""
    account = next((account for account, shows_one in family_accounts(auth) if shows_one), None)
    # openclaw-bootstrap.py makes the list.
    if account is None or not service_enabled("openclaw") or not family_nextcloud():
        return False
    lists = f"{CALDAV_ACCOUNTS}/{account}/reminder-lists"
    path = f"/{FAMILY_NEXTCLOUD_ACCOUNT}/{FAMILY_TASKS_URI}/"
    found = docker_curl_json(*auth, f"{lists}?refresh=true")["data"]
    family = next((entry for entry in found if entry["listUrl"].endswith(path)), None)
    if not family:
        die("Yuvomi found no list of the family's tasks in Nextcloud")
    if not family["enabled"]:
        # The others are lists people show the family room.
        choice = {"listUrl": family["listUrl"], "enabled": True, "targetModule": "tasks"}
        docker_curl(*auth, "-X", "PATCH", lists, body=json.dumps(choice))
        log("Connected Yuvomi to the family's tasks in Nextcloud")
    return True


def family_contacts(auth: tuple[str, ...]) -> list[int]:
    """The accounts of Yuvomi's that read the address books shared with the
    family room's agent."""
    accounts = docker_curl_json(*auth, f"{CONTACTS}/accounts")["data"]
    return [account["id"] for account in accounts if account["username"] == FAMILY_NEXTCLOUD_ACCOUNT]


def turn_off_generated(auth: tuple[str, ...], books: list[dict]) -> None:
    """Yuvomi turns on whatever it finds, the ones Nextcloud generates included."""
    for book in books:
        if book["enabled"] and GENERATED_BOOK.search(book["url"]):
            docker_curl(*auth, "-X", "PUT", f"{CONTACTS}/addressbooks/{book['id']}", body='{"enabled": false}')


def find_address_books(auth: tuple[str, ...]) -> None:
    """Has Yuvomi look for the ones shared since, which its sync does not."""
    accounts = family_contacts(auth)
    if not accounts or not family_nextcloud():
        return
    for account in accounts:
        found = docker_curl_json(*auth, f"{CONTACTS}/accounts/{account}/addressbooks/refresh", body="{}")
        turn_off_generated(auth, found["data"])


def connect_contacts(auth: tuple[str, ...], _owners: list[dict]) -> bool:
    if family_contacts(auth):
        return True
    nextcloud = family_nextcloud()
    if not nextcloud:
        return False
    account = family_login() | {"cardavUrl": f"{nextcloud}/remote.php/dav"}
    added = docker_curl_json(*auth, f"{CONTACTS}/accounts", body=json.dumps(account))["data"]["account"]
    # From Yuvomi's own list: asking Nextcloud again could fail, and leave them
    # on for its next sync, whose contacts stay.
    turn_off_generated(auth, docker_curl_json(*auth, f"{CONTACTS}/accounts/{added['id']}/addressbooks")["data"])
    log("Connected Yuvomi to the contacts shared with the family assistant's Nextcloud account")
    return True


def connect_immich(auth: tuple[str, ...], owners: list[dict]) -> bool:
    """An album of its own, empty until someone fills it: without one, the
    screensaver shows everyone any photo of the account the key belongs to."""
    config = f"{API}/screensaver/config"
    # Not its address alone: Yuvomi keeps that one even when it refuses the rest.
    if docker_curl_json(*auth, config)["data"]["enabled"]:
        return True
    if not pilib.container_is_running(immich.CONTAINER):
        log_debug("Immich is not running; Yuvomi's screensaver has no photos")
        return False
    if not wait_for_health(immich.CONTAINER):
        die("Immich did not become healthy, so Yuvomi has none of its photos")
    address = f"https://immich.{required('HOST_NAME')}"
    wait_for_route("Immich", f"{address}/api/server/ping")

    def give(key: str) -> None:
        album = docker_curl_json(
            *JSON, "-H", f"x-api-key: {key}", f"{immich.IMMICH}/albums", body=json.dumps({"albumName": IMMICH_NAME})
        )
        settings = {"url": address, "apiKey": key, "albumId": album["id"]}
        docker_curl(*auth, "-X", "PUT", config, body=json.dumps(settings))

    for owner in owners:
        given = immich.mint_key(owner["id"], owner["email"], IMMICH_NAME, IMMICH_PERMISSIONS, give)
        if given:
            log(f"Connected Yuvomi's screensaver to the '{IMMICH_NAME}' album of {owner['id']}'s Immich account")
            return True
        if given is False:
            die("Yuvomi has no Immich key")
    return False


def connect_paperless(auth: tuple[str, ...], owners: list[dict]) -> bool:
    """Yuvomi lets its administrators alone search Paperless, and shows the
    others what they link."""
    accounts = f"{API}/documents/dms/accounts"
    if docker_curl_json(*auth, accounts)["data"]:
        return True
    if not pilib.container_is_running(paperless.CONTAINER):
        log_debug("Paperless is not running; Yuvomi has no documents to link")
        return False
    if not wait_for_health(paperless.CONTAINER, paperless.HEALTH_RETRIES):
        die("Paperless did not become healthy, so Yuvomi is not connected to it")
    address = f"https://docs.{required('HOST_NAME')}"
    wait_for_route("Paperless", address)
    for owner in owners:
        token = paperless.account_token(owner["email"], "Yuvomi's token")
        if token:
            account = {"provider": "paperless", "name": "Paperless", "base_url": address, "api_token": token}
            docker_curl(*auth, accounts, body=json.dumps(account))
            log(f"Connected Yuvomi to Paperless, with {owner['id']}'s account")
            return True
    log_debug("no administrator has signed in to Paperless yet")
    return False


def show_public_holidays(auth: tuple[str, ...], _owners: list[dict]) -> bool:
    preferences = f"{API}/preferences"
    if docker_curl_json(*auth, preferences)["data"]["holiday_country"]:
        return True
    # `FR` for fr-FR. Not compared with the countries Yuvomi lists: without
    # OpenHolidays, which it asks again later, they are down to six.
    country = pilib.get_env_value("DEFAULT_LANGUAGE").partition("-")[2]
    if not re.fullmatch("[A-Z]{2}", country):
        log_debug("DEFAULT_LANGUAGE names no country; Yuvomi shows no public holidays")
        return False
    choice = json.dumps({"holiday_country": country, "holiday_show_public": True})
    docker_curl(*auth, "-X", "PUT", preferences, body=choice)
    log(f"Set the country of Yuvomi's public holidays to {country}")
    return True


def show_quick_links(auth: tuple[str, ...], _owners: list[dict]) -> bool:
    """On the home of whoever has not arranged theirs: Yuvomi hides them."""
    preferences = f"{API}/preferences"
    if docker_curl_json(*auth, preferences)["data"]["dashboard_widgets_default"]:
        return True
    # Yuvomi's page adds the widgets left out, each as it is by default.
    layout = [{"id": "quicklinks", "visible": True, "size": "2x1"}]
    docker_curl(*auth, "-X", "PUT", preferences, body=json.dumps({"dashboard_widgets_default": layout}))
    log("Showed the quick links on Yuvomi's home")
    return True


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
    write_file_atomic(token_file, token)
    hand_to_gateway(token_file, "Yuvomi's token")
    log("Connected the assistant to Yuvomi")


# Each answers whether Yuvomi has it, connected by hand included.
LINKS = {
    "calendar": connect_family_calendar,
    "tasks": connect_family_tasks,
    "contacts": connect_contacts,
    "immich": connect_immich,
    "paperless": connect_paperless,
    "holidays": show_public_holidays,
    "quick links": show_quick_links,
}


def attempt(step, *args) -> tuple[bool, bool | None]:
    """Whether the step went through, and its answer: one that fails must not
    cost the others."""
    try:
        return True, step(*args)
    except SystemExit:
        pass
    except Exception as exc:
        # Any other by its type alone: a timeout's message holds the command.
        log_error(f"{step.__name__}: {exc if isinstance(exc, CurlError) else type(exc).__name__}")
    return False, None


def write_record(record: Path, done: list[str]) -> None:
    write_file_atomic(record, json.dumps(done))
    fix_ownership(record)


def remember(record: Path, done: str) -> None:
    write_record(record, [*read_json(record, []), done])


def connect_services(auth: tuple[str, ...], administrators: list[dict], record: Path) -> bool:
    """Whether none failed. Each link is made once: the record keeps one that an
    administrator removed from coming back."""
    # LLDAP's own account is often nobody's: no photo of theirs, no document.
    owners = [user for user in administrators if user["id"] != LLDAP_ADMIN] or administrators
    connected = read_json(record, [])
    all_well = True
    for name, connect in LINKS.items():
        if name in connected:
            continue
        went_well, made = attempt(connect, auth, owners)
        all_well = all_well and went_well
        if made:
            remember(record, name)
    return all_well


def set_up(token_file: Path, record: Path) -> bool:
    """Whether the assistant has its token, when there is one."""
    session = create_administrator()
    try:
        record.unlink(missing_ok=True)
        # The assistant's only chance is not to be lost with the hook's token,
        # whose absence ends the run in main().
        attempt(keep_token, session, token_file)
        return attempt(connect_assistant, session)[0]
    finally:
        docker_curl(*session, f"{API}/auth/logout", body="{}")


def bring_up_to_date(token: str, record: Path) -> bool:
    """Whether nothing failed."""
    # A page for administrators alone.
    status, _ = bearer_api(API, token, "GET", "/auth/api-tokens")
    if status in (401, 403):
        die(f"Yuvomi refuses this hook's token, or an administrator's rights to it: {TOKEN_BY_HAND}")
    auth = (*JSON, "-H", f"Authorization: Bearer {token}")
    administrators, photos = read_lldap()
    done = [
        attempt(name_waiting_administrators, auth, administrators)[0],
        attempt(give_photos, auth, photos, record)[0],
        attempt(add_quick_links, auth, record)[0],
        attempt(find_address_books, auth)[0],
        connect_services(auth, administrators, record),
    ]
    return all(done)


def main() -> int:
    if not wait_for_health(CONTAINER):
        die("Yuvomi did not become healthy")
    state = pilib.resolve_data_location_path() / "yuvomi"
    token_file, record = state / "secrets" / "admin-token", state / "connected.json"
    token_file.parent.mkdir(mode=0o700, exist_ok=True)
    fix_ownership(token_file.parent)
    all_well = True
    # The timer's run may land on a start's.
    with directory_lock(token_file.parent):
        try:
            if docker_curl_json(f"{API}/version")["setup_required"]:
                all_well = set_up(token_file, record)
            token = (read_if_exists(token_file) or "").strip()
            if token:
                all_well = bring_up_to_date(token, record) and all_well
            takes_passwords = docker_curl_json(f"{API}/auth/oidc/config")["password_login_enabled"]
            if not token and takes_passwords:
                die(
                    "This hook has no token of Yuvomi's, where no administrator has signed in yet: open it with "
                    f"EMAIL's account and {TOKEN_BY_HAND}. If that account is no administrator there, start over "
                    "with an empty DATA_LOCATION/yuvomi"
                )
            if not token:
                log_warn(f"This hook has no token of Yuvomi's to connect anything with: {TOKEN_BY_HAND}")
            if takes_passwords:
                log_warn(
                    "Yuvomi takes passwords until one of its administrators has signed in through Authelia: "
                    "open it with EMAIL's account"
                )
        except CurlError as exc:
            die(f"Yuvomi or LLDAP: {exc}")
    if not all_well:
        die("Yuvomi is set up in part only. Unless told otherwise above, the next run tries again")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
