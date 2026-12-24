#!/usr/bin/env python3
"""Post-start for Dockhand, through its API: closes it to whoever is not signed in,
then sets its OIDC provider, its ntfy channel and its time zone.

    dockhand-oidc-bootstrap.py                  at every start
    dockhand-oidc-bootstrap.py rotate-password  gives PASSWORD to the local administrator
                                                and prints its name, or nothing without one

DISABLE_LOCAL_LOGIN closes the password sign-in, not the API, which only wants a
session. Dockhand has no variable or command that opens one, and gives an API token
only to someone signed in; kept on disk, that token would open every container of the
host. So each run writes itself a session in Dockhand's database, and closes it.
"""

import contextlib
import hashlib
import json
import secrets
import sys

import pilib
from pilib import (
    die,
    docker,
    docker_curl_status,
    get_env_value,
    log,
    log_debug,
    log_warn,
    wait_for_health,
)

CONTAINER = "pi-dockhand"
API = f"http://{CONTAINER}:3000/api"
# Dockhand sits alone with Traefik on this network.
pilib.DOCKER_CURL_NETWORK = "dockhand"
DATABASE = "/app/data/db/dockhand.db"
# In Dockhand's volume, so a wiped database takes them along.
OIDC_RECORD = "/app/data/.pi-pcloud-oidc-secret.sha256"
NTFY_RECORD = "/app/data/.pi-pcloud-ntfy-url.sha256"

NTFY_ENV_FILE = pilib.PROJECT_DIR / "config/ntfy/ntfy.env"
CHANNEL = {"type": "apprise", "name": "Dockhand ntfy", "enabled": True}
# No container_unhealthy: Uptime Kuma's docker monitors already alert on it, after a
# retry budget and grouped by tier, while Dockhand pushes on the first failed probe.
EVENTS = ["container_oom"]


def required(key: str) -> str:
    return get_env_value(key) or die(f"{key} is not set in .env")


# --- Dockhand's API and database ---


def request(session: str, method: str, path: str, body=None) -> tuple[int, str]:
    headers = ["Content-Type: application/json", f"Cookie: dockhand_session={session}"]
    return docker_curl_status(method, API + path, headers, None if body is None else json.dumps(body))


def api(session: str, method: str, path: str, body=None):
    status, answer = request(session, method, path, body)
    if not 200 <= status < 300:
        # Without its answer, where a database error repeats the values sent.
        die(f"Dockhand answered HTTP {status} to {method} {path}")
    return json.loads(answer)


def sqlite(sql: str) -> str:
    proc = docker("exec", "-i", CONTAINER, "sqlite3", "-batch", DATABASE, input=f".timeout 10000\n{sql}\n")
    if proc.returncode != 0:
        die(f"Dockhand's database refused a statement: {proc.stderr.strip()}")
    return proc.stdout.strip()


@contextlib.contextmanager
def signed_in():
    """A session of the oldest account, the administrator that require_sign_in made.
    Its end date is for a run killed before it could close it."""
    session = secrets.token_urlsafe(32)
    opened = sqlite(f"""
        INSERT INTO sessions (id, user_id, provider, expires_at)
        SELECT '{session}', id, 'local', strftime('%Y-%m-%dT%H:%M:%fZ', 'now', '+10 minutes')
          FROM users WHERE is_active ORDER BY id LIMIT 1;
        SELECT changes();""")
    if opened != "1":
        die("Dockhand has no active account to open a session for")
    try:
        yield session
    finally:
        if request(session, "POST", "/auth/logout")[0] != 200:
            log_warn("could not close this run's session in Dockhand; it ends within ten minutes")


# --- Settings that hold a secret ---


def fingerprint(secret: str, row: dict) -> str:
    """Dockhand masks a saved secret, so it is compared through a hash of it and of the
    row's date, which an edit in Dockhand's own pages moves."""
    return hashlib.sha256(f"{secret}\n{row['updatedAt']}".encode()).hexdigest()


