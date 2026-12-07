#!/usr/bin/env python3
"""Post-start for OpenClaw: everything that needs the stack answering.

1. The Matrix and SearXNG plugins, at exactly the image's version. Neither is
   in the image, and the image's own entrypoint would fetch and refresh them
   from npm on every start (compose/compose-ai.yaml explains why that
   entrypoint is bypassed). Installed here instead, into the state volume, by a
   throwaway container of the same image - the only moment anything of this
   service reaches the internet. The native crypto binding the Matrix plugin
   uses for encrypted attachments is fetched in the same pass, since the
   gateway has no egress to fetch it at runtime.
2. The bot's Matrix account, @assistant, created through Tuwunel's
   shared-secret endpoint (scripts/tuwunel-pre-start.sh) - registration stays
   off for everyone else - and a server-side backup of its room keys.
3. The people it answers: every LLDAP account but the service accounts,
   cached for openclaw-pre-start.py, which renders one agent per person.
4. The family room: one encrypted room, created by the bot, where a shared
   family agent answers whoever mentions it; every person is invited once
   their Matrix account exists.
5. The household rules (config/openclaw/household/AGENTS.md): a read-only copy
   in every workspace, which the gateway injects into each agent's prompt; and
   every agent's memory index, rebuilt with the gateway stopped when its
   scope changed.
6. Its Nextcloud side, when Nextcloud runs: an app password per person, which
   the nextcloud plugin (config/openclaw/plugins/nextcloud) acts with.
7. Its Immich side, when Immich runs: an API key per person, which the immich
   plugin (config/openclaw/plugins/immich) reads their photos with, and once
   per person who talks to the assistant, a morning job sending them their
   photos of that day in an earlier year.
8. Each person's conversation with the assistant, first in the bot's
   m.direct, which is where OpenClaw sends anything addressed to them.

Its Forgejo side is scripts/openclaw-sync.py's, which runs whenever Forgejo
starts or stops rather than when this does.

Restarts the gateway once if the account, the people, the family room or the
memory indexes' scope changed, or if the config it runs is not the one last
rendered. Idempotent: the next start redoes nothing that is already in place.

`--immich` runs steps 8 and 7 alone, for openclaw-immich.timer every morning:
an Immich account or a conversation with the assistant appears when its owner
signs in or writes, not at a start.
"""

import hashlib
import hmac
import json
import os
import re
import secrets
import subprocess
import sys
import time
from urllib.parse import quote

import pilib
from pilib import (
    TUWUNEL,
    CurlError,
    die,
    fix_ownership,
    get_env_value,
    log,
    log_debug,
    log_warn,
    matrix_account_exists,
    matrix_api,
    matrix_login,
    matrix_logout,
    resolve_data_location_path,
    safe_chmod,
)

CONTAINER = "pi-openclaw"
STATE_DIR = "/home/node/.openclaw"
MATRIX_PLUGIN = "@openclaw/matrix"
SEARXNG_PLUGIN = "@openclaw/searxng-plugin"
BOT_LOCALPART = "assistant"
LLDAP = "http://lldap:17170"
# LLDAP's own groups for bind and password-manager accounts: a service, not a
# person, and nobody the assistant should answer.
SERVICE_GROUPS = {"lldap_strict_readonly", "lldap_password_manager"}
# The stack's administrators, as Authelia and the OIDC clients read them.
ADMIN_GROUP = "admin"
# The shared-secret registration MAC covers the account's admin flag, spelled
# as one of two fixed words (Synapse's protocol, which Tuwunel implements).
REGISTER_AS_USER = b"notadmin"
# The image's `node` user, which the state volume's files belong to.
CONTAINER_UID = 1000

# Every generation of a plugin's install: a reinstall writes a sibling
# `openclaw-matrix-<hash>__openclaw-generation__<id>` before retiring the old
# one, so a glob can match two directories at once.
MATRIX_GLOB = f"{STATE_DIR}/npm/projects/openclaw-matrix-*/node_modules/{MATRIX_PLUGIN}"
SEARXNG_GLOB = f"{STATE_DIR}/npm/projects/openclaw-searxng-plugin-*/node_modules/{SEARXNG_PLUGIN}"

# Prints "<package> <version>" for each complete generation; a Matrix one is
# complete only with its native crypto binding.
COMPLETE_GENERATIONS = f"""
    for dir in {MATRIX_GLOB}; do
        [ -f "$dir/package.json" ] || continue
        ls "$dir"/node_modules/@matrix-org/matrix-sdk-crypto-nodejs/*.node >/dev/null 2>&1 || continue
        echo "{MATRIX_PLUGIN} $(node -p "require(process.argv[1]).version" "$dir/package.json")"
    done
    for dir in {SEARXNG_GLOB}; do
        [ -f "$dir/package.json" ] || continue
        echo "{SEARXNG_PLUGIN} $(node -p "require(process.argv[1]).version" "$dir/package.json")"
    done
"""
# $1 is the version, the rest the packages to install at it. `npm:` spelled
# out: a bare package name, @openclaw/* included, resolves on ClawHub, which
# refuses --pin, and the globs above read npm's install layout.
INSTALL = f"""
    set -e
    mkdir -p /tmp/install
    version="$1"
    shift
    for package in "$@"; do
        node openclaw.mjs plugins install "npm:$package@$version" --pin --force
    done
    case " $* " in
        *" {MATRIX_PLUGIN} "*)
            for dir in {MATRIX_GLOB}; do
                [ "$(node -p "require(process.argv[1]).version" "$dir/package.json")" = "$version" ] || continue
                (cd "$dir/node_modules/@matrix-org/matrix-sdk-crypto-nodejs" && node download-lib.js)
            done
            ;;
    esac
"""


