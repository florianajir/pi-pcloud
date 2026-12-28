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
3. The people it answers: LLDAP's household group, cached for
   openclaw-pre-start.py, which renders one agent per person; and its admin
   group, the accounts its Control UI admits. The keys of someone who left the
   household are deleted.
4. The family room: one encrypted room, created by the bot, where a shared
   family agent answers whoever mentions it; every person is invited once
   their Matrix account exists, and whoever left the household is reported.
5. The household rules (config/openclaw/household/AGENTS.md): a read-only copy
   in every workspace, which the gateway injects into each agent's prompt; and
   every agent's memory index, rebuilt with the gateway stopped when its
   scope changed.
6. Its Nextcloud side, when Nextcloud runs: an app password per person, which
   the nextcloud plugin (config/openclaw/plugins/nextcloud) acts with, and an
   account for the family room's agent, whose Family calendar everyone shares.
7. Each person's conversation with the assistant, first in the bot's
   m.direct, which is where OpenClaw sends anything addressed to them.

Its Forgejo side is scripts/openclaw-sync.py's, which runs whenever Forgejo
starts or stops rather than when this does. The morning photos are
scripts/openclaw-morning-photos-bootstrap.py's, after Immich's keys.

Restarts the gateway once if the account, the people, the family room or the
memory indexes' scope changed, or if the config it runs is not the one last
rendered. Idempotent: the next start redoes nothing that is already in place.
A step that is refused leaves the others to run, then fails the script.
"""

import base64
import hashlib
import hmac
import json
import re
import subprocess
import sys
import time
from typing import NamedTuple
from urllib.parse import quote
from xml.etree import ElementTree
from xml.sax.saxutils import escape

import pilib
from openclaw_lib import (
    ADMINS_FILE,
    ASSISTANT_BOT_LOCALPART,
    CONFIG_FILE,
    FAMILY_AGENT,
    FAMILY_CALENDAR_URI,
    FAMILY_NEXTCLOUD_ACCOUNT,
    FAMILY_ROOM_FILE,
    FAMILY_TASKS_URI,
    NEXTCLOUD,
    OPENCLAW_STATE_DIR,
    OPENCLAW_UID,
    PEOPLE_FILE,
    PER_PERSON_DIRS,
    TUWUNEL,
    assistant_data_dir,
    assistant_matrix_password,
    assistant_people,
    assistant_secret_dir,
    ensure_assistant_rooms,
    gateway_image_and_volume,
    hand_to_gateway,
    is_lost_list,
    matrix_account_exists,
    matrix_api,
    matrix_login,
    matrix_logout,
    mint_app_password,
    occ,
)
from pilib import (
    ADMIN_GROUP,
    HOUSEHOLD_GROUP,
    CurlError,
    die,
    directory_lock,
    docker,
    docker_curl_status,
    docker_inspect,
    fix_ownership,
    get_env_value,
    has_secret_file,
    lldap_graphql,
    lldap_sign_in,
    log,
    log_debug,
    log_error,
    log_warn,
    read_json,
    read_stripped,
    resolve_data_location_path,
)

CONTAINER = "pi-openclaw"
MATRIX_PLUGIN = "@openclaw/matrix"
SEARXNG_PLUGIN = "@openclaw/searxng-plugin"
# The shared-secret registration MAC covers the account's admin flag, spelled
# as one of two fixed words (Synapse's protocol, which Tuwunel implements).
REGISTER_AS_USER = b"notadmin"

# Every generation of a plugin's install: a reinstall writes a sibling
# `openclaw-matrix-<hash>__openclaw-generation__<id>` before retiring the old
# one, so a glob can match two directories at once.
MATRIX_GLOB = f"{OPENCLAW_STATE_DIR}/npm/projects/openclaw-matrix-*/node_modules/{MATRIX_PLUGIN}"
SEARXNG_GLOB = f"{OPENCLAW_STATE_DIR}/npm/projects/openclaw-searxng-plugin-*/node_modules/{SEARXNG_PLUGIN}"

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


# What this run could not set up; main() fails on it once the other steps have run.
FAILURES = []


def fail(message):
    log_error(message)
    FAILURES.append(message)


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


# --- 1. The plugins ---


def one_shot(image, volume, script, args, network=()):
    """A throwaway container of the gateway's own image on its state volume,
    so it works whether the gateway is running or stopped."""
    return docker(
        "run", "--rm", *network, "--user", f"{OPENCLAW_UID}:{OPENCLAW_UID}",
        "-v", f"{volume}:{OPENCLAW_STATE_DIR}",
        "--tmpfs", f"/home/node/.cache:uid={OPENCLAW_UID},gid={OPENCLAW_UID}",
        "-e", f"OPENCLAW_STATE_DIR={OPENCLAW_STATE_DIR}", "-e", "OPENCLAW_CONFIG_PATH=/tmp/install/openclaw.json",
        "--entrypoint", "sh", image, "-c", script, "sh", *args,
    )  # fmt: skip


def missing_plugins(image, volume, version):
    proc = one_shot(image, volume, COMPLETE_GENERATIONS, [], ("--network", "none"))
    complete = set(proc.stdout.splitlines())
    return [plugin for plugin in (MATRIX_PLUGIN, SEARXNG_PLUGIN) if f"{plugin} {version}" not in complete]


def ensure_plugins():
    image, volume = gateway_image_and_volume(CONTAINER)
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
    marker = assistant_data_dir() / "matrix-account"
    user_id = f"@{ASSISTANT_BOT_LOCALPART}:{server_name}"
    if read_stripped(marker) == user_id:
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
            b"\x00".join([nonce.encode(), ASSISTANT_BOT_LOCALPART.encode(), password.encode(), REGISTER_AS_USER]),
            hashlib.sha1,
        ).hexdigest()
        body = {
            "nonce": nonce,
            "username": ASSISTANT_BOT_LOCALPART,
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
# `matrix verify` goes through the gateway, and needs the bot's device logged
# in, which the container's health check does not wait for.
ROOM_KEY_STATUS_TRIES = 5
ROOM_KEY_STATUS_INTERVAL = 10


def room_key_backup_missing(verify):
    """Whether the homeserver has no backup; None when the gateway does not say."""
    for attempt in range(ROOM_KEY_STATUS_TRIES):
        if attempt:
            time.sleep(ROOM_KEY_STATUS_INTERVAL)
        status = docker(*verify, "status", timeout=180)
        if "Backup: missing" in status.stdout:
            return True
        if status.returncode == 0 and "Backup:" in status.stdout:
            return False
    return None


def ensure_room_key_backup():
    """Server-side room-key backup for the bot's device: what lets a crypto
    store lost to an unclean shutdown (upstream issue #158784) be restored
    rather than leave every encrypted DM unreadable. Output discarded: the
    bootstrap can print the recovery key, which then only lives in the state
    volume - and in Backrest's snapshots of it.

    Checked once per gateway start: the CLI takes over 30 s to start on a Pi,
    and only this step creates the backup, which lives on the homeserver."""
    started = docker_inspect(CONTAINER, "{{.State.StartedAt}}")
    marker = assistant_data_dir() / ROOM_KEY_BACKUP_FILE
    if started and read_stripped(marker) == started:
        log_debug("The room-key backup was already confirmed for this gateway start")
        return
    verify = ["exec", CONTAINER, "node", "openclaw.mjs", "matrix", "verify"]
    missing = room_key_backup_missing(verify) if pilib.wait_for_health(CONTAINER) else None
    if missing is None:
        fail("could not tell whether the bot's room keys are backed up; run `openclaw matrix verify status` by hand")
        return
    if missing:
        if docker(*verify, "bootstrap", timeout=300).returncode != 0:
            fail("could not create the bot's room-key backup; run `openclaw matrix verify bootstrap` by hand")
            return
        log("Created the bot's server-side room-key backup")
    if started:
        pilib.write_file_atomic(marker, started + "\n")
        fix_ownership(marker)


# --- 3. The people it answers ---


def agent_id(uid):
    """An OpenClaw agent id: ^[a-z0-9_][a-z0-9_-]{0,63}$."""
    return re.sub(r"[^a-z0-9_-]", "_", uid.lower())[:64]


def lldap_users():
    query = "{ users { id email displayName groups { displayName } } }"
    return lldap_graphql(lldap_sign_in(), query)["users"]


def group_names(user):
    return {group["displayName"] for group in user["groups"]}


def people_from(users):
    people = []
    agents = {FAMILY_AGENT}
    for user in sorted(users, key=lambda user: user["id"].lower()):
        groups = group_names(user)
        if HOUSEHOLD_GROUP not in groups:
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


def admins_from(users):
    """Everyone Authelia lets through to the Control UI - its rule names the
    admin group - including those the people list leaves out."""
    return sorted(user["id"].lower() for user in users if ADMIN_GROUP in group_names(user))


def cache(name, value):
    """Whether a list cached for openclaw-pre-start.py changed; written only then."""
    path = assistant_data_dir() / name
    try:
        if json.loads(path.read_text(encoding="utf-8")) == value:
            return False
    except (OSError, json.JSONDecodeError):
        pass
    pilib.write_file_atomic(path, json.dumps(value, indent=2) + "\n")
    fix_ownership(path)
    return True


def sync_from_lldap():
    try:
        users = lldap_users()
    except CurlError as exc:
        fail(f"LLDAP did not answer ({exc}); keeping the cached people and admins")
        return False
    people = people_from(users)
    admins = admins_from(users)
    people_changed = cache(PEOPLE_FILE, people)
    admins_changed = cache(ADMINS_FILE, admins)
    # Even unchanged: a run that failed here left them cached beside the old config.
    render_config()
    if people_changed:
        log(f"The assistant now answers {len(people)} people")
    if admins_changed:
        log(f"The Control UI now admits {len(admins)} admins")
    return people_changed or admins_changed


def delete_departed_secrets(people):
    """The Nextcloud, Immich and Paperless keys of whoever the assistant no
    longer answers, leftover temporary copies included. Each file is the only
    live copy of its key: what stays listed in the service opens nothing."""
    if is_lost_list(people):
        return
    kept = {FAMILY_AGENT, *(person["agent"] for person in people)}
    for plugin in PER_PERSON_DIRS:
        secret_dir = assistant_secret_dir(plugin)
        if secret_dir is None:
            log_debug(f"The assistant's {plugin} keys are missing, or not readable by this user")
            continue
        # The lock of the hooks that write there, which a timer also runs.
        with directory_lock(secret_dir):
            for path in sorted(secret_dir.iterdir()):
                if path.name not in kept:
                    path.unlink()
                    log(f"Deleted {path.name}'s {plugin} key: the assistant no longer answers them")


def runs_stale_config():
    """Whether the gateway runs an older openclaw.json than the one rendered.
    compose mounts that file on its own, and write_file_atomic replaces it with
    a new inode, which a single-file bind mount never follows: the gateway keeps
    reading what it started with, and its config hot reload never sees the new
    render. Enabling or disabling maigret re-renders it without any restart."""
    proc = docker("exec", CONTAINER, "sha256sum", f"{OPENCLAW_STATE_DIR}/{CONFIG_FILE}")
    running = proc.stdout.split()[0] if proc.returncode == 0 and proc.stdout else ""
    rendered = hashlib.sha256((assistant_data_dir() / CONFIG_FILE).read_bytes()).hexdigest()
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
FAMILY_ROOM_NAME = "Family"
FAMILY_ROOM_TOPIC = (
    "The family's room. Mention @Assistant to ask it something; what it learns here, it remembers for everyone."
)


def family_room_state():
    return read_json(assistant_data_dir() / FAMILY_ROOM_FILE, {})


def save_family_room_state(state):
    path = assistant_data_dir() / FAMILY_ROOM_FILE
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
        fail(f"creating the family room answered {status} {created.get('errcode', '')}")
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


def room_membership(token, room_id, user_id):
    """The person's membership in the room, "" when they never had one, or None
    when Matrix did not say."""
    room = f"/_matrix/client/v3/rooms/{quote(room_id, safe='')}"
    status, member = matrix_api(token, "GET", f"{room}/state/m.room.member/{quote(user_id, safe='')}")
    if status == 404:
        return ""
    return member.get("membership") if status == 200 else None


def invite(token, room_id, user_id, returning):
    """Invites anyone who never had a membership in the room: someone who left
    it stays out until a member invites them back, or until they leave the
    household and return."""
    membership = room_membership(token, room_id, user_id)
    if membership and not (membership == "leave" and returning):
        return True
    path = f"/_matrix/client/v3/rooms/{quote(room_id, safe='')}/invite"
    return matrix_api(token, "POST", path, {"user_id": user_id})[0] == 200


def report_departed_member(token, room_id, user_id):
    """Says how to take out of the room someone who left the household. The bot
    cannot: every member is an administrator there, and it is not."""
    membership = room_membership(token, room_id, user_id)
    if membership is None:
        fail(f"could not tell whether {user_id} is still in the family room")
    command = {
        "join": f"!admin users force-leave-room {user_id} {room_id}",
        "invite": f"!admin users reject-invites {user_id}",
    }.get(membership)
    if command:
        log_warn(f"{user_id} left the household but not the family room; send `{command}` in Tuwunel's admin room")


def ensure_family_room(server_name, password, people):
    """Creates the room once and invites each person whose Matrix account
    exists. Signs in only when there is something to do. Returns whether the
    room was just created, which the gateway needs a restart to bind."""
    if not people:
        return False
    state = family_room_state()
    household = {f"@{person['id']}:{server_name}" for person in people}
    invited, departed = set(state.get("invited", [])), set(state.get("departed", []))
    returning = departed & household
    departed -= household
    if not is_lost_list(people):
        departed |= invited - household
        invited &= household
    pending = sorted(user_id for user_id in household - invited if matrix_account_exists(user_id))
    if state.get("room_id") and state.get("bot_demoted") and not pending and not departed:
        return False

    bot_id = f"@{ASSISTANT_BOT_LOCALPART}:{server_name}"
    token = matrix_login(bot_id, password, "openclaw-bootstrap")
    if not token:
        fail("the bot could not sign in to set up the family room")
        return False
    created = False
    try:
        if not state.get("room_id"):
            room_id = create_family_room(token, pending)
            if not room_id:
                return False
            # Saved before anything else can fail: one room, ever.
            state = {"room_id": room_id, "invited": pending, "bot_demoted": False}
            save_family_room_state(state)
            created = True
            log(f"Created the family room {room_id}, inviting {len(pending)} people")
            invited, pending = set(pending), []
        if not state.get("bot_demoted"):
            state["bot_demoted"] = demote_bot(token, state["room_id"], bot_id)
            if not state["bot_demoted"]:
                fail("could not lower the bot's rank in the family room")
        for user_id in pending:
            if invite(token, state["room_id"], user_id, user_id in returning):
                invited.add(user_id)
                log(f"Invited {user_id} to the family room")
            else:
                fail(f"could not invite {user_id} to the family room")
        for user_id in sorted(departed):
            report_departed_member(token, state["room_id"], user_id)
        state |= {"invited": sorted(invited), "departed": sorted(departed | (returning - invited))}
        if state != family_room_state():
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
    [ -d "{OPENCLAW_STATE_DIR}/workspaces" ] ||
        install -d -o {OPENCLAW_UID} -g {OPENCLAW_UID} -m 0755 "{OPENCLAW_STATE_DIR}/workspaces"
    for agent in "$@"; do
        workspace="{OPENCLAW_STATE_DIR}/workspaces/$agent"
        [ -d "$workspace" ] || install -d -o {OPENCLAW_UID} -g {OPENCLAW_UID} -m 0755 "$workspace"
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
    agents = [person["agent"] for person in assistant_people()]
    if family_room_state().get("room_id"):
        agents.append(FAMILY_AGENT)
    if not agents:
        return
    image, volume = gateway_image_and_volume(CONTAINER)
    proc = docker(
        "run", "--rm", "--network", "none", "--user", "0:0",
        "-v", f"{volume}:{OPENCLAW_STATE_DIR}", "-v", f"{HOUSEHOLD_RULES}:/tmp/rules:ro",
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
    config = json.loads((assistant_data_dir() / CONFIG_FILE).read_text(encoding="utf-8"))
    entries = config.get("agents", {}).get("entries", {})
    scope = {
        "image": docker_inspect(CONTAINER, "{{.Config.Image}}"),
        "agents": {agent: [entry.get("workspace"), entry.get("memory")] for agent, entry in entries.items()},
        "memory": config.get("memory"),
    }
    return hashlib.sha256(json.dumps(scope, sort_keys=True).encode()).hexdigest()


def memory_scope_changed(scope):
    try:
        return (assistant_data_dir() / MEMORY_SCOPE_FILE).read_text(encoding="utf-8").strip() != scope
    except OSError:
        return True


def run_reindex():
    docker("rm", "-f", REINDEX_CONTAINER)
    return pilib.compose(
        "run", "--rm", "--no-deps", "-T", "--name", REINDEX_CONTAINER, "openclaw",
        "node", "openclaw.mjs", "memory", "status", "--index", "--json", timeout=600,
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
        fail("the memory index rebuild timed out; memory search still runs on its old indexes")
        return
    if proc.returncode != 0:
        fail(f"memory search still runs on its old indexes, which could not be rebuilt: {proc.stderr.strip()[-400:]}")
        return
    scope_file = assistant_data_dir() / MEMORY_SCOPE_FILE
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

NEXTCLOUD_TOKEN_NAME = "Family assistant (OpenClaw)"
# What people see when they share a calendar of theirs with the family room, and
# beside the Family calendar's name in their own Nextcloud.
FAMILY_ACCOUNT_NAME = "Family assistant"


def create_family_account():
    """Nobody signs in to it: the password occ generates is shown to no one.
    Outside the household's group, Nextcloud would refuse to share its calendar."""
    options = ("--generate-password", "--display-name", FAMILY_ACCOUNT_NAME, "--group", pilib.HOUSEHOLD_GROUP)
    proc = occ("user:add", *options, FAMILY_NEXTCLOUD_ACCOUNT)
    if proc.returncode != 0:
        fail(f"could not create the Nextcloud account {FAMILY_NEXTCLOUD_ACCOUNT}")
        return False
    log(f"Created the Nextcloud account {FAMILY_NEXTCLOUD_ACCOUNT}")
    return True


def store_app_password(agent, account):
    secret = mint_app_password(account, NEXTCLOUD_TOKEN_NAME)
    if not secret:
        fail(f"could not mint {agent}'s Nextcloud app password")
        return
    token_file = assistant_data_dir() / "secrets" / "nextcloud" / agent
    pilib.write_file_atomic(token_file, secret)
    hand_to_gateway(token_file, f"{agent}'s Nextcloud app password")
    log(f"Minted {agent}'s Nextcloud app password")


def ensure_nextcloud_app_passwords(people):
    """One app password per person, minted as that person by occ, so the
    plugin acts with exactly their rights and nobody else's. A person whose
    Nextcloud account does not exist yet - it is created at their first sign-in
    - gets one at the first start after that. A lost file means a new password;
    the old one stays listed in their settings until they revoke it."""
    token_dir = assistant_data_dir() / "secrets" / "nextcloud"
    for person in people:
        account = person.get("email")
        if not account or has_secret_file(token_dir / person["agent"]):
            continue
        if occ("user:info", account).returncode != 0:
            continue
        store_app_password(person["agent"], account)


class Collection(NamedTuple):
    """One of the family room's account, shared with the household."""

    uri: str
    name: str
    component: str

    @property
    def url(self):
        return f"http://nextcloud/remote.php/dav/calendars/{FAMILY_NEXTCLOUD_ACCOUNT}/{self.uri}/"


FAMILY_CALENDAR = Collection(FAMILY_CALENDAR_URI, "Family", "VEVENT")
# Apart from the calendar, which holds events alone: what a collection takes is
# set when it is made.
FAMILY_TASKS = Collection(FAMILY_TASKS_URI, "Family tasks", "VTODO")
DAV_NAMESPACES = {"d": "DAV:", "c": "urn:ietf:params:xml:ns:caldav", "oc": "http://owncloud.org/ns"}
XMLNS = " ".join(f'xmlns:{prefix}="{uri}"' for prefix, uri in DAV_NAMESPACES.items())
CREATE_COLLECTION = f"""<c:mkcalendar {XMLNS}><d:set><d:prop>
<d:displayname>%s</d:displayname>
<c:supported-calendar-component-set><c:comp name="%s"/></c:supported-calendar-component-set>
</d:prop></d:set></c:mkcalendar>"""
READ_SHARES = f"<d:propfind {XMLNS}><d:prop><oc:invite/></d:prop></d:propfind>"
SHAREE_PREFIX = "principal:principals/users/"
# Nextcloud answers 400 to a share request with more changes than this.
MAX_SHARE_CHANGES = 10


def family_dav(collection, secret, method, body):
    credentials = base64.b64encode(f"{FAMILY_NEXTCLOUD_ACCOUNT}:{secret}".encode()).decode()
    headers = [f"Authorization: Basic {credentials}", "Content-Type: application/xml", "Depth: 0"]
    return docker_curl_status(method, collection.url, headers, body)


def read_family_shares(collection, secret):
    """Nextcloud's status, and who the collection is shared with: {account:
    whether they can write}."""
    status, payload = family_dav(collection, secret, "PROPFIND", READ_SHARES)
    if status != 207:
        return status, {}
    return status, {
        user.findtext("d:href", "", DAV_NAMESPACES).removeprefix(SHAREE_PREFIX): (
            user.find("oc:access/oc:read-write", DAV_NAMESPACES) is not None
        )
        for user in ElementTree.fromstring(payload).iterfind(".//oc:invite/oc:user", DAV_NAMESPACES)
    }


def writers(shares):
    """Lowercased, to compare with LLDAP's spelling of an email."""
    return {account.lower() for account, can_write in shares.items() if can_write}


def share_requests(add, remove):
    def href(account):
        return f"<d:href>{SHAREE_PREFIX}{escape(account)}</d:href>"

    changes = [f"<oc:set>{href(account)}<oc:read-write/></oc:set>" for account in add]
    changes += [f"<oc:remove>{href(account)}</oc:remove>" for account in remove]
    return [
        f"<oc:share {XMLNS}>{''.join(changes[start : start + MAX_SHARE_CHANGES])}</oc:share>"
        for start in range(0, len(changes), MAX_SHARE_CHANGES)
    ]


def ensure_family_collections(people):
    """The family room's calendar and, for Yuvomi's tasks, a list of them."""
    if not people or not family_room_state().get("room_id"):
        return
    token_dir = assistant_secret_dir("nextcloud")
    if token_dir is None:
        log_debug("This run cannot read the family assistant's app password; leaving what it shares as it is")
        return
    if not has_secret_file(token_dir / FAMILY_AGENT):
        if occ("user:info", FAMILY_NEXTCLOUD_ACCOUNT).returncode != 0 and not create_family_account():
            return
        store_app_password(FAMILY_AGENT, FAMILY_NEXTCLOUD_ACCOUNT)
    secret = read_stripped(token_dir / FAMILY_AGENT)
    if not secret:
        return
    # Whoever has an app password has an account to share with.
    known = [person for person in people if person["email"] and has_secret_file(token_dir / person["agent"])]
    accounts = [person["email"] for person in known]
    # None when the household is lost: nobody is taken to have left it.
    emails = None if is_lost_list(people) else {person["email"].lower() for person in people}
    share_collection(FAMILY_CALENDAR, secret, accounts, emails)
    share_collection(FAMILY_TASKS, secret, accounts, emails, create=pilib.service_enabled("yuvomi"))


def share_collection(collection, secret, accounts, emails, create=True):
    """Read-write with the household only: someone who leaves it keeps their
    Nextcloud account."""
    name = f"'{collection.name}'"
    status, shares = read_family_shares(collection, secret)
    if status == 404 and not create:
        return
    if status == 404:
        # Nextcloud adds a "Personal" calendar to an account with none once the
        # room's agent asks for its default, and would prefer that one. Set
        # first, so that a failure is retried along with the creation.
        if collection is FAMILY_CALENDAR:
            default = occ("user:setting", FAMILY_NEXTCLOUD_ACCOUNT, "dav", "defaultCalendar", collection.uri)
            if default.returncode != 0:
                fail(f"could not make {name} the family room's default calendar")
                return
        body = CREATE_COLLECTION % (collection.name, collection.component)
        status, _ = family_dav(collection, secret, "MKCALENDAR", body)
        if status != 201:
            fail(f"Nextcloud answered {status} creating {name}")
            return
        log(f"Created {name} in Nextcloud")
        status, shares = read_family_shares(collection, secret)
    if status != 207:
        hint = "; see docs/AI.md (The Family calendar) for a new app password" if status == 401 else ""
        fail(f"Nextcloud answered {status} reading {name}{hint}")
        return

    can_write = writers(shares)
    add = [account for account in accounts if account.lower() not in can_write]
    remove = [account for account in shares if emails is not None and account.lower() not in emails]
    if not add and not remove:
        return
    for body in share_requests(add, remove):
        status, _ = family_dav(collection, secret, "POST", body)
        if status != 200:
            fail(f"Nextcloud answered {status} sharing {name}")
            return
    # Nextcloud answers 200 and skips an account it does not know.
    shared = writers(read_family_shares(collection, secret)[1])
    for account in add:
        if account.lower() in shared:
            log(f"Shared {name} with {account}")
        else:
            log_warn(f"Nextcloud did not share {name} with {account}")
    for account in remove:
        log(f"Stopped sharing {name} with {account}")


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
    password = assistant_matrix_password()
    restart = ensure_bot_account(server_name, password)
    restart = sync_from_lldap() or restart
    delete_departed_secrets(assistant_people())
    restart = ensure_family_room(server_name, password, assistant_people()) or restart
    restart = runs_stale_config() or restart
    # After the steps above, which re-render the config it is read from.
    scope = memory_scope()
    reindex = memory_scope_changed(scope)
    # Before anything that can die: the next run finds people.json, admins.json
    # and the family room already current, and would never ask for this restart again.
    if restart or reindex:
        restart_gateway(scope if reindex else None)
        restart = True
    ensure_household_rules()
    people = assistant_people()
    # The selection too: a `make disable nextcloud` runs this while it is still up.
    if pilib.service_enabled("nextcloud") and pilib.container_is_running(NEXTCLOUD):
        ensure_nextcloud_app_passwords(people)
        ensure_family_collections(people)
    if not ensure_assistant_rooms(server_name, people)[1]:
        fail("a message to a person may not reach their conversation with the assistant")
    if not restart:
        # Needs the device logged in, which a restart just undid; the next
        # start does it instead.
        ensure_room_key_backup()
    if FAILURES:
        die("the assistant is only partly set up; the next start retries")


if __name__ == "__main__":
    main()