def holds(row: dict, wanted: dict) -> bool:
    return all(row.get(field) == value for field, value in wanted.items())


def in_place(row: dict | None, wanted: dict, secret: str, records: str) -> bool:
    return bool(row) and holds(row, wanted) and fingerprint(secret, row) in records


def save(session: str, collection: str, row: dict | None, wanted: dict, secret: dict) -> dict:
    if row:
        saved = api(session, "PUT", f"{collection}/{row['id']}", wanted | secret)
    else:
        saved = api(session, "POST", collection, wanted | secret)
    if not holds(saved, wanted):
        die(f"Dockhand did not keep what {collection} was sent")
    return saved


def write_record(record: str, secret: str, row: dict) -> None:
    if docker("exec", "-i", CONTAINER, "tee", record, input=fingerprint(secret, row)).returncode != 0:
        die(f"cannot write {record} in {CONTAINER}")


# --- What each start checks ---


def require_sign_in() -> None:
    """Before anything that can fail: until then, whoever reaches Dockhand controls the
    host. It takes an account to turn on, though nobody signs in with its password."""
    if api("", "GET", "/auth/session")["authEnabled"]:
        return
    name = required("ADMIN_USER")
    if name not in (user["username"] for user in api("", "GET", "/users")):
        account = {"username": name, "displayName": name, "email": get_env_value("EMAIL") or None}
        api("", "POST", "/users", account | {"password": required("PASSWORD")})
        log(f"Created Dockhand's local administrator, {name}")
    api("", "PUT", "/auth/settings", {"authEnabled": True})
    log("Closed Dockhand to whoever is not signed in")


def ensure_oidc_provider(session: str, secret: str, records: str) -> None:
    host = get_env_value("HOST_NAME") or "pi.lan"
    wanted = {
        "name": "Authelia",
        "enabled": True,
        "issuerUrl": f"https://auth.{host}",
        "clientId": "dockhand",
        "redirectUri": f"https://dockhand.{host}/api/auth/oidc/callback",
        "scopes": "openid profile email groups",
        "usernameClaim": "preferred_username",
        "emailClaim": "email",
        "displayNameClaim": "name",
        "adminClaim": "groups",
        "adminValue": pilib.ADMIN_GROUP,
    }
    providers = api(session, "GET", "/auth/oidc")
    provider = next((row for row in providers if row["clientId"] == "dockhand" or row["name"] == "Authelia"), None)
    if in_place(provider, wanted, secret, records):
        log_debug("Dockhand's OIDC provider is already in place")
        return
    saved = save(session, "/auth/oidc", provider, wanted, {"clientSecret": secret})
    if sqlite(f"SELECT client_secret LIKE 'enc:%' FROM oidc_config WHERE id = {int(saved['id'])};") != "1":
        die("Dockhand stored its OIDC client secret unencrypted")
    write_record(OIDC_RECORD, secret, saved)
    log("Updated Dockhand's OIDC provider")


def ensure_oidc_only(session: str) -> None:
    page = api("", "GET", "/auth/providers")
    if page.get("defaultProvider") != "oidc":
        api(session, "PUT", "/auth/settings", {"defaultProvider": "oidc"})
        log("Made Authelia Dockhand's default sign-in")
    offered = {provider["type"] for provider in page["providers"]}
    if "oidc" not in offered or "local" in offered:
        die(f"Dockhand's sign-in page offers {', '.join(sorted(offered)) or 'nothing'}, not Authelia alone")