def docker(*args, input_text=None, env=None, timeout=600):
    return subprocess.run(
        ["docker", *args],
        input=input_text,
        capture_output=True,
        text=True,
        timeout=timeout,
        env=env,
        check=False,
    )


def inspect(container, fmt):
    return docker("inspect", "--format", fmt, container).stdout.strip()


# A gateway stopped mid-way through an upgrade's state migration finishes it
# before it exits, which compose's 2 min stop_grace_period can cut short with a
# SIGKILL; OpenClaw's own stop policy allows 330 s.
GATEWAY_STOP_TIMEOUT = 330

# That migration's last step holds the state's offline-maintenance lock until
# the exit. From another container OpenClaw cannot tell whether the holder still
# lives, so it refuses the state until the lock's heartbeat is 90 s old. A
# gateway stopped while still starting can leave its state file lock behind,
# and the next command times out on it (measured on the 2026.12.3 upgrade).
STATE_LOCKED = ("undergoing offline maintenance", "file_lock_timeout")
STATE_LOCK_WAIT = 120
STATE_LOCK_RETRY_INTERVAL = 15


def stop_gateway():
    proc = docker("stop", "-t", str(GATEWAY_STOP_TIMEOUT), CONTAINER, timeout=GATEWAY_STOP_TIMEOUT + 60)
    return proc.returncode == 0


def retry_while_state_locked(run):
    deadline = time.monotonic() + STATE_LOCK_WAIT
    while True:
        proc = run()
        output = proc.stdout + proc.stderr
        if proc.returncode == 0 or not any(lock in output for lock in STATE_LOCKED) or time.monotonic() >= deadline:
            return proc
        log(f"The state is still locked by the stopped gateway; retrying in {STATE_LOCK_RETRY_INTERVAL} s")
        time.sleep(STATE_LOCK_RETRY_INTERVAL)


def data_dir():
    return resolve_data_location_path() / "openclaw"


def matrix_password():
    path = pilib.PROJECT_DIR / "config" / "openclaw" / "openclaw.env"
    value = pilib.read_env_value_from_file(path, "OPENCLAW_MATRIX_PASSWORD")
    if not value:
        die(f"no OPENCLAW_MATRIX_PASSWORD in {path}; openclaw-pre-start.py has not run")
    return value


# --- 1. The plugins ---


def one_shot(image, volume, script, args, network=()):
    """A throwaway container of the gateway's own image on its state volume,
    so it works whether the gateway is running or stopped."""
    return docker(
        "run", "--rm", *network, "--user", f"{CONTAINER_UID}:{CONTAINER_UID}",
        "-v", f"{volume}:{STATE_DIR}",
        "--tmpfs", f"/home/node/.cache:uid={CONTAINER_UID},gid={CONTAINER_UID}",
        "-e", f"OPENCLAW_STATE_DIR={STATE_DIR}", "-e", "OPENCLAW_CONFIG_PATH=/tmp/install/openclaw.json",
        "--entrypoint", "sh", image, "-c", script, "sh", *args,
    )  # fmt: skip


def missing_plugins(image, volume, version):
    proc = one_shot(image, volume, COMPLETE_GENERATIONS, [], ("--network", "none"))
    complete = set(proc.stdout.splitlines())
    return [plugin for plugin in (MATRIX_PLUGIN, SEARXNG_PLUGIN) if f"{plugin} {version}" not in complete]


def gateway_image_and_volume():
    image = inspect(CONTAINER, "{{.Config.Image}}")
    volume = inspect(CONTAINER, '{{range .Mounts}}{{if eq .Destination "' + STATE_DIR + '"}}{{.Name}}{{end}}{{end}}')
    if not image or not volume:
        die(f"cannot read the image or the state volume of {CONTAINER}")
    return image, volume


def ensure_plugins():
    image, volume = gateway_image_and_volume()
    version_label = '{{index .Config.Labels "org.opencontainers.image.version"}}'
    version = docker("image", "inspect", "--format", version_label, image).stdout.strip()
    if not version:
        die(f"cannot read the version of {image}")

    missing = missing_plugins(image, volume, version)
    if not missing:
        return False

    wanted = ", ".join(f"{plugin}@{version}" for plugin in missing)
    log(f"Installing {wanted} into {volume}")
    # Stopped first: two OpenClaw processes on one state database contend for
    # its leases, and the running gateway logged ownership failures until it
    # was restarted (measured). main() starts it again.
    if not stop_gateway():
        die(f"could not stop {CONTAINER} for the plugin install")
    # The default bridge, for npm and GitHub: this container is the one that
    # may reach out, and it lives for this install only. A throwaway config
    # path, because the volume's openclaw.json is the root-owned mountpoint the
    # gateway's read-only bind leaves there - and the state dir spelled out,
    # because OpenClaw otherwise derives it from the config path and installs
    # into /tmp (measured).
    proc = retry_while_state_locked(lambda: one_shot(image, volume, INSTALL, [version, *missing]))
    if proc.returncode != 0:
        docker("start", CONTAINER)
        die(f"plugin install failed: {proc.stderr.strip()[-400:]}")
    still_missing = missing_plugins(image, volume, version)
    if still_missing:
        docker("start", CONTAINER)
        die(f"{', '.join(still_missing)} still not in place at {version} after the install")
    log(f"Installed {wanted}")
    return True


