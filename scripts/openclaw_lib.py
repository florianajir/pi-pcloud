"""What the scripts working for the family assistant (OpenClaw) share: its files,
its accounts, and the Matrix calls made as it.

Apart from pilib.py, so that `make update` recreates OpenClaw alone when it
changes. That is enough: whatever imports it, Immich's, Paperless's and maigret's
scripts included, runs on the host, afresh at every start or timer.
"""

import json
import os
import re
from pathlib import Path
from urllib.parse import quote

from pilib import (
    LLDAP_ADMIN,
    PROJECT_DIR,
    CurlError,
    bearer_api,
    die,
    docker,
    docker_curl_json,
    docker_inspect,
    log,
    log_warn,
    read_env_value_from_file,
    read_json,
    resolve_data_location_path,
)

# --- Matrix ---

# Tuwunel's client-server API, as DOCKER_CURL_NETWORK reaches it.
TUWUNEL = "http://tuwunel:8008"


def matrix_api(token: str, method: str, path: str, body=None) -> tuple[int, dict]:
    """One client-server call, as bearer_api answers it."""
    return bearer_api(TUWUNEL, token, method, path, body)


def matrix_login(user_id: str, password: str, device_name: str) -> str:
    """An access token for the account, or "" when the login is refused."""
    body = {
        "type": "m.login.password",
        "identifier": {"type": "m.id.user", "user": user_id},
        "password": password,
        "initial_device_display_name": device_name,
    }
    try:
        login = docker_curl_json(
            "-H", "Content-Type: application/json", f"{TUWUNEL}/_matrix/client/v3/login", body=json.dumps(body)
        )
    except CurlError as exc:
        log_warn(f"{user_id} could not sign in to Matrix: {exc}")
        return ""
    return login.get("access_token", "")


def matrix_logout(token: str) -> None:
    """Every login creates a device; leave none behind."""
    if matrix_api(token, "POST", "/_matrix/client/v3/logout", {})[0] != 200:
        log_warn("could not log a Matrix session out; a stale device is left on the account")


def matrix_account_exists(user_id: str) -> bool:
    """A Matrix account is created at its owner's first SSO sign-in, so an
    LLDAP account may have none yet - and an invite to it would fail."""
    try:
        docker_curl_json(f"{TUWUNEL}/_matrix/client/v3/profile/{quote(user_id, safe='')}")
    except CurlError:
        return False
    return True


# --- The family assistant (OpenClaw) ---

# The OpenClaw image's `node` user: the gateway reads the per-person secrets
# minted for it as this uid.
OPENCLAW_UID = 1000
# Where the gateway's state volume is mounted in its image.
OPENCLAW_STATE_DIR = "/home/node/.openclaw"


def gateway_image_and_volume(container: str) -> tuple[str, str]:
    """The gateway's image and state volume, for a throwaway container of the
    one on the other."""
    fields = docker_inspect(
        container,
        '{{.Config.Image}} {{range .Mounts}}{{if eq .Destination "' + OPENCLAW_STATE_DIR + '"}}{{.Name}}{{end}}{{end}}',
    ).split()
    if len(fields) != 2:
        die(f"cannot read the image or the state volume of {container}")
    return fields[0], fields[1]


def hand_to_gateway(path, what: str) -> bool:
    """Give the gateway's uid a file or directory it reads. Only a warning when
    that fails: the gateway cannot read that one, and the run goes on."""
    try:
        os.chown(path, OPENCLAW_UID, OPENCLAW_UID)
    except OSError:
        log_warn(f"could not hand {what} to the gateway's uid ({OPENCLAW_UID}); it cannot read it")
        return False
    return True


# What openclaw-bootstrap.py caches from LLDAP in assistant_data_dir(): the people
# the assistant answers, and the accounts its Control UI admits.
PEOPLE_FILE = "people.json"
ADMINS_FILE = "admins.json"
# There too: the family room openclaw-bootstrap.py created, and the config
# openclaw-pre-start.py renders.
FAMILY_ROOM_FILE = "family-room.json"
CONFIG_FILE = "openclaw.json"


def assistant_data_dir() -> Path:
    return resolve_data_location_path() / "openclaw"


# The plugins that act with a key, each with a directory of one per agent: a
# person's, or the family room's for what the household shares, the only one
# Yuvomi's holds.
PER_PERSON_DIRS = ("nextcloud", "immich", "paperless", "yuvomi")


def assistant_secret_dir(plugin: str):
    """Where openclaw-pre-start.py keeps the per-person secrets one of the
    assistant's plugins reads, or None when this run cannot look inside: the
    directory belongs to the gateway's uid, mode 0700, so a non-root run sees
    no file - and must not take that for "nobody has one"."""
    path = assistant_data_dir() / "secrets" / plugin
    return path if os.access(path, os.R_OK | os.X_OK) else None


def assistant_people() -> list:
    """The people the assistant answers, as openclaw-bootstrap.py caches them
    from LLDAP: none before its first run."""
    people = read_json(assistant_data_dir() / PEOPLE_FILE, [])
    return sorted(people, key=lambda person: person["id"])