def ensure_ntfy_channel(session: str, environments: list[dict], records: str) -> None:
    password, topic = (
        pilib.read_env_value_from_file(NTFY_ENV_FILE, key) or die(f"{key} not found in {NTFY_ENV_FILE}")
        for key in ("NTFY_DOCKHAND_PASSWORD", "NTFY_DOCKHAND_TOPIC")
    )
    url = f"ntfy://dockhand:{password}@ntfy/{topic}"
    channel = next((row for row in api(session, "GET", "/notifications") if row["name"] == CHANNEL["name"]), None)
    if in_place(channel, CHANNEL, url, records):
        log_debug("Dockhand's ntfy channel is already in place")
    else:
        channel = save(session, "/notifications", channel, CHANNEL, {"config": {"urls": [url]}})
        write_record(NTFY_RECORD, url, channel)
        log("Updated Dockhand's ntfy channel")

    wanted = {"notificationId": channel["id"], "enabled": True, "eventTypes": EVENTS}
    for environment in environments:
        path = f"/environments/{environment['id']}/notifications"
        bound = next((row for row in api(session, "GET", path) if row["notificationId"] == channel["id"]), None)
        if bound and holds(bound, wanted):
            continue
        if bound:
            api(session, "PUT", f"{path}/{channel['id']}", wanted)
        else:
            api(session, "POST", path, wanted)
        log(f"Bound Dockhand's environment {environment['name']} to its ntfy channel")


def ensure_time_zone(session: str, environments: list[dict]) -> None:
    zone = get_env_value("TIMEZONE") or "Europe/Paris"
    # Debian's name for it, which Dockhand refuses.
    zone = "UTC" if zone == "Etc/UTC" else zone
    if api(session, "GET", "/settings/general")["defaultTimezone"] != zone:
        api(session, "POST", "/settings/general", {"defaultTimezone": zone})
        log(f"Set Dockhand's time zone to {zone}")
    refused = []
    for environment in environments:
        if environment["timezone"] == zone:
            continue
        status, answer = request(session, "POST", f"/environments/{environment['id']}/timezone", {"timezone": zone})
        if status != 200:
            refused.append(f"{environment['name']} (HTTP {status})")
        # It stores some zones under a former name (Asia/Kolkata as Asia/Calcutta), so
        # those are sent again on every start.
        elif json.loads(answer)["timezone"] != environment["timezone"]:
            log(f"Set the time zone of Dockhand's environment {environment['name']} to {zone}")
    if refused:
        die(
            f"Dockhand did not take the time zone {zone} for {', '.join(refused)}: "
            "TIMEZONE may be a former name (US/Eastern is now America/New_York)"
        )


def configure() -> None:
    require_sign_in()
    try:
        secret = pilib.get_oidc_secret("dockhand")
    except LookupError as error:
        die(str(error))
    records = docker("exec", CONTAINER, "cat", OIDC_RECORD, NTFY_RECORD).stdout
    with signed_in() as session:
        ensure_oidc_provider(session, secret, records)
        ensure_oidc_only(session)
        environments = api(session, "GET", "/environments")
        ensure_ntfy_channel(session, environments, records)
        # Last: Dockhand may refuse a TIMEZONE that the rest of the stack takes.
        ensure_time_zone(session, environments)


# --- rotate-password.sh ---


def rotate_password() -> None:
    """Without the old password: an account that missed a rotation gets the new one too."""
    name, password = required("ADMIN_USER"), required("PASSWORD")
    with signed_in() as session:
        # isSso is Dockhand's word for an account that has no password.
        local = {user["username"]: user["id"] for user in api(session, "GET", "/users") if not user["isSso"]}
        others = ", ".join(sorted(set(local) - {name}))
        if name in local:
            api(session, "PUT", f"/users/{local[name]}", {"password": password})
            print(name)
            if others:
                log_warn(f"these accounts of Dockhand keep their password: {others}")
        elif others:
            die(f"no account of Dockhand named {name} has a password, but these do: {others}")


def main() -> int:
    if sys.argv[1:] not in ([], ["rotate-password"]):
        die(f"usage: {sys.argv[0]} [rotate-password]")
    if not wait_for_health(CONTAINER):
        return 1
    if sys.argv[1:]:
        rotate_password()
    else:
        configure()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