# --- 2. The bot's Matrix account ---


def matrix_login_works(user_id, password):
    token = matrix_login(user_id, password, "openclaw-bootstrap check")
    if not token:
        return False
    matrix_logout(token)
    return True


def ensure_bot_account(server_name, password):
    marker = data_dir() / "matrix-account"
    user_id = f"@{BOT_LOCALPART}:{server_name}"
    if marker.is_file() and marker.read_text(encoding="utf-8").strip() == user_id:
        return False

    secret_file = resolve_data_location_path() / "tuwunel-secrets" / "registration_shared_secret"
    try:
        shared_secret = secret_file.read_text(encoding="utf-8").strip()
    except OSError:
        die(f"{secret_file} is missing: tuwunel-pre-start.sh has not run")

    created = False
    try:
        nonce = pilib.docker_curl_json(f"{TUWUNEL}/_synapse/admin/v1/register")["nonce"]
        mac = hmac.new(
            shared_secret.encode(),
            b"\x00".join([nonce.encode(), BOT_LOCALPART.encode(), password.encode(), REGISTER_AS_USER]),
            hashlib.sha1,
        ).hexdigest()
        body = {
            "nonce": nonce,
            "username": BOT_LOCALPART,
            "displayname": "Assistant",
            "password": password,
            "admin": False,
            "mac": mac,
        }
        pilib.docker_curl_json(
            "-H", "Content-Type: application/json", f"{TUWUNEL}/_synapse/admin/v1/register", body=json.dumps(body)
        )
        created = True
    except CurlError:
        # A 400 M_USER_IN_USE on any run after the first. Only a login tells
        # whether that existing account is ours.
        if not matrix_login_works(user_id, password):
            die(
                f"{user_id} exists but does not accept OPENCLAW_MATRIX_PASSWORD from "
                "config/openclaw/openclaw.env; see docs/AI.md (Operating it)"
            )

    pilib.write_file_atomic(marker, user_id + "\n")
    fix_ownership(marker)
    (log if created else log_debug)(f"{'Created' if created else 'Found'} the Matrix account {user_id}")
    return created


# The gateway start for which the room-key backup was last found on the server.
ROOM_KEY_BACKUP_FILE = "room-key-backup-checked"


def ensure_room_key_backup():
    """Server-side room-key backup for the bot's device: what lets a crypto
    store lost to an unclean shutdown (upstream issue #158784) be restored
    rather than leave every encrypted DM unreadable. Output discarded: the
    bootstrap can print the recovery key, which then only lives in the state
    volume - and in Backrest's snapshots of it.

    Checked once per gateway start: the CLI takes over 30 s to start on a Pi,
    and only this step creates the backup, which lives on the homeserver."""
    started = inspect(CONTAINER, "{{.State.StartedAt}}")
    marker = data_dir() / ROOM_KEY_BACKUP_FILE
    if started and marker.is_file() and marker.read_text(encoding="utf-8").strip() == started:
        log_debug("The room-key backup was already confirmed for this gateway start")
        return
    openclaw = ["exec", CONTAINER, "node", "openclaw.mjs", "matrix", "verify"]
    status = docker(*openclaw, "status", timeout=180)
    if "Backup: missing" in status.stdout:
        if docker(*openclaw, "bootstrap", timeout=300).returncode != 0:
            log_warn("could not create the bot's room-key backup; run `openclaw matrix verify bootstrap` by hand")
            return
        log("Created the bot's server-side room-key backup")
    elif status.returncode != 0 or "Backup:" not in status.stdout:
        return
    if started:
        pilib.write_file_atomic(marker, started + "\n")
        fix_ownership(marker)


# --- 3. The people it answers ---


def agent_id(uid):
    """An OpenClaw agent id: ^[a-z0-9_][a-z0-9_-]{0,63}$."""
    return re.sub(r"[^a-z0-9_-]", "_", uid.lower())[:64]


def lldap_people():
    admin = get_env_value("ADMIN_USER")
    password = get_env_value("PASSWORD")
    if not admin or not password:
        die("ADMIN_USER and PASSWORD must be set to read the people list from LLDAP")
    token = pilib.docker_curl_json(
        "-H", "Content-Type: application/json", f"{LLDAP}/auth/simple/login",
        body=json.dumps({"username": admin, "password": password}),
    )["token"]  # fmt: skip
    query = {"query": "{ users { id email displayName groups { displayName } } }"}
    users = pilib.docker_curl_json(
        "-H", "Content-Type: application/json", "-H", f"Authorization: Bearer {token}",
        f"{LLDAP}/api/graphql", body=json.dumps(query),
    )["data"]["users"]  # fmt: skip

    people = []
    agents = {FAMILY_AGENT}
    for user in sorted(users, key=lambda user: user["id"].lower()):
        groups = {group["displayName"] for group in user["groups"]}
        if groups & SERVICE_GROUPS:
            continue
        uid = user["id"].lower()
        agent = agent_id(uid)
        # Two uids reduced to one agent id (jean.dupont, jean_dupont) would
        # share a workspace and its MEMORY.md: the leak per-person agents close.
        # The family room's agent holds one id of its own.
        if agent in agents:
            log_warn(f"{uid} reduces to the agent id {agent}, already taken; the assistant will not answer it")
            continue
        agents.add(agent)
        # The email is the Nextcloud account id: user_oidc maps uid to email.
        people.append(
            {
                "id": uid,
                "agent": agent,
                "name": user["displayName"] or uid,
                "email": user.get("email") or "",
                "admin": ADMIN_GROUP in groups,
            }
        )
    return people