def is_lost_list(people: list) -> bool:
    """Whether the list is what a household nobody filled gives: no one, or
    LLDAP's own administrator, whom lldap-bootstrap.py adds to an empty one.
    Nobody is taken to have left on the strength of such a list."""
    return all(person["id"] == LLDAP_ADMIN for person in people)


# The assistant's own Matrix account, which openclaw-bootstrap.py creates.
ASSISTANT_BOT_LOCALPART = "assistant"
# The family room's agent; openclaw-bootstrap.py keeps people off this id.
FAMILY_AGENT = "family"
# The Nextcloud account of the family room's agent, which openclaw-bootstrap.py
# creates. A person's account id is their email, so no person can hold it.
FAMILY_NEXTCLOUD_ACCOUNT = "family-assistant"
FAMILY_CALENDAR_URI = "family"
FAMILY_TASKS_URI = "family-tasks"

NEXTCLOUD = "pi-nextcloud"
APP_PASSWORD = re.compile(r"^[A-Za-z0-9-]{20,}$")


def occ(*args):
    return docker("exec", NEXTCLOUD, "php", "occ", *args)


def mint_app_password(account, name):
    """An app password of the account's, or "". <name> is what the person sees in
    Nextcloud's security settings, where they can revoke it."""
    proc = occ("user:auth-tokens:add", "--name", name, account)
    lines = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
    if proc.returncode != 0 or not lines or not APP_PASSWORD.match(lines[-1]):
        return ""
    return lines[-1]


# An env_file, read by the Docker daemon, rather than a mounted secrets file:
# OpenClaw's file provider refuses a file another uid owns, and a hook run by
# anyone but root - CI's runner, a non-root `make update` - cannot chown one to
# the container's uid. Same shape and same trade as agentgateway.env.
OPENCLAW_ENV_FILE = PROJECT_DIR / "config" / "openclaw" / "openclaw.env"
MATRIX_PASSWORD = "OPENCLAW_MATRIX_PASSWORD"


def assistant_matrix_password() -> str:
    value = read_env_value_from_file(OPENCLAW_ENV_FILE, MATRIX_PASSWORD)
    if not value:
        die(f"no OPENCLAW_MATRIX_PASSWORD in {OPENCLAW_ENV_FILE}; openclaw-pre-start.py has not run")
    return value


def assistant_rooms(token: str, bot_id: str, people: list, server_name: str, mapped: dict) -> dict:
    """{Matrix ID: room ID} of each person's conversation with the assistant:
    the encrypted room only they and the bot have joined. The weekly check's
    room never qualifies, being unencrypted (a script cannot write into an
    encrypted one). Of several, the one m.direct already lists first."""
    wanted = {f"@{person['id']}:{server_name}" for person in people}
    found = {}
    status, joined = matrix_api(token, "GET", "/_matrix/client/v3/joined_rooms")
    for room_id in joined.get("joined_rooms", []) if status == 200 else []:
        room = f"/_matrix/client/v3/rooms/{quote(room_id, safe='')}"
        status, members = matrix_api(token, "GET", f"{room}/joined_members")
        others = set((members or {}).get("joined", {})) - {bot_id}
        if status != 200 or len(others) != 1 or not others <= wanted:
            continue
        if matrix_api(token, "GET", f"{room}/state/m.room.encryption")[0] != 200:
            continue
        found.setdefault(others.pop(), []).append(room_id)
    return {
        user: next((room for room in mapped.get(user, []) if room in rooms), rooms[0]) for user, rooms in found.items()
    }


def ensure_assistant_rooms(server_name: str, people: list) -> tuple[dict, bool]:
    """Puts each person's conversation with the assistant first in the bot's
    m.direct, and returns them as assistant_rooms does, with whether Matrix
    accepted all of it. OpenClaw sends anything addressed to a person - a
    reminder from someone else - to the first room listed there, and the weekly
    check's room, also a direct room with the bot, could be that one."""
    bot_id = f"@{ASSISTANT_BOT_LOCALPART}:{server_name}"
    token = matrix_login(bot_id, assistant_matrix_password(), "pi-pcloud-rooms")
    if not token:
        return {}, False
    try:
        direct_path = f"/_matrix/client/v3/user/{quote(bot_id, safe='')}/account_data/m.direct"
        status, direct = matrix_api(token, "GET", direct_path)
        direct = direct if status == 200 and isinstance(direct, dict) else {}
        rooms = assistant_rooms(token, bot_id, people, server_name, direct)
        wanted = {**direct}
        for user, room_id in rooms.items():
            wanted[user] = [room_id, *(room for room in direct.get(user, []) if room != room_id)]
        if wanted != direct:
            status, _ = matrix_api(token, "PUT", direct_path, wanted)
            if status != 200:
                log_warn(f"updating the bot's m.direct answered {status}")
                return rooms, False
            log(f"Listed {len(rooms)} people's conversation with the assistant first in the bot's m.direct")
        return rooms, True
    finally:
        matrix_logout(token)