def sync_people():
    people_file = data_dir() / "people.json"
    try:
        people = lldap_people()
    except CurlError as exc:
        log_warn(f"LLDAP did not answer ({exc}); keeping the cached people list")
        return False
    try:
        cached = json.loads(people_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        cached = None
    if cached == people:
        return False

    pilib.write_file_atomic(people_file, json.dumps(people, indent=2) + "\n")
    fix_ownership(people_file)
    render_config()
    log(f"The assistant now answers {len(people)} people")
    return True


def read_people():
    try:
        return json.loads((data_dir() / "people.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []


def runs_stale_config():
    """Whether the gateway runs an older openclaw.json than the one rendered.
    compose mounts that file on its own, and write_file_atomic replaces it with
    a new inode, which a single-file bind mount never follows: the gateway keeps
    reading what it started with, and its config hot reload never sees the new
    render. Enabling or disabling maigret re-renders it without any restart."""
    proc = docker("exec", CONTAINER, "sha256sum", f"{STATE_DIR}/openclaw.json")
    running = proc.stdout.split()[0] if proc.returncode == 0 and proc.stdout else ""
    rendered = hashlib.sha256((data_dir() / "openclaw.json").read_bytes()).hexdigest()
    return running != rendered


def render_config():
    proc = subprocess.run(
        [sys.executable, str(pilib.SCRIPT_DIR / "openclaw-pre-start.py")], capture_output=True, text=True, check=False
    )
    if proc.returncode != 0:
        die(f"openclaw-pre-start.py failed re-rendering the config: {proc.stderr.strip()[-400:]}")


# --- 4. The family room ---

# The one room the assistant answers in, as an agent of its own whose workspace
# is the family's shared memory; openclaw-pre-start.py binds it to the room ID
# recorded here, and openclaw-sync.py pushes it like a person's.
FAMILY_AGENT = "family"
FAMILY_ROOM_FILE = "family-room.json"
FAMILY_ROOM_NAME = "Family"
FAMILY_ROOM_TOPIC = (
    "The family's room. Mention @Assistant to ask it something; what it learns here, it remembers for everyone."
)


def family_room_state():
    try:
        return json.loads((data_dir() / FAMILY_ROOM_FILE).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def save_family_room_state(state):
    path = data_dir() / FAMILY_ROOM_FILE
    pilib.write_file_atomic(path, json.dumps(state, indent=2) + "\n")
    fix_ownership(path)


def create_family_room(token, invitees):
    """Room version 11, not Tuwunel's default 12: from 12 on, the creator - the
    bot - holds unlimited power that nobody can take back. Everyone who joins
    is an administrator (users_default), and inviting takes no rank."""
    status, created = matrix_api(token, "POST", "/_matrix/client/v3/createRoom", {
        "room_version": "11",
        "preset": "private_chat",
        "name": FAMILY_ROOM_NAME,
        "topic": FAMILY_ROOM_TOPIC,
        "initial_state": [
            {"type": "m.room.encryption", "state_key": "", "content": {"algorithm": "m.megolm.v1.aes-sha2"}}
        ],
        "power_level_content_override": {"users_default": 100, "invite": 0},
        "invite": invitees,
    })  # fmt: skip
    if status != 200 or not created.get("room_id"):
        log_warn(f"creating the family room answered {status} {created.get('errcode', '')}")
        return ""
    return created["room_id"]


def demote_bot(token, room_id, bot_id):
    """The bot down to an ordinary member who may still pin. The plugin hands
    the agent a delete action, which at 100 would redact anyone's message; a
    room's creator can lower its own rank, and nobody else can lower it."""
    path = f"/_matrix/client/v3/rooms/{quote(room_id, safe='')}/state/m.room.power_levels"
    status, levels = matrix_api(token, "GET", path)
    if status != 200:
        return False
    levels.setdefault("users", {})[bot_id] = 0
    levels.setdefault("events", {})["m.room.pinned_events"] = 0
    return matrix_api(token, "PUT", path, levels)[0] == 200


def invite(token, room_id, user_id):
    """Invites anyone who never had a membership in the room: someone who left
    stays out until a member invites them back."""
    room = f"/_matrix/client/v3/rooms/{quote(room_id, safe='')}"
    if matrix_api(token, "GET", f"{room}/state/m.room.member/{quote(user_id, safe='')}")[0] == 200:
        return True
    return matrix_api(token, "POST", f"{room}/invite", {"user_id": user_id})[0] == 200


def ensure_family_room(server_name, password, people):
    """Creates the room once and invites each person whose Matrix account
    exists. Signs in only when there is something to do. Returns whether the
    room was just created, which the gateway needs a restart to bind."""
    if not people:
        return False
    state = family_room_state()
    invited = set(state.get("invited", []))
    pending = [
        user_id
        for user_id in (f"@{person['id']}:{server_name}" for person in people)
        if user_id not in invited and matrix_account_exists(user_id)
    ]
    if state.get("room_id") and state.get("bot_demoted") and not pending:
        return False

    bot_id = f"@{BOT_LOCALPART}:{server_name}"
    token = matrix_login(bot_id, password, "openclaw-bootstrap")
    if not token:
        log_warn("the bot could not sign in to set up the family room; the next start retries")
        return False
    created = False
    try:
        if not state.get("room_id"):
            room_id = create_family_room(token, pending)
            if not room_id:
                return False
            # Saved before anything else can fail: one room, ever.
            state = {"room_id": room_id, "invited": sorted(pending), "bot_demoted": False}
            save_family_room_state(state)
            created = True
            log(f"Created the family room {room_id}, inviting {len(pending)} people")
            pending = []
        if not state.get("bot_demoted"):
            state["bot_demoted"] = demote_bot(token, state["room_id"], bot_id)
            if not state["bot_demoted"]:
                log_warn("could not lower the bot's rank in the family room; the next start retries")
        for user_id in pending:
            if invite(token, state["room_id"], user_id):
                invited.add(user_id)
                log(f"Invited {user_id} to the family room")
            else:
                log_warn(f"could not invite {user_id} to the family room; the next start retries")
        state["invited"] = sorted(invited | set(state.get("invited", [])))
        save_family_room_state(state)
    finally:
        matrix_logout(token)
    if created:
        render_config()
    return created


# --- 5. The household rules ---

# config/openclaw/household/AGENTS.md, copied into every workspace at this path,
# which openclaw-pre-start.py names to the bootstrap-extra-files hook: the hook
# injects only files inside the workspace. A dot-directory, because the copy
# takes its directory over as root, and `household/` is a name an agent could
# pick for its own notes; openclaw-sync.py keeps it out of the memory branches.
HOUSEHOLD_RULES = pilib.PROJECT_DIR / "config" / "openclaw" / "household" / "AGENTS.md"
HOUSEHOLD_RULES_DIR = ".household"
HOUSEHOLD_RULES_PATH = f"{HOUSEHOLD_RULES_DIR}/AGENTS.md"

# As root, so the agent - which runs as node - can read the copy but neither
# edit nor delete it. Missing directories, workspaces/ included, are created as
# node first: root-owned, OpenClaw could not seed a workspace in them. Prints
# the agents whose copy changed; sha256sum because the image has no cmp.
PLACE_RULES = f"""
    set -e
    [ -d "{STATE_DIR}/workspaces" ] || install -d -o {CONTAINER_UID} -g {CONTAINER_UID} -m 0755 "{STATE_DIR}/workspaces"
    for agent in "$@"; do
        workspace="{STATE_DIR}/workspaces/$agent"
        [ -d "$workspace" ] || install -d -o {CONTAINER_UID} -g {CONTAINER_UID} -m 0755 "$workspace"
        install -d -o 0 -g 0 -m 0755 "$workspace/{HOUSEHOLD_RULES_DIR}"
        copy="$workspace/{HOUSEHOLD_RULES_PATH}"
        if [ -f "$copy" ] && [ "$(sha256sum < "$copy")" = "$(sha256sum < /tmp/rules)" ]; then
            continue
        fi
        install -o 0 -g 0 -m 0444 /tmp/rules "$copy"
        echo "$agent"
    done
"""


def ensure_household_rules():
    agents = [person["agent"] for person in read_people()]
    if family_room_state().get("room_id"):
        agents.append(FAMILY_AGENT)
    if not agents:
        return
    image, volume = gateway_image_and_volume()
    proc = docker(
        "run", "--rm", "--network", "none", "--user", "0:0",
        "-v", f"{volume}:{STATE_DIR}", "-v", f"{HOUSEHOLD_RULES}:/tmp/rules:ro",
        "--entrypoint", "sh", image, "-c", PLACE_RULES, "sh", *agents,
    )  # fmt: skip
    if proc.returncode != 0:
        die(f"could not place the household rules: {proc.stderr.strip()[-400:]}")
    changed = proc.stdout.split()
    if changed:
        log(f"Household rules placed in {len(changed)} workspace(s)")


# The memory scope the indexes were last rebuilt for, as memory_scope() spells it.
MEMORY_SCOPE_FILE = "memory-index-scope"
REINDEX_CONTAINER = "pi-openclaw-reindex"


def memory_scope():
    """What the memory indexes are built from: each agent's workspace and the
    paths it also searches, the search settings, and the image that indexes
    them. A digest, recorded once the indexes are rebuilt for it."""
    config = json.loads((data_dir() / "openclaw.json").read_text(encoding="utf-8"))
    entries = config.get("agents", {}).get("entries", {})
    scope = {
        "image": inspect(CONTAINER, "{{.Config.Image}}"),
        "agents": {agent: [entry.get("workspace"), entry.get("memory")] for agent, entry in entries.items()},
        "memory": config.get("memory"),
    }
    return hashlib.sha256(json.dumps(scope, sort_keys=True).encode()).hexdigest()


def memory_scope_changed(scope):
    try:
        return (data_dir() / MEMORY_SCOPE_FILE).read_text(encoding="utf-8").strip() != scope
    except OSError:
        return True


def run_reindex():
    docker("rm", "-f", REINDEX_CONTAINER)
    return subprocess.run(
        ["docker", "compose", "run", "--rm", "--no-deps", "-T", "--name", REINDEX_CONTAINER, "openclaw",
         "node", "openclaw.mjs", "memory", "status", "--index", "--json"],
        cwd=str(pilib.PROJECT_DIR), stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=600,
        check=False,
    )  # fmt: skip


def rebuild_memory_indexes(scope):
    """OpenClaw leaves a memory index whose scope changed - the family room's
    paths added to every agent, a provider switched - serving stale results,
    and waits for this command, because a rebuild may call an embeddings API.
    Search is keyword-only here (openclaw-pre-start.py), so it costs nothing.
    The command refuses while a gateway owns the state directory, so it runs
    with the gateway stopped, in a one-off of its own service definition: the
    same volumes, read-only config and env file. Named, so one left behind by a
    timeout is removed rather than left to contend with the gateway for the
    state database."""
    try:
        proc = retry_while_state_locked(run_reindex)
    except subprocess.TimeoutExpired:
        docker("rm", "-f", REINDEX_CONTAINER)
        log_warn("the memory index rebuild timed out; the next start retries")
        return
    if proc.returncode != 0:
        log_warn(f"could not rebuild the memory indexes; the next start retries: {proc.stderr.strip()[-400:]}")
        return
    scope_file = data_dir() / MEMORY_SCOPE_FILE
    pilib.write_file_atomic(scope_file, scope + "\n")
    fix_ownership(scope_file)
    log("Rebuilt the memory indexes for their new scope")


def restart_gateway(reindex_scope):
    log(f"Restarting {CONTAINER} to apply the changes")
    if not stop_gateway():
        die(f"could not stop {CONTAINER}")
    if reindex_scope:
        rebuild_memory_indexes(reindex_scope)
    if docker("start", CONTAINER).returncode != 0:
        die(f"could not start {CONTAINER}")
    # The CLI steps after it exec into the gateway, and fail against one still
    # starting.
    if not pilib.wait_for_health(CONTAINER):
        die(f"{CONTAINER} did not come back healthy after the restart")


# --- 6. Nextcloud ---

NEXTCLOUD = "pi-nextcloud"
# What the person sees in Nextcloud's security settings, where they can revoke it.
NEXTCLOUD_TOKEN_NAME = "Family assistant (OpenClaw)"
APP_PASSWORD = re.compile(r"^[A-Za-z0-9-]{20,}$")


def mint_app_password(account):
    proc = docker("exec", NEXTCLOUD, "php", "occ", "user:auth-tokens:add", "--name", NEXTCLOUD_TOKEN_NAME, account)
    lines = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
    if proc.returncode != 0 or not lines or not APP_PASSWORD.match(lines[-1]):
        return ""
    return lines[-1]


def has_secret_file(token_file):
    """The directory belongs to the gateway's uid, mode 0700: a non-root run
    by another user cannot look inside, and could not write a new one either."""
    try:
        return bool(token_file.read_text(encoding="utf-8").strip())
    except FileNotFoundError:
        return False
    except PermissionError:
        return True


def ensure_nextcloud_app_passwords(people):
    """One app password per person, minted as that person by occ, so the
    plugin acts with exactly their rights and nobody else's. A person whose
    Nextcloud account does not exist yet - it is created at their first sign-in
    - gets one at the first start after that. A lost file means a new password;
    the old one stays listed in their settings until they revoke it."""
    if not pilib.container_is_running(NEXTCLOUD):
        return
    token_dir = data_dir() / "secrets" / "nextcloud"
    for person in people:
        account = person.get("email")
        token_file = token_dir / person["agent"]
        if not account or has_secret_file(token_file):
            continue
        if docker("exec", NEXTCLOUD, "php", "occ", "user:info", account).returncode != 0:
            continue
        secret = mint_app_password(account)
        if not secret:
            log_warn(f"could not mint {person['agent']}'s Nextcloud app password")
            continue
        pilib.write_file_atomic(token_file, secret)
        safe_chmod(0o600, token_file)
        try:
            os.chown(token_file, CONTAINER_UID, CONTAINER_UID)
        except OSError:
            log_warn(f"could not chown {token_file} to {CONTAINER_UID}; the gateway cannot read it")
        log(f"Minted {person['agent']}'s Nextcloud app password")


# --- 7. Immich ---

IMMICH = "pi-immich"
# What the person sees under API keys in Immich's account settings, where they
# can delete it.
IMMICH_KEY_NAME = "Family assistant (OpenClaw)"
# What config/openclaw/plugins/immich calls, and nothing more.
IMMICH_PERMISSIONS = "asset.read,asset.view,album.read"
# Immich mints a key only for the account that asks - its API has no admin route
# to give someone one - so the row goes the way AGENTS.md allows when there is
# no API: through the database, as Immich's own ApiKeyService writes it (the
# SHA-256 digest of the secret). It lives here rather than in an Immich
# bootstrap because the key is the assistant's, and is tried through the
# plugin's own path before it is kept.
IMMICH_MINT_SQL = """
INSERT INTO api_key (name, key, "userId", permissions)
SELECT :'key_name', decode(:'key_hash', 'hex'), id, string_to_array(:'permissions', ',')::varchar[]
FROM "user" WHERE lower(email) = lower(:'email') AND "deletedAt" IS NULL
RETURNING id;
"""
IMMICH_DROP_SQL = "DELETE FROM api_key WHERE id = :'key_id';\n"
# From inside the gateway, on the `assistant` network, as the plugin calls it.
# Prints the HTTP status, or 0 when Immich did not answer at all.
IMMICH_TRY_KEY = """
const key = (await new Response(process.stdin).text()).trim();
const status = await fetch("http://immich-server:2283/api/search/metadata", {
  method: "POST",
  headers: { "x-api-key": key, "content-type": "application/json" },
  body: JSON.stringify({ size: 1 }),
  signal: AbortSignal.timeout(30000),
}).then((response) => response.status, () => 0);
console.log(status);
"""


def immich_key_answer(secret):
    """200 when the key works, 401/403 when Immich refuses it, 0 when it did
    not answer."""
    proc = docker("exec", "-i", CONTAINER, "node", "--input-type=module", "-e", IMMICH_TRY_KEY, input_text=secret)
    try:
        return int(proc.stdout.strip().splitlines()[-1])
    except (IndexError, ValueError):
        return 0


def readable_key_dir():
    """The key directory, or None when this run cannot look inside it: it
    belongs to the gateway's uid, mode 0700, so a non-root run sees no file -
    and must not take that for "nobody has a key"."""
    key_dir = data_dir() / "secrets" / "immich"
    return key_dir if os.access(key_dir, os.R_OK | os.X_OK) else None


def ensure_immich_api_keys(people):
    """One API key per person with an Immich account, limited to what the
    immich plugin reads, so it sees that person's photos and nobody else's.
    An account only exists after its owner's first sign-in: until then that
    person is skipped, and gets one at the next run. Returns False when a key
    was minted but Immich refused it - the bump that changed how keys are
    stored. Immich not answering is not that: the key is dropped and the next
    run tries again."""
    key_dir = readable_key_dir()
    if key_dir is None:
        log_debug("the Immich key directory is not readable by this user; skipping the keys")
        return True
    for person in people:
        key_file = key_dir / person["agent"]
        if not person.get("email") or key_file.exists():
            continue
        secret = secrets.token_urlsafe(32)
        proc = pilib.postgres_sql(
            "immich",
            IMMICH_MINT_SQL,
            key_name=IMMICH_KEY_NAME,
            key_hash=hashlib.sha256(secret.encode()).hexdigest(),
            permissions=IMMICH_PERMISSIONS,
            email=person["email"],
        )
        if proc.returncode != 0:
            log_warn(f"could not mint {person['agent']}'s Immich key: psql failed")
            return False
        key_id = proc.stdout.strip()
        if not key_id:
            log_debug(f"{person['agent']} has no Immich account yet")
            continue
        answer = immich_key_answer(secret)
        if answer != 200:
            pilib.postgres_sql("immich", IMMICH_DROP_SQL, key_id=key_id)
            if answer in (401, 403):
                log_warn(f"Immich refused the key minted for {person['agent']}: has it changed how it stores keys?")
                return False
            log_warn(f"Immich did not answer the key minted for {person['agent']}; the next run retries")
            continue
        pilib.write_file_atomic(key_file, secret)
        safe_chmod(0o600, key_file)
        try:
            os.chown(key_file, CONTAINER_UID, CONTAINER_UID)
        except OSError:
            log_warn(f"could not chown {key_file} to {CONTAINER_UID}; the gateway cannot read it")
        log(f"Minted {person['agent']}'s Immich key")
    return True


# The morning photos: one job per person, created once. A person who moves it
# or stops it, through their assistant, keeps it that way: the record of who
# already got one is what stops it coming back at the next run.
MORNING_PHOTOS_FILE = "morning-photos.json"
MORNING_PHOTOS_NAME = "Morning photos from a year ago"
MORNING_PHOTOS_CRON = "0 8 * * *"
# config/openclaw/plugins/immich's MORNING_MARKER: its before_agent_reply hook
# answers the job with the photos, so the run never reaches the model.
MORNING_PHOTOS_MARKER = "[immich:on-this-day]"


def morning_photos_command(agent, room_id, timezone):
    """The CLI call that creates one person's job, delivered to their own
    conversation with the assistant by its room ID: by their Matrix ID it
    would follow m.direct. tests/openclaw-config-contract.py checks every flag
    against the pinned image."""
    return [
        "node", "openclaw.mjs", "automations", "add",
        "--agent", agent, "--name", MORNING_PHOTOS_NAME,
        "--cron", MORNING_PHOTOS_CRON, "--tz", timezone, "--exact",
        "--session", "isolated", "--message", MORNING_PHOTOS_MARKER, "--tools", "",
        "--announce", "--channel", "matrix", "--to", f"room:{room_id}",
        "--declaration-key", f"pi-pcloud:morning-photos:{agent}", "--json",
    ]  # fmt: skip


def ensure_morning_photos(people, server_name, rooms):
    """A daily job for each person who has an Immich key and a conversation
    with the assistant (rooms, from ensure_assistant_rooms). Returns False when
    one could not be created."""
    key_dir = readable_key_dir()
    if key_dir is None:
        log_debug("the Immich key directory is not readable by this user; skipping the morning photos")
        return True
    state_file = data_dir() / MORNING_PHOTOS_FILE
    try:
        given = json.loads(state_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        given = {}
    timezone = get_env_value("TIMEZONE") or "Europe/Paris"
    ok = True
    created = False
    for person in people:
        room_id = rooms.get(f"@{person['id']}:{server_name}")
        if person["agent"] in given or not room_id or not (key_dir / person["agent"]).exists():
            continue
        command = morning_photos_command(person["agent"], room_id, timezone)
        proc = docker("exec", CONTAINER, *command, timeout=120)
        try:
            added = json.loads(proc.stdout) if proc.returncode == 0 else {}
        except json.JSONDecodeError:
            added = {}
        job_id = added.get("id") or (added.get("job") or {}).get("id")
        if not job_id:
            log_warn(f"could not create {person['agent']}'s morning photos: {proc.stderr.strip()[-300:]}")
            ok = False
            continue
        given[person["agent"]] = job_id
        created = True
        log(f"Created {person['agent']}'s morning photos, at 08:00")
    if created:
        pilib.write_file_atomic(state_file, json.dumps(given, indent=2) + "\n")
        fix_ownership(state_file)
    return ok


def ensure_immich_side(people, server_name, rooms):
    """Step 7, at every start and every morning (--immich). Dies when it should
    have given someone their key or job and could not."""
    if not pilib.container_is_running(IMMICH):
        return
    if not pilib.wait_for_health(IMMICH):
        log_warn(f"{IMMICH} is not healthy; the next run gives out the keys and morning photos")
        return
    keys_ok = ensure_immich_api_keys(people)
    jobs_ok = ensure_morning_photos(people, server_name, rooms)
    if not keys_ok:
        die("could not give the assistant an Immich key; config/openclaw/plugins/immich has none to read photos with")
    if not jobs_ok:
        die("could not create someone's morning photos; the next run tries again")


# --- 8. Each person's conversation with the assistant ---


def assistant_rooms(token, bot_id, people, server_name, mapped):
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


def ensure_assistant_rooms(server_name, people):
    """Puts each person's conversation with the assistant first in the bot's
    m.direct, and returns them. OpenClaw sends anything addressed to a person -
    a reminder from someone else, the morning photos - to the first room listed
    there, and the weekly check's room, also a direct room with the bot, could
    be that one. Returns {} when the bot cannot sign in."""
    bot_id = f"@{BOT_LOCALPART}:{server_name}"
    token = matrix_login(bot_id, matrix_password(), "openclaw-bootstrap")
    if not token:
        log_warn("the bot could not sign in to check each person's conversation with the assistant")
        return {}
    try:
        direct_path = f"/_matrix/client/v3/user/{quote(bot_id, safe='')}/account_data/m.direct"
        status, direct = matrix_api(token, "GET", direct_path)
        direct = direct if status == 200 and isinstance(direct, dict) else {}
        rooms = assistant_rooms(token, bot_id, people, server_name, direct)
        wanted = {**direct}
        for user, room_id in rooms.items():
            wanted[user] = [room_id, *(room for room in direct.get(user, []) if room != room_id)]
        if wanted != direct:
            if matrix_api(token, "PUT", direct_path, wanted)[0] == 200:
                log(f"Listed {len(rooms)} people's conversation with the assistant first in the bot's m.direct")
            else:
                log_warn("could not update the bot's m.direct; a message to a person may reach another room")
        return rooms
    finally:
        matrix_logout(token)


def main():
    if not pilib.wait_for_container(CONTAINER):
        die(f"{CONTAINER} is not running")
    host_name = get_env_value("HOST_NAME") or "pi.lan"
    if not pilib.wait_for_health("pi-tuwunel"):
        die("Tuwunel is not healthy, so the bot account cannot be checked")

    # A fresh start after an install already loads the plugin; only what
    # changes after it calls for a restart.
    if ensure_plugins():
        if docker("start", CONTAINER).returncode != 0:
            die(f"could not start {CONTAINER} after the plugin install")
        # An image bump reinstalls the plugins without asking for a restart,
        # and the CLI steps below fail against a gateway still starting.
        if not pilib.wait_for_health(CONTAINER):
            die(f"{CONTAINER} did not come back healthy after the plugin install")
    server_name = f"chat.{host_name}"
    password = matrix_password()
    restart = ensure_bot_account(server_name, password)
    restart = sync_people() or restart
    restart = ensure_family_room(server_name, password, read_people()) or restart
    restart = runs_stale_config() or restart
    # After the steps above, which re-render the config it is read from.
    scope = memory_scope()
    reindex = memory_scope_changed(scope)
    # Before anything that can die: the next run finds people.json and the
    # family room already current, and would never ask for this restart again.
    if restart or reindex:
        restart_gateway(scope if reindex else None)
        restart = True
    ensure_household_rules()
    ensure_nextcloud_app_passwords(read_people())
    if not restart:
        # Needs the device logged in, which a restart just undid; the next
        # start does it instead.
        ensure_room_key_backup()
    rooms = ensure_assistant_rooms(server_name, read_people())
    ensure_immich_side(read_people(), server_name, rooms)


def immich_only():
    """Steps 8 and 7 on their own: conversations, keys and morning photos for
    whoever signed in to Immich or wrote to the assistant since the last run.
    Nothing here restarts the gateway."""
    if not pilib.container_is_running(CONTAINER):
        log_debug(f"{CONTAINER} is not running; nothing to do")
        return
    server_name = f"chat.{get_env_value('HOST_NAME') or 'pi.lan'}"
    rooms = ensure_assistant_rooms(server_name, read_people())
    ensure_immich_side(read_people(), server_name, rooms)


if __name__ == "__main__":
    if sys.argv[1:] == ["--immich"]:
        immich_only()
    else:
        main()
