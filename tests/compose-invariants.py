"""Invariants the compose files must hold, checked against the rendered config.

Reads `docker compose config --format json` on stdin and prints one line per
finding, prefixed by category, for tests/compose-test.sh to assert on.

`docker compose config` inlines the contents of every `env_file:` - ntfy's
passwords and API tokens among them - so its output is a secret. project()
below reduces each service to the handful of fields the invariants need,
before anything else looks at it: what is not kept cannot be printed by a
failure message, now or after someone adds a check here. The caller also
passes --no-interpolate, which keeps ${PASSWORD} and the homepage widget keys
literal, and pipes straight into this script so the raw render never lands in
a shell variable.
"""

import difflib
import fnmatch
import importlib.util
import itertools
import json
import os
import re
import subprocess
import sys
from pathlib import Path, PurePosixPath

from testlib import AUTHELIA_TEMPLATE, OPEN_PATHS, OPEN_TO_ANY_ACCOUNT, authelia_access, authelia_clients, labels_of

# The pre-start step itself, so BIND judges a render by the rules that apply it.
SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))
_bind_sources_spec = importlib.util.spec_from_file_location("bind_sources", SCRIPTS_DIR / "bind-sources.py")
BIND_SOURCES = importlib.util.module_from_spec(_bind_sources_spec)
_bind_sources_spec.loader.exec_module(BIND_SOURCES)

# --- deliberate exceptions, each with the reason it is not a bug -------------

# depends_on: service_healthy targets whose healthcheck is baked into the image
# instead of compose.yaml. Compose honours those, but the file itself says
# nothing, which is exactly how a *missing* healthcheck stays invisible - so
# each one is named here rather than skipped by a rule.
IMAGE_HEALTHCHECK = {
    # docker image inspect altran1502/immich-server
    #   -> {"Test": ["CMD-SHELL", "immich-healthcheck"]}
    "immich-server": "the image ships HEALTHCHECK immich-healthcheck",
}

# Traefik entrypoints that are not published to the LAN. A router there needs no
# middleware: `internalapi` serves api@internal on :8080 to Homepage's widget.
INTERNAL_ENTRYPOINTS = {"traefik"}

# Talks to postgres without owning a role: backrest is the backup client, it
# reads each database through that service's own role.
NO_PG_ROLE = {"backrest"}

# Services allowed to run with swap disabled, i.e. memswap_limit equal to
# mem_limit. Nothing needs it today: with no swap, every spike over the limit
# has to be resolved by reclaim inside the cgroup, which is how qbittorrent
# collected 98842 memory.max events. Named here rather than skipped by a rule,
# because the key reads as a limit and behaves as an off switch.
NO_SWAP = set()

# Where the compose service name and the postgres role name differ.
PG_ROLE_ALIAS = {"immich-server": "immich"}

# Where the compose service name and Authelia's client_id differ.
OIDC_CLIENT_SERVICE = {"immich": "immich-server"}

# Services released together: the skew is an API mismatch at runtime, which a
# start and a health check do not show.
SIBLINGS = {
    "immich-machine-learning": "immich-server",
    "n8n-runners": "n8n",
}

# Networks allowed an IPv6 subnet, and the reason each one is safe to have.
# Everything else stays IPv4-only: an IPv6 address on a shared segment reaches
# gluetun, whose network namespace qbittorrent and kapowarr share, and
# their traffic would then leave outside the VPN tunnel on the residential
# address. Named here rather than skipped by a rule, because the file reads as
# an ordinary subnet either way.
IPV6_NETWORKS = {
    "ingress6": "traefik alone, and the IPv6 ingress",
    "egress_ddns": "ddns-updater alone, which has to observe its own public v6 address",
}

# Bind sources that look like a file a hook renders (a /run/secrets/ target, an
# extension) but are directories, by service and target, and why.
BIND_DIRECTORIES = {
    ("postgres", "/run/secrets/postgres"): "postgres-pre-start.sh writes one password file per role in it",
    ("paperless", "/run/secrets/paperless"): "paperless-pre-start.py writes the files its *_FILE variables read",
}

# Data in no backup plan, by named volume or by path under DATA_LOCATION (a
# pattern, which takes in what lies below), and why a restore does without it.
# docs/BACKUP.md tells the operator: "Not backed up at all".
NOT_BACKED_UP = {
    "audiobookshelf/metadata": "caches, logs and its own backups: Backrest takes the covers in items/",
    "backrest/data": "Backrest's own history of its runs",
    "beszel_agent_data": "the agent's identity: the hub takes a new one, as a new system",
    "comics": "a media library",
    "ddns_data": "the last address published",
    "dockhand_data": "dockhand-oidc-bootstrap.py sets sign-in and ntfy again: what was added in its UI is lost",
    "download": "downloads and media libraries",
    "element": "rendered by element-pre-start.sh",
    "gluetun": "the list of VPN servers, which it downloads",
    "grafana_data": "provisioned from config/grafana",
    "headplane-secrets": "a cookie key: a new one costs a sign-in",
    "immich_model_cache": "models it downloads",
    "immich_server_cache": "data it downloads",
    "kapowarr/downloads": "downloads in progress",
    "llama_models": "a model llama-cpp-pre-start.sh downloads",
    "lldap-secrets": "its database's URL, rendered by a hook",
    "manga": "a media library",
    "nextcloud_html": "the image's code, and apps from Nextcloud's store",
    "ntfy_cache": "the last hours' notifications",
    "paperless-secrets": "rendered by a hook, with a signing key: a new one costs a sign-in",
    "postgres[0-9]*": "db-backup.sh's dumps replace the live cluster",
    "prometheus_data": "metrics, expendable",
    "redis": "the password, which redis-pre-start.sh writes again",
    "redis_data": "caches, sessions and queues",
    "searxng_cache": "a cache",
    "searxng_config": "an empty volume the image declares",
    "stremthru_data": "a public hash list it downloads",
    "tuwunel-secrets": "a registration secret tuwunel-pre-start.sh writes again",
    "tuwunel_data": "the live database: Tuwunel's own backup replaces it",
    "vaultwarden-secrets": "rendered by a hook: /admin takes a new token",
}

# Services that mount the Docker socket itself, and why socket-proxy cannot
# stand in. The socket is root on the host whatever its :ro says; a service
# that only lists containers and follows events joins docker_api instead.
DOCKER_SOCKET = {
    "socket-proxy": "it is the filter the others read through",
    "dockhand": "it manages containers: start, stop, recreate, exec",
    "headplane": "it restarts headscale after a config change, a POST",
    "beszel-agent": "network_mode: host keeps it off docker_api",
    "system-tools": "it reads container logs, which socket-proxy would then serve to every docker_api member",
}
DOCKER_SOCKET_PATHS = {"/var/run/docker.sock", "/run/docker.sock"}

# Services that run without no-new-privileges, and what they need to gain.
GAINS_PRIVILEGES = {
    "pihole": "pihole-FTL gets SYS_NICE, for its priority, from the capabilities start.sh puts on its binary",
}


def exposes_docker_socket(source):
    """The socket itself, or a directory above it: a bind of / or /run reaches it too."""
    prefix = source.rstrip("/") + "/"
    return any(path == source or path.startswith(prefix) for path in DOCKER_SOCKET_PATHS)


# Floors, not just non-empty checks: a profile list that half-breaks still
# renders *something*, and every assertion below would pass having inspected
# four services. Raise these when the stack grows well past them, and never
# lower one to make a failure go away.
MIN_SERVICES = 38
MIN_ROUTERS = 28
MIN_HEALTH_DEPS = 18
MIN_MEM_RESERVATIONS = 12

# The basename pattern Dependabot's docker-compose fetcher matches, copied from
# dependabot-core docker/lib/dependabot/docker_compose/file_fetcher.rb. Ruby's
# atomic group (?>...) has no Python spelling and changes nothing here, so a
# plain group stands in for it. The match is unanchored there too, hence search.
DEPENDABOT_COMPOSE_NAME = re.compile(r"(docker-)?compose(-[\w]+)?(\.[\w-]+)?\.ya?ml", re.I)

# Where a compose file may live. The fetcher lists one directory and does not
# descend, so each of these has to be named in .github/dependabot.yml on its own.
COMPOSE_DIRS = ("", "compose")

# The sibling pattern for the `docker` ecosystem, from
# dependabot-core docker/lib/dependabot/docker/file_fetcher.rb. Unanchored and
# matched against the basename, so Dockerfile.dev and my.containerfile count.
DEPENDABOT_DOCKERFILE_NAME = re.compile(r"dockerfile|containerfile", re.I)

# The registries this stack pulls from that a Dependabot update job reaches with
# no `registries:` entry, as its job log shows. Its proxy answers any other host
# with a 403 ("egress not allowlisted"), and the image is never bumped.
DEPENDABOT_DEFAULT_REGISTRIES = {"docker.io", "ghcr.io", "lscr.io"}

# Pruned when walking for Dockerfiles: .git is enormous and `data` is the
# gitignored DATA_LOCATION default, neither of which can hold a build context.
SKIP_DIRS = {".git", "data", "node_modules", "__pycache__"}

# The words a run-hooks.sh gate may carry besides profiles and rotate-secret.sh's
# targets. Its header says when each runs.
HOOK_MARKS = {"@enable", "@change", "@tailnet", "@people"}

# How a hook's source names what a mark stands for: LLDAP's people, or the
# credential of a rotate-secret.sh target. None: only the hooks of the service it
# belongs to read it.
MARKED_READS = {
    "people": r"\b(?:lldap_graphql|assistant_people)\(",
    "backrest-auth": r"BACKREST_AUTH_PASSWORD",
    "beszel-token": None,
    "n8n-runner": None,
    "restic-s3": None,
    "restic-usb": None,
    "vaultwarden": None,
    "ntfy": r"NTFY_\w+_(?:PASSWORD|TOKEN)\b",
    "postgres-roles": r"postgres_role_password_dir|render_postgres_url|postgres-secrets",
    "qbittorrent": r"QBITTORRENT_PASSWORD",
    "redis-auth": r"redis[_-]password",
    "s3-keys": r"S3_SECRET_ACCESS_KEY",
}

# Hooks that read one without its mark, by (script, mark).
UNMARKED_READERS = {
    ("backrest-pre-start.sh", "s3-keys"): "the target patches config.json itself",
    ("openclaw-pre-start.py", "people"): "openclaw-bootstrap.py runs it when they change",
    ("postgres-bootstrap.sh", "postgres-roles"): "the target alters the roles itself",
}

# How a hook's source asks whether services are enabled, in sh or in Python.
ASKS_ENABLED = re.compile(r"\bservice_(?:enabled|selected)(?:\(\"|\s+)([a-z0-9][a-z0-9,-]*)")

# How it asks whether a container runs: by its name, or by a constant holding it.
ASKS_RUNNING = re.compile(r"\bcontainer_is_running[(\s]\s*[\"']?\$?\{?([\w-]+)")
CONTAINER_CONSTANT = re.compile(r"^\s*([A-Z_]+) ?=.*?\b(pi-[a-z0-9-]+)", re.M)

# Hooks that ask whether a service is enabled without their own service's
# pi-pcloud.reconfigure-on label naming it, by (script, service).
UNLABELLED_READERS = {
    ("immich-server-bootstrap.py", "openclaw"): "a daily timer runs it too",
    ("paperless-bootstrap.py", "openclaw"): "a daily timer runs it too",
    ("yuvomi-bootstrap.py", "openclaw"): "it connects the assistant once, at Yuvomi's first start",
}

def yaml_files(base):
    """Every YAML file directly in one directory, both spellings of the suffix.

    `.yml` is included because the fetcher's own pattern ends in `\\.ya?ml`: a
    compose/foo.yml would otherwise be a file no check here ever opens, which
    is the blind spot rather than the fix for it.
    """
    return sorted([*base.glob("*.yaml"), *base.glob("*.yml")])


def bytes_of(value):
    """A compose size - already an int, or a string like "1536m" or "6g"."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return int(value)
    match = re.fullmatch(r"\s*([0-9]*\.?[0-9]+)\s*([kmg]?b?)\s*", str(value).lower())
    if not match:
        return None
    scale = {"": 1, "b": 1, "k": 1024, "kb": 1024,
             "m": 1024 ** 2, "mb": 1024 ** 2, "g": 1024 ** 3, "gb": 1024 ** 3}
    return int(float(match.group(1)) * scale[match.group(2)])


def seconds_of(value):
    """A compose duration - "300s", "5m", or the render's "5m0s" - in seconds."""
    parts = re.findall(r"([0-9]*\.?[0-9]+)(h|ms|m|s)", str(value))
    if not parts or "".join(n + u for n, u in parts) != str(value).strip():
        return None
    scale = {"h": 3600, "m": 60, "s": 1, "ms": 0.001}
    return sum(float(n) * scale[u] for n, u in parts)


def boot_window(repo_dir):
    """compose.yaml's x-healthcheck-start-period, the start window every probe gets."""
    text = Path(repo_dir, "compose.yaml").read_text()
    match = re.search(r"^x-healthcheck-start-period:\s*&\S+\s+(\S+)\s*$", text, re.M)
    return seconds_of(match.group(1)) if match else None


def bind_sources(service):
    """The host paths a service bind-mounts. Paths only, never a value."""
    found = set()
    for volume in service.get("volumes") or []:
        if isinstance(volume, dict):
            if volume.get("type") == "bind":
                found.add(volume.get("source"))
        elif isinstance(volume, str):
            # The short `source:target[:mode]` spelling, which compose normally
            # expands - kept for a render that did not.
            found.add(volume.split(":", 1)[0])
    return {str(path) for path in found if path}


def bind_targets(service):
    """Where each bind lands in the container, and whether it is read-only."""
    return {
        volume["target"]: bool(volume.get("read_only"))
        for volume in service.get("volumes") or []
        if isinstance(volume, dict) and volume.get("type") == "bind" and volume.get("target")
    }


def sql_backup_dirs(service):
    """The *_SQL_BACKUP_DIR variables a service sets: paths, and no other
    variable is read."""
    environment = service.get("environment") or {}
    if isinstance(environment, list):
        environment = dict(item.split("=", 1) for item in environment if "=" in item)
    return {
        key: value
        for key, value in environment.items()
        if key.endswith("_SQL_BACKUP_DIR") and isinstance(value, str)
    }


def project(service):
    """Everything the invariants need, and deliberately nothing else.

    An allowlist rather than a blocklist: a compose release that adds another
    field carrying a credential is safe here by default. healthcheck collapses
    to whether it names a test, the one thing ever asked about: a block that
    only sets timers runs the image's probe, if the image has one. Labels keep
    the traefik keys and a homepage tile's text only - homepage's other labels
    carry widget API keys. `deploy` keeps its key names and not their values, so
    a finding can say which subsection is there without echoing anything from it.
    """
    healthcheck = service.get("healthcheck") or {}
    probed = bool(healthcheck) and not healthcheck.get("disable")
    return {
        "deploy_keys": sorted((service.get("deploy") or {}).keys()),
        "ports": [port for port in (service.get("ports") or []) if isinstance(port, dict)],
        "mem_limit": bytes_of(service.get("mem_limit")),
        "mem_reservation": bytes_of(service.get("mem_reservation")),
        "memswap_limit": bytes_of(service.get("memswap_limit")),
        "image": service.get("image"),
        "container_name": service.get("container_name"),
        "has_build": bool(service.get("build")),
        "no_new_privileges": "no-new-privileges:true" in (service.get("security_opt") or []),
        "skips_update_check": labels_of(service).get("dockhand.update") == "false",
        "has_healthcheck": bool(healthcheck.get("test")),
        # A duration, never a credential. None when nothing is probed.
        "start_period": healthcheck.get("start_period", "0s") if probed else None,
        # Paths, never values - see bind_sources.
        "bind_sources": sorted(bind_sources(service)),
        "bind_targets": bind_targets(service),
        "sql_backup_dirs": sql_backup_dirs(service),
        "depends_on": {
            target: spec.get("condition")
            for target, spec in (service.get("depends_on") or {}).items()
        },
        "labels": {
            key: value
            for key, value in labels_of(service).items()
            if key.startswith("traefik.")
        },
        "homepage_label_keys": sorted(key for key in labels_of(service) if key.startswith("homepage.")),
        # The text a tile shows, none of its widget's settings.
        "homepage_tile": {
            key: labels_of(service).get(f"homepage.{key}") for key in ("group", "name", "icon", "description")
        },
        "reconfigure_on": (labels_of(service).get("pi-pcloud.reconfigure-on") or "").split(),
        # Names, never values: what the systemd gates are checked against.
        "profiles": sorted(service.get("profiles") or []),
        "static_addresses": {
            network: [spec[key] for key in ("ipv4_address", "ipv6_address") if key in (spec or {})]
            for network, spec in (service.get("networks") or {}).items()
        },
        "aliases": {
            network: (spec or {}).get("aliases") or []
            for network, spec in (service.get("networks") or {}).items()
        },
        "named_volumes": {
            volume["source"]: volume.get("target", "")
            for volume in service.get("volumes") or []
            if isinstance(volume, dict) and volume.get("type") == "volume" and volume.get("source")
        },
        # The render spells every entry `name=address`.
        "extra_hosts": [entry.split("=", 1) for entry in service.get("extra_hosts") or []],
        # What scripts/bind-sources.py reads, in the render's shape: bind paths
        # and modes, and the uid:gid a service declares - no other variable.
        "bind_spec": {
            "user": service.get("user"),
            "environment": {
                key: value for key, value in (service.get("environment") or {}).items() if key in ("PUID", "PGID")
            },
            "volumes": [
                {key: volume[key] for key in ("type", "source", "target", "read_only", "bind") if key in volume}
                for volume in service.get("volumes") or []
                if isinstance(volume, dict) and volume.get("type") == "bind"
            ],
        },
    }


def uses(spec, middleware):
    return f"{middleware}@docker" in [m.strip() for m in spec.get("middlewares", "").split(",")]


def uses_forward_auth(spec):
    return uses(spec, "authelia")


def openclaw_proxy_address(repo_dir):
    """The Traefik address OpenClaw's gateway believes identity headers from,
    or None when the pre-start does not name one."""
    path = Path(repo_dir, "scripts/openclaw-pre-start.py")
    if not path.is_file():
        return None
    match = re.search(r'^TRAEFIK_IP = "([0-9.]+)"', path.read_text(), re.M)
    return match.group(1) if match else None


def routers_of(services):
    routers = {}
    for name, service in services.items():
        for key, value in service["labels"].items():
            match = re.match(r"traefik\.http\.routers\.([^.]+)\.(.+)", key)
            if match:
                router = routers.setdefault(match.group(1), {"_service": name})
                router[match.group(2)] = value
    return routers


def anchor_nodes(text):
    """The top-level `x-*:` nodes of a compose file, comments stripped.

    Textual on purpose: two blocks that render the same mapping but spell it
    differently are still a copy someone will have to reconcile by hand, and
    this is the check that says so.
    """
    nodes = {}
    name = None
    for line in text.split("\n"):
        if re.match(r"^x-[A-Za-z0-9_.-]+:", line):
            name = line.split(":", 1)[0]
            nodes[name] = [line.strip()]
            continue
        if name is None:
            continue
        if line.startswith("  "):
            stripped = line.strip()
            if stripped and not stripped.startswith("#"):
                nodes[name].append(stripped)
            continue
        name = None
    return {key: tuple(value) for key, value in nodes.items()}


def include_entries(text):
    """The `include:` list of a compose file, one dedented entry per element.

    Comment lines are dropped rather than folded into the entry they sit in, so
    that no check downstream has to reason about whether what it matched was
    commented out.
    """
    block = []
    inside = False
    for line in text.split("\n"):
        if re.match(r"^include:\s*$", line):
            inside = True
            continue
        if inside and line.lstrip().startswith("#"):
            continue
        if inside and line and not line.startswith((" ", "\t")):
            break
        if inside:
            block.append(line)
    entries = re.split(r"^[ \t]*-[ \t]+", "\n".join(block), flags=re.M)[1:]
    return [re.sub(r"^[ \t]+", "", entry, flags=re.M).strip() for entry in entries if entry.strip()]


def layout_drift(repo_dir):
    """compose.yaml includes every domain file, and every copied anchor matches.

    YAML anchors are file-scoped and `include:` parses each file on its own, so
    the tier definitions cannot be shared - each compose/*.yaml carries a copy.
    compose.yaml holds the canonical one and starts no service of its own; this
    is what keeps the copies from drifting apart silently.
    """
    root_path = Path(repo_dir, "compose.yaml")
    root = root_path.read_text()
    messages = []

    if re.search(r"^services:", root, re.M):
        messages.append("compose.yaml declares services of its own; they belong in compose/compose-<domain>.yaml")

    # Entry by entry, not two totals: a count check passes just as happily on an
    # include carrying both keys twice beside one carrying neither.
    # The compose- prefix is matched here, not merely described: it is what
    # makes the file one Dependabot's fetcher opens, and this is the check that
    # owns what compose.yaml may include. dependabot_blind_spots below catches
    # the same rename from the other side, by the image pins it hides.
    included = set()
    for entry in include_entries(root):
        name = re.search(r"^path:\s*\./compose/(compose-[A-Za-z0-9_-]+\.ya?ml)\s*$", entry, re.M)
        if not name:
            messages.append(f"an include names no ./compose/compose-<domain>.yaml path: {entry.splitlines()[0]}")
            continue
        name = name.group(1)
        included.add(name)
        # Without it, compose resolves that file's ./config and ./data binds
        # against compose/ - paths that do not exist.
        if not re.search(r"^project_directory:\s*\.\s*$", entry, re.M):
            messages.append(f"compose/{name} is included without `project_directory: .`, so its bind paths move")
        # Without it, the include reads <project_directory>/.env on its own,
        # whatever --env-file said: see the note in compose.yaml.
        if not re.search(r"^env_file:\s*/dev/null\s*$", entry, re.M):
            messages.append(
                f"compose/{name} is included without `env_file: /dev/null`, so it reads the real .env"
            )

    present = {path.name for path in yaml_files(Path(repo_dir, "compose"))}
    for name in sorted(present - included):
        messages.append(f"compose/{name} exists but compose.yaml never includes it, so nothing it declares runs")
    for name in sorted(included - present):
        messages.append(f"compose.yaml includes compose/{name}, which does not exist")

    canonical = anchor_nodes(root)
    if not canonical:
        messages.append("compose.yaml defines no x- anchors, so nothing here checks the copies")
    for name in sorted(present & included):
        copy = anchor_nodes(Path(repo_dir, "compose", name).read_text())
        for key, body in sorted(canonical.items()):
            if key not in copy:
                messages.append(f"compose/{name} is missing {key}, which compose.yaml defines")
            elif copy[key] != body:
                messages.append(f"compose/{name}'s {key} no longer matches compose.yaml's")

    # services.sh writes a full selection as "all" and changed-services.sh maps
    # files against the `all` render, so a profile list without it is a service
    # neither can see. Read from the files: the `all` render cannot show it.
    # Flow style only, since services.sh names, for completion, reads the list off
    # the `profiles:` line itself.
    for name in sorted(present):
        text = Path(repo_dir, "compose", name).read_text()
        for match in re.finditer(r"^[ \t]+profiles:(.*)$", text, re.M):
            flow = re.fullmatch(r"[ \t]*\[([^\]]*)\][ \t]*(#.*)?", match.group(1))
            if flow is None:
                messages.append(f"compose/{name} has a profiles list that is not on one line: {match.group(0).strip()}")
                continue
            profiles = [item.strip().strip("\"'") for item in flow.group(1).split(",")]
            if "all" not in profiles:
                messages.append(f"compose/{name} has a profiles list without \"all\": {match.group(0).strip()}")
    return messages


def dependabot_blind_spots(repo_dir):
    """Every image pin sits in a file Dependabot's fetcher will actually open.

    It matches basenames against one regex, lists a single directory without
    descending, and does not follow compose `include:`. So a domain file called
    core.yaml is invisible to it, and so is a compose/ that no `directories:`
    entry names - either way the daily image-bump PRs simply stop arriving, with
    nothing anywhere reporting that they have. The same silence follows an image
    whose registry the update job is not allowed to reach.
    """
    messages = []
    needed = set()
    pins = []
    for directory in COMPOSE_DIRS:
        for path in yaml_files(Path(repo_dir, directory)):
            text = path.read_text()
            # A compose file, not merely a YAML one carrying an `image:` key:
            # .hadolint.yaml sits in the root too, and telling someone to rename
            # a manifest Dependabot was never going to fetch is wrong advice.
            if not re.search(r"^services:", text, re.M):
                continue
            if not re.search(r"^\s+image:\s*\S", text, re.M):
                continue
            where = f"{directory}/{path.name}" if directory else path.name
            if not DEPENDABOT_COMPOSE_NAME.search(path.name):
                messages.append(
                    f"{where} pins images under a name Dependabot never fetches; "
                    f"call it compose-{path.name}"
                )
                continue
            needed.add("/" + directory)
            pins += [(where, image) for image in re.findall(r'^\s+image:\s*"?([^"\s#]+)', text, re.M)]

    config_path = Path(repo_dir, ".github/dependabot.yml")
    if not config_path.exists():
        return messages
    config = config_path.read_text()

    reachable = DEPENDABOT_DEFAULT_REGISTRIES | dependabot_registry_hosts(config, "docker-compose")
    for where, image in pins:
        host = registry_of(image)
        if host not in reachable:
            messages.append(
                f"{where} pins {image} from {host}, which the docker-compose update job cannot "
                f"reach: declare it under registries: in .github/dependabot.yml and list it on "
                f"that update, or nothing ever bumps the image"
            )

    for name, keys in sorted(dependabot_registries(config).items()):
        missing = [k for k in ("username", "password") if keys.get(k) is None]
        if keys.get("type") == "docker-registry" and missing:
            messages.append(
                f"registry {name} has no {' or '.join(missing)}: GitHub's validator then "
                f"ignores the whole dependabot.yml (empty values pull anonymously)"
            )

    compose_named = dependabot_directories(config, "docker-compose")
    for directory in sorted(d for d in needed if not covers(compose_named, d)):
        messages.append(
            f"images are pinned under {directory} but no docker-compose update names that "
            f"directory, so nothing bumps them"
        )

    # The same blind spot, one ecosystem over. `docker` reads a directory the
    # same way - one listing, no descent - so a Dockerfile whose directory is
    # not named has a base image nothing ever bumps. (That ecosystem also
    # fetches Kubernetes manifests; this repo has none, so they are not modelled
    # here and a first one would need this widened.)
    named = dependabot_directories(config, "docker")
    present = dockerfile_dirs(repo_dir)
    for directory in sorted(d for d in present if not covers(named, d)):
        messages.append(
            f"{directory} holds a Dockerfile but no docker update names that directory, "
            f"so its base image never bumps"
        )
    for entry in sorted(e for e in named if not any(covers({e}, d) for d in present)):
        messages.append(
            f"a docker update names {entry}, which holds no Dockerfile; Dependabot "
            f"errors on that entry instead of skipping it"
        )
    return messages


def as_directory(entry):
    """One `directories:` scalar, normalised for comparison.

    Dependabot accepts "/config/piper" and "/config/piper/" alike; comparing the
    literal scalars would fail the build twice over on the trailing slash - once
    for an uncovered Dockerfile and once for an entry naming nothing.
    """
    trimmed = entry.rstrip("/")
    return trimmed or "/"


def covers(named, directory):
    """Whether a set of `directories:` entries covers one directory.

    Entries may be globs (`/config/*`), which is exactly the edit someone makes
    to stop hand-maintaining five of them - a guard that rejected it would block
    the simplification it argues for.
    """
    return any(fnmatch.fnmatch(directory, entry) for entry in named)


def tracked_files(repo_dir):
    """Every path git tracks, or None when this is not a checkout.

    Dependabot reads the repository, not the working tree: a gitignored
    .venv-lint, a scratch Dockerfile.bak or a worktree checked out inside the
    tree are all invisible to it. The walk below is the fallback for the
    synthetic trees the tests build, which are not git repositories.
    """
    try:
        done = subprocess.run(
            ["git", "-C", str(repo_dir), "ls-files", "-z"],
            capture_output=True, text=True, check=True, timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return [path for path in done.stdout.split("\0") if path]


def dockerfile_dirs(repo_dir):
    """Every directory holding a file the `docker` fetcher would open.

    Nested repositories are pruned along with SKIP_DIRS: a git worktree checked
    out inside the tree (.claude/worktrees/* here) carries its own copy of every
    Dockerfile, and none of it exists in the repository Dependabot reads.
    """
    root = Path(repo_dir)
    found = set()

    tracked = tracked_files(root)
    if tracked is not None:
        for path in tracked:
            if not DEPENDABOT_DOCKERFILE_NAME.search(os.path.basename(path)):
                continue
            rel = os.path.dirname(path)
            found.add("/" + rel if rel else "/")
        return found

    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [
            d for d in dirnames
            if d not in SKIP_DIRS and not os.path.exists(os.path.join(dirpath, d, ".git"))
        ]
        if not any(DEPENDABOT_DOCKERFILE_NAME.search(name) for name in filenames):
            continue
        rel = Path(dirpath).relative_to(root).as_posix()
        found.add("/" if rel == "." else "/" + rel)
    return found


def update_blocks(config, ecosystem):
    """The text of each `updates:` entry for one `package-ecosystem`.

    Read loosely on purpose: indentation, key order and flow-vs-block style are
    all free in YAML, and a reformat that Dependabot reads identically must not
    come back as a finding. An entry is split on `- <key>:` because that is the
    one shape a nested sequence item here does not take - `directories:`,
    `registries:` and `labels:` hold bare scalars.
    """
    name = re.escape(ecosystem)
    blocks = re.split(r"^[ \t]*-[ \t]+(?=[A-Za-z_-]+:)", config, flags=re.M)[1:]
    # Anchored at both ends: unanchored, "docker" also matches the
    # "docker-compose" entry and each would inherit the other's directories.
    # The trailing `(\s+#.*)?` matters in a file where every other line is
    # annotated: without it `package-ecosystem: "docker"  # base images`
    # stops matching and every Dockerfile reads as uncovered.
    return [
        block for block in blocks
        if re.search(rf'^\s*package-ecosystem:\s*"?{name}"?\s*(#.*)?$', block, re.M)
    ]


def listed(block, key):
    """The scalars of one sequence key in an update entry, flow or block style."""
    items = []
    for inline in re.findall(rf"^\s*{key}:\s*\[([^\]]*)\]\s*$", block, re.M):
        items += [item.strip().strip("\"'") for item in inline.split(",") if item.strip()]
    listing = False
    for line in block.split("\n"):
        if re.match(rf"^\s*{key}:\s*$", line):
            listing = True
            continue
        if not listing:
            continue
        item = re.match(r'^\s*-\s*"?([^"\s]+)"?\s*$', line)
        if item:
            items.append(item.group(1))
        elif line.strip() and not line.lstrip().startswith("#"):
            listing = False
    return items


def dependabot_directories(config, ecosystem):
    """The directories one `package-ecosystem` update covers."""
    covered = set()
    for block in update_blocks(config, ecosystem):
        covered.update(
            as_directory(d) for d in re.findall(r'^\s*directory:\s*"?([^"\s]+)"?\s*$', block, re.M)
        )
        covered.update(as_directory(d) for d in listed(block, "directories"))
    return covered


def dependabot_registries(config):
    """The top-level `registries:` entries, each a map of its keys to their scalars.

    A key with no value maps to None: YAML reads it as null, not as "".
    """
    registries = {}
    top = re.search(r"^registries:[ \t]*\n((?:[ \t]+.*\n|[ \t]*\n|#.*\n)*)", config, re.M)
    keys = None
    entry_indent = None
    for line in (top.group(1) if top else "").split("\n"):
        item = re.match(
            r"""^([ \t]+)([A-Za-z0-9_-]+):(?:[ \t]+("[^"]*"|'[^']*'|[^\s#].*?))?(?:[ \t]+#.*)?[ \t]*$""", line
        )
        if not item:
            continue
        indent, key, value = item.group(1), item.group(2), item.group(3)
        # Entries sit at the block's first indentation, whatever its width:
        # `username:` with no value would otherwise read as a registry name.
        entry_indent = entry_indent or indent
        if indent == entry_indent:
            keys = registries.setdefault(key, {})
        elif keys is not None:
            keys[key] = None if value is None else value.strip("\"'")
    return registries


def dependabot_registry_hosts(config, ecosystem):
    """The hosts of the top-level `registries:` one ecosystem's update lists."""
    host_of = {
        name: re.sub(r"^[a-z]+://", "", keys["url"]).split("/", 1)[0]
        for name, keys in dependabot_registries(config).items() if keys.get("url")
    }
    names = {n for block in update_blocks(config, ecosystem) for n in listed(block, "registries")}
    if "*" in names:
        names = set(host_of)
    return {host_of[n] for n in names if n in host_of}


def registry_of(image):
    """The registry host an image reference pulls from: Docker Hub when it names none."""
    first, _, rest = image.partition("/")
    if rest and ("." in first or ":" in first or first == "localhost"):
        return first
    return "docker.io"


def postgres_roles(repo_dir, variable="SERVICES"):
    """A list from init-databases.sh: every role by default, or the ones that
    keep a password of their own (OWN_PASSWORD_SERVICES)."""
    source = Path(repo_dir, "config/postgres/init-databases.sh").read_text()
    match = re.search(rf'^{variable}="([^"]*)"', source, re.M)
    if not match:
        return None
    return set(match.group(1).split())


def widget_secret_files(repo_dir):
    """The placeholder list scripts/homepage-pre-start.sh guarantees."""
    try:
        source = Path(repo_dir, "scripts/homepage-pre-start.sh").read_text()
    except OSError:
        return None
    match = re.search(r"^WIDGET_SECRET_FILES='([^']+)'", source, re.M)
    if not match:
        return None
    return set(match.group(1).split())


def homepage_secret_vars(service):
    """The files HOMEPAGE_FILE_* variables make Homepage open on every render."""
    environment = service.get("environment") or {}
    values = environment.values() if isinstance(environment, dict) else environment
    names = set()
    for value in values:
        if not isinstance(value, str):
            continue
        match = re.fullmatch(r"(?:HOMEPAGE_FILE_[A-Z0-9_]+=)?/app/config/secrets/([A-Za-z0-9_.-]+)", value)
        if match:
            names.add(match.group(1))
    return names


def disabled_tile_gaps(repo_dir, services):
    """config/homepage/services.yaml against what the labels and the layout make it.

    Homepage nests and orders the groups by that file before settings.yaml, so a
    misplaced one moves the enabled services too.
    """
    tiles = {}
    for service in services.values():
        tile = service["homepage_tile"]
        if service["profiles"] and tile["name"]:
            tiles.setdefault(tile["group"], []).append(
                f"- {tile['name']} (disabled): {{icon: {tile['icon']}, "
                f"description: {json.dumps(tile['description'], ensure_ascii=False)}, "
                f"server: my-docker, container: {service['container_name']}}}")

    layout = Path(repo_dir, "config/homepage/settings.yaml").read_text().partition("\nlayout:\n")[2]
    groups = [(len(indent) // 2 - 1, name) for indent, name in re.findall(r"^( +)([^:#\n]+):$", layout, re.M)]
    expected = []
    for (depth, name), (next_depth, _) in zip(groups, [*groups[1:], (0, "")], strict=True):
        # A top-level group with none inside holds bookmarks, not services.
        if depth == next_depth == 0:
            continue
        entries = sorted(tiles.pop(name, []), key=str.casefold)
        expected.append(f"{'    ' * depth}- {name}:{'' if entries or next_depth > depth else ' []'}")
        expected += [f"{'    ' * (depth + 1)}{entry}" for entry in entries]
    for name in sorted(tiles):
        yield f"settings.yaml's layout has no group {name}"

    source = Path(repo_dir, "config/homepage/services.yaml").read_text().splitlines()
    actual = [line for line in source if not line.startswith(("#", "---"))]
    for line in difflib.ndiff(actual, expected):
        if line[0] in "+-":
            yield f"services.yaml: {line}"


def recreate_exceptions(repo_dir):
    """The lists scripts/changed-services.sh classifies an unowned path by.

    Read out of the script rather than restated here. This check exists to keep
    one naming convention true; a second copy of its exceptions would be a
    second thing to keep true, and the two would disagree the first time only
    one was updated - which is how the old hardcoded hook names in services.sh
    came to miss half the bootstraps.
    """
    try:
        source = Path(repo_dir, "scripts/changed-services.sh").read_text()
    except OSError:
        # The synthetic trees the tests build hold compose files and nothing
        # else; there is no convention to check there. Same shape as
        # tracked_files() returning None outside a checkout.
        return None
    names = ("HOST_CONFIG_DIRS", "ALWAYS_ALL_CONFIG_DIRS", "SHARED_START_PATH",
             "HOST_ONLY", "FIRST_INIT_CONFIG", "ALSO_RECREATE")
    found = {}
    for name in names:
        match = re.search(rf"^{name}='([^']*)'", source, re.M | re.S)
        found[name] = set(match.group(1).split()) if match else None
    return found


def recreate_mapping_gaps(repo_dir, services):
    """Every config/ tree and scripts/ file resolves to the services reading it.

    `compose up -d` compares a container's image and spec, never the contents of
    the files bind-mounted into it, so something has to name which services a
    changed file obliges `make update` to recreate. scripts/changed-services.sh
    answers with a naming convention already in the tree - config/<service>/ and
    scripts/<service>-*.sh - and with who binds what in the compose render.

    A path neither covers is answered with ALL, a full-stack
    restart: correct, and the cost the targeted recreate exists to avoid. So the
    gap is reported here instead of being paid on the host, once per update,
    forever.

    The render this is handed is `all`, i.e. every declared service. Should a
    profile ever hide one from CI, its config directory shows up below - a
    visible failure rather than a silent hole.
    """
    lists = recreate_exceptions(repo_dir)
    if lists is None:
        return []
    messages = []
    for name, value in sorted(lists.items()):
        if value is None:
            messages.append(f"scripts/changed-services.sh no longer defines {name}, "
                            "so nothing here reads its exceptions")
    if any(value is None for value in lists.values()):
        return messages

    # A name that stopped being a service is a recreate that silently stops
    # happening, and nothing on the host would say so.
    for entry in sorted(lists["ALSO_RECREATE"]):
        pair = entry.split(":")
        if len(pair) != 2:
            messages.append(f"ALSO_RECREATE entry {entry} is not a <service>:<service> pair")
            continue
        for name in pair:
            if name not in services:
                messages.append(f"ALSO_RECREATE names {name}, which is not a declared service")

    # changed-services.sh reads who binds what off the render, and answers ALL
    # to every change when no bind lands under config/: say so here rather than
    # on every update.
    config_root = f"{Path(repo_dir).resolve()}/config/"
    scripts_root = f"{Path(repo_dir).resolve()}/scripts/"
    sources = {source for service in services.values() for source in service.get("bind_sources") or []}
    bound_dirs = {source[len(config_root):].split("/")[0] for source in sources if source.startswith(config_root)}
    bound_scripts = {source[len(scripts_root):] for source in sources if source.startswith(scripts_root)}
    if not bound_dirs and sources:
        messages.append(
            f"no service binds anything under {config_root}, so changed-services.sh would answer "
            "ALL to every change; the render's paths are not relative to this repo_dir"
        )

    tracked = tracked_files(repo_dir)
    if tracked is None:
        return messages

    config_dirs = {path.split("/")[1] for path in tracked
                   if path.startswith("config/") and path.count("/") >= 2}
    for directory in sorted(config_dirs):
        if directory in services or directory in bound_dirs:
            continue
        if directory in lists["HOST_CONFIG_DIRS"] or directory in lists["ALWAYS_ALL_CONFIG_DIRS"]:
            continue
        messages.append(
            f"config/{directory} matches no service, so every change under it restarts the whole stack; "
            "rename it after the service that reads it, or add it to HOST_CONFIG_DIRS "
            "(applied without a container) or ALWAYS_ALL_CONFIG_DIRS (only a restart applies it) "
            "in scripts/changed-services.sh"
        )
    for name in ("HOST_CONFIG_DIRS", "ALWAYS_ALL_CONFIG_DIRS"):
        for directory in sorted(lists[name]):
            if directory not in config_dirs:
                messages.append(f"{name} names config/{directory}, which no longer exists")

    # FIRST_INIT_CONFIG is the one list that exempts a file rather than a
    # directory, so a rename leaves it pointing at nothing and silently stops
    # exempting anything - the failure direction here is an unneeded recreate,
    # but a stale entry is also how the next file to move loses its exemption.
    for relative in sorted(lists["FIRST_INIT_CONFIG"]):
        if f"config/{relative}" not in tracked:
            messages.append(f"FIRST_INIT_CONFIG names config/{relative}, which no longer exists")

    # The two shapes the convention has no name for at all, so neither the
    # checks above nor changed-services.sh's rules can classify them: they fall
    # to ALL forever, quietly, which is the cost this whole check exists to
    # avoid paying.
    for path in sorted(p for p in tracked
                       if p.startswith("config/") and p.count("/") == 1):
        messages.append(
            f"{path} sits straight under config/, which names no service, so every change to it "
            "restarts the whole stack; move it into config/<service>/"
        )
    for path in sorted(p for p in tracked
                       if p.startswith("scripts/") and p.count("/") > 1):
        messages.append(
            f"{path} is below scripts/, where the <service>- prefix is not read, so every change "
            "to it restarts the whole stack; keep it directly in scripts/"
        )

    # Top level only: a script in a subdirectory of scripts/ is not a hook the
    # boot path runs, and the convention says nothing about its name.
    scripts = {path[len("scripts/"):] for path in tracked
               if path.startswith("scripts/") and path.count("/") == 1}
    classified = lists["SHARED_START_PATH"] | lists["HOST_ONLY"]
    for script in sorted(scripts):
        if script_owner(script, services):
            continue
        if script in classified or script in bound_scripts:
            continue
        messages.append(
            f"scripts/{script} is prefixed by no service name and bound into none, so every change to "
            "it restarts the whole stack; rename it <service>-*, or classify it in SHARED_START_PATH / "
            "HOST_ONLY in scripts/changed-services.sh"
        )
    for script in sorted(classified):
        if script not in scripts:
            messages.append(f"scripts/changed-services.sh classifies {script}, which no longer exists")
    return messages


def rotation_targets(repo_dir):
    """rotate-secret.sh's targets, each with the hooks it runs by name."""
    source = Path(repo_dir, "scripts/rotate-secret.sh").read_text()
    targets = {}
    for target in re.findall(r"^  ([a-z][a-z0-9-]*)  ", source, re.M):
        body = re.search(rf"^rotate_{target.replace('-', '_')}\(\) \{{\n(.*?)^\}}", source, re.M | re.S)
        targets[target] = set(re.findall(r"run_script (\S+)", body.group(1))) if body else set()
    return targets


def hook_entries(repo_dir):
    """run-hooks.sh's entries, as (gate words, script)."""
    source = Path(repo_dir, "scripts/run-hooks.sh").read_text()
    entries = re.findall(r"^(?:([a-z0-9,@-]+):)?([a-z0-9-]+\.(?:sh|py))$", source, re.M)
    return [(gate.split(",") if gate else [], script) for gate, script in entries]


def hook_code(repo_dir, script):
    """A hook's source without its comment lines. A `.sh` entry may only wrap the
    `.py` of the same name, so both are read."""
    path = Path(repo_dir, "scripts", script)
    return "".join(
        re.sub(r"^\s*#.*$", "", source_file.read_text(), flags=re.M)
        for source_file in (path.with_suffix(".sh"), path.with_suffix(".py"))
        if source_file.is_file()
    )


def script_owner(script, services):
    """The service a script is named after, as changed-services.sh reads it: the
    longest prefix, None without one."""
    base = script.replace("_", "-")
    return max((name for name in services if base.startswith(f"{name}-")), key=len, default=None)


def redis_dependency_gaps(services):
    """A service handed the Redis password depends on redis, which is how
    `make rotate-secret TARGET=redis-auth` finds the services to recreate."""
    return [
        f"{name} binds the Redis password without depending on redis, so a rotation leaves it on the old one"
        for name, service in sorted(services.items())
        if name != "redis"
        and "redis" not in service["depends_on"]
        and any(re.search(r"/redis[_-]password$", source) for source in service["bind_sources"])
    ]


def mark_gaps(repo_dir, targets):
    """Every hook that reads a rotated credential, or LLDAP's people, carries the mark.

    Without it a rotation leaves that hook's copy on the old value, and
    `make people` leaves someone who left what that hook closes. Nothing says so.
    """
    messages = [
        f"rotate-secret.sh's {target} is not in MARKED_READS: say there how a hook names it"
        for target in sorted(targets.keys() - MARKED_READS.keys())
    ]
    for words, script in hook_entries(repo_dir):
        code = hook_code(repo_dir, script)
        for mark, pattern in MARKED_READS.items():
            if pattern is None or f"@{mark}" in words or script in targets.get(mark, ()):
                continue
            if re.search(pattern, code) and (script, mark) not in UNMARKED_READERS:
                messages.append(f"{script} reads what @{mark} is for: its run-hooks.sh gate must carry it")
    return messages


def optional_containers_asked_about(code, services):
    """The services a profile starts whose container a hook's source asks about."""
    constants = dict(CONTAINER_CONSTANT.findall(code))
    containers = {constants.get(name, name) for name in ASKS_RUNNING.findall(code)}
    return {
        name for name, service in services.items() if service["profiles"] and service["container_name"] in containers
    }


def reconfigure_gaps(repo_dir, services):
    """A hook that asks whether another service is enabled runs again when that
    one is enabled or disabled: its own service's pi-pcloud.reconfigure-on label
    names it, or its gate carries @change. Without either, the service keeps what
    the hook last wrote until the next full start. Asking the container alone is
    no answer: it is still up when a disable runs the hooks.
    """
    messages = [
        f"{name}'s pi-pcloud.reconfigure-on names {other}, which is not a service"
        for name, service in sorted(services.items())
        for other in service["reconfigure_on"]
        if other not in services
    ]
    for words, script in hook_entries(repo_dir):
        owner = script_owner(script, services)
        if owner is None or "@change" in words:
            continue
        code = hook_code(repo_dir, script)
        asked = {name for names in ASKS_ENABLED.findall(code) for name in names.split(",")}
        for other in sorted(asked - {owner, *services[owner]["reconfigure_on"]}):
            if (script, other) not in UNLABELLED_READERS:
                messages.append(
                    f"{script} asks whether {other} is enabled: {owner}'s pi-pcloud.reconfigure-on label must name it"
                )
        for other in sorted(optional_containers_asked_about(code, services) - asked - {owner}):
            messages.append(f"{script} asks whether {other}'s container runs without asking whether {other} is enabled")
    return messages


def gate_gaps(repo_dir, services, targets):
    """Every gate names each profile that starts its service, and only profiles.

    A gate is what a run-hooks.sh entry or a systemd ExecCondition checks
    COMPOSE_PROFILES against, and COMPOSE_PROFILES records what was asked for
    while compose starts more: tuwunel runs under openclaw too, n8n under
    n8n-runners. A gate naming one of those profiles skips its hook or unit on
    exactly the hosts where the other brought the service up, and a name no
    profile carries is a typo that skips it everywhere. A run-hooks.sh entry is
    for the service its script is named after (the longest prefix), a unit for
    the services its gate names; an unknown @ word drops a hook from every
    enable, change and rotation.
    """
    messages = []
    gates = []
    marks = HOOK_MARKS | {f"@{target}" for target in targets}
    for words, script in hook_entries(repo_dir):
        for mark in sorted({word for word in words if word.startswith("@")} - marks):
            messages.append(f"{script} gates on {mark}, which is not one of {', '.join(sorted(marks))}")
        profiles = [word for word in words if not word.startswith("@")]
        owner = script_owner(script, services)
        gates.append((script, profiles, [owner] if owner and profiles else []))
    for unit in sorted(Path(repo_dir, "config/systemd/system").glob("*.service")):
        for line in unit.read_text().splitlines():
            match = re.match(r"ExecCondition=.*run-if-enabled\.sh\s+(\S+)\s*$", line)
            if match:
                profiles = match.group(1).split(",")
                gates.append((unit.name, profiles, [name for name in profiles if name in services]))

    known = {profile for service in services.values() for profile in service["profiles"]}
    for where, profiles, owners in gates:
        for name in sorted(set(profiles) - known):
            messages.append(f"{where} gates on {name}, which no service's profiles name")
        for owner in owners:
            missing = set(services[owner]["profiles"]) - set(profiles) - {"all"}
            if missing:
                messages.append(
                    f"{where} gates on {','.join(profiles)}, but {', '.join(sorted(missing))} "
                    f"starts {owner} too: name every profile that starts it"
                )
    return messages


def sibling_skew(services):
    """Images released together carry the same tag."""
    messages = []
    for name, sibling in sorted(SIBLINGS.items()):
        if name not in services or sibling not in services:
            continue
        tag, wanted = (
            (services[service]["image"] or "").split("@", 1)[0].rpartition(":")[2] for service in (name, sibling)
        )
        if tag != wanted:
            messages.append(f"{name} is at {tag} and {sibling} at {wanted}; they must carry the same tag")
    return messages


def script_image_pins(repo_dir, services):
    """No script pins a compose service's image a second time.

    Dependabot bumps compose files, never scripts, so a copy in a hook keeps the
    tag it was written with; lib.sh compose_service_image reads the render
    instead. Namespaced repositories only: a Docker Hub library name such as
    `nextcloud` also spells a run-hooks.sh gate (`nextcloud:nextcloud-acl-bootstrap.sh`).
    Comment lines are skipped: a usage example runs nothing.
    """
    repositories = set()
    for service in services.values():
        repository, _, tag = (service.get("image") or "").split("@", 1)[0].rpartition(":")
        if "/" in repository and tag != "local":
            repositories.add(re.escape(repository))
    if not repositories:
        return []
    pinned = re.compile(rf"(?<![\w./])(?:{'|'.join(sorted(repositories))}):\w[\w.-]*")
    messages = []
    for path in sorted(Path(repo_dir, "scripts").glob("*")):
        if not path.is_file():
            continue
        for number, line in enumerate(path.read_text(errors="replace").splitlines(), 1):
            if line.lstrip().startswith("#"):
                continue
            for match in pinned.finditer(line):
                messages.append(
                    f"scripts/{path.name}:{number} pins {match.group(0)} a second time, where no "
                    "image bump reaches it: read compose's pin with lib.sh compose_service_image"
                )
    return messages


def misdirected_hosts(services, host_name, host_lan_ip):
    """The stack names extra_hosts pins to an address that is not Traefik's.

    A service on the host's own network joins none, and reaches Traefik on all of them.
    """
    traefik = services["traefik"]["static_addresses"] if "traefik" in services else {}
    messages = []
    for name, service in sorted(services.items()):
        joined = service["static_addresses"] or traefik
        expected = [address for network in joined for address in traefik.get(network, [])]
        for host, address in service["extra_hosts"]:
            if host.endswith(f".{host_name}") and address not in (host_lan_ip, *expected):
                messages.append(f"{name} pins {host} to {address}, which is not Traefik's address on a network "
                                f"it joins: {' or '.join(expected) or 'give Traefik a static one there'}")  # fmt: skip
    return messages


def unreachable_issuer(repo_dir, services, host_name):
    """The OIDC clients on no network where Traefik answers for Authelia's name."""
    clients = authelia_clients(repo_dir)
    if clients is None:
        return []
    if not clients:
        return [f"no client_id found in {AUTHELIA_TEMPLATE}"]
    alias = f"auth.{host_name}"
    traefik = services["traefik"]["aliases"] if "traefik" in services else {}
    answered = {network for network, aliases in traefik.items() if alias in aliases}
    messages = []
    for client in clients:
        name = OIDC_CLIENT_SERVICE.get(client, client)
        if name not in services:
            messages.append(f"{client} is a client of Authelia but no service: name its service in OIDC_CLIENT_SERVICE")
        elif not answered & set(services[name]["aliases"]):
            messages.append(f"{name} joins no network where Traefik has the alias {alias}, so Docker's resolver may "
                            "answer with the WAN address: add the alias to one they share")  # fmt: skip
    return messages


def named_groups(access):
    """Every group Authelia's template opens something to."""
    policies = (policy["rules"] for policy in access["policies"].values())
    return set().union(*(rule["groups"] for rule in access["rules"]), *itertools.chain(*policies))


def open_without_vpn(access, routers):
    """The hosts their app- group opens from the internet: a rule of Authelia's
    names it, and every router of the host asks Authelia instead of lan@docker."""
    named = {host for rule in access["rules"] for host in rule["hosts"] if f"app-{host}" in rule["groups"]}
    serving = {host: [spec for spec in routers.values() if f"Host(`{host}." in spec.get("rule", "")] for host in named}
    return {
        host
        for host, specs in serving.items()
        if specs and all(uses_forward_auth(spec) and not uses(spec, "lan") for spec in specs)
    }


def ungrouped_access(access, routed_hosts, without_vpn):
    """Where Authelia's template lets in an account no group names. A misspelt
    group counts: it closes its service without a word, where Authelia refuses
    to start on a misspelt policy."""
    policies = {f"the {name} policy": policy for name, policy in access["policies"].items()}
    defaults = {"access_control": access["default"], **{name: policy["default"] for name, policy in policies.items()}}
    messages = [f"{name} does not deny by default" for name, default in defaults.items() if default != "deny"]
    named = [(name, groups) for name, policy in policies.items() for groups in policy["rules"]]
    unused, unused_paths = set(OPEN_TO_ANY_ACCOUNT), set(OPEN_PATHS)
    for rule in access["rules"]:
        if rule["policy"] == "one_factor" and not rule["groups"] and rule["hosts"] <= set(OPEN_TO_ANY_ACCOUNT):
            unused -= rule["hosts"]
        elif rule["policy"] != "bypass":
            named.append((f"the rule for {', '.join(sorted(rule['hosts']))}", rule["groups"]))
        elif rule["hosts"] != {"auth"}:
            listed = rule["paths"] and rule["hosts"] <= set(OPEN_PATHS)
            if listed:
                unused_paths -= rule["hosts"]
            if not ((listed or rule["networks"] == {"inside"}) and rule["hosts"] <= without_vpn):
                messages.append(f"{', '.join(sorted(rule['hosts']))} bypasses Authelia, which only the portal may, and "
                                "a host its app- group opens without the VPN: from inside, or for the paths "
                                "OPEN_PATHS explains")  # fmt: skip
    messages += [f"OPEN_TO_ANY_ACCOUNT lists {host}, which no rule opens to every account" for host in sorted(unused)]
    messages += [f"OPEN_PATHS lists {host}, none of whose paths bypasses Authelia" for host in sorted(unused_paths)]
    messages += [f"{name} names no group, so it opens to every account" for name, groups in named if not groups]
    for client, spec in access["clients"].items():
        if spec["policy"] not in access["policies"]:
            messages.append(f"the {client} client uses {spec['policy']}, which names no group: use household, "
                            "admin_only or a policy of its own")  # fmt: skip
    offered = {f"app-{host}" for host in routed_hosts}
    given = named_groups(access) - {"admin", "household"}
    for group in sorted(given - offered):
        messages.append(f"{group} is neither admin, household nor app-<host> for a host Traefik routes")
    vpn = access["policies"].get(access["clients"].get("headscale", {}).get("policy"), {"rules": []})
    for group in sorted(given - set().union(*vpn["rules"]) - {f"app-{host}" for host in without_vpn}):
        messages.append(f"{group} cannot join the VPN, without which its service is out of reach away from home: "
                        "name it in the headscale client's policy")  # fmt: skip
    return messages


def hub_gaps(repo_dir, services, routers, access, without_vpn):
    """The hub's list against the services it links to. It shows one only while
    a profile starting it is selected, follows make enable and disable only for
    those its reconfigure-on label names, and sends to the VPN whoever is offered
    one it does not mark as opening without it."""
    if "hub" not in services:
        return []
    messages = []
    shown = set()
    entries = json.loads(Path(repo_dir, "config/hub/services.json").read_text(encoding="utf-8"))
    for entry in entries:
        host, profiles = entry["host"], {*entry["profiles"], "all"}
        serving = {spec["_service"] for spec in routers.values() if f"Host(`{host}." in spec.get("rule", "")}
        followed = {name for name in serving if set(services[name]["profiles"]) == profiles}
        shown |= followed
        if not serving:
            messages.append(f"services.json links to {host}.<HOST_NAME>, which no router serves")
        elif not followed:
            messages.append(f"services.json shows {host} for {', '.join(entry['profiles'])}, which are not the "
                            f"profiles of {' or '.join(sorted(serving))}")  # fmt: skip
        if entry.get("without_vpn", False) != (host in without_vpn):
            messages.append(f"services.json must {'' if host in without_vpn else 'not '}mark {host} without_vpn")
    if shown != set(services["hub"]["reconfigure_on"]):
        messages.append(f"the pi-pcloud.reconfigure-on label must read: {' '.join(sorted(shown))}")
    opened = {group for group in named_groups(access or {"rules": [], "policies": {}}) if group.startswith("app-")}
    for group in sorted(opened - {f"app-{entry['host']}" for entry in entries}):
        messages.append(f"services.json does not list what Authelia opens to {group}")
    return messages


def looks_like_a_file(bind):
    return bind.target.startswith("/run/secrets/") or bool(bind.source.suffix)


def bind_gaps(repo_dir, services):
    """What scripts/bind-sources.py cannot settle by itself.

    Services writing into one directory as different users leave it to none of
    them, and a user it cannot read as uid:gid leaves its writer out entirely.
    And a file a hook renders is bound with `create_host_path: false`
    (`<<: *generated-file`), or bind-sources.py creates a directory there before
    the hook runs. Untracked, such a file is any path under config/, and one
    elsewhere under the project or DATA_LOCATION that looks like a file: a
    /run/secrets/ target, or an extension.
    """
    binds = BIND_SOURCES.bind_mounts({name: service["bind_spec"] for name, service in services.items()})
    messages = [f"{conflict}: declare one user for all of them" for conflict in BIND_SOURCES.owner_conflicts(binds)]
    for name, service in sorted(services.items()):
        spec = service["bind_spec"]
        declares = spec["user"] is not None or spec["environment"]
        writes = any(bind.service == name and bind.writes for bind in binds)
        if declares and writes and BIND_SOURCES.declared_owner(spec) is None:
            messages.append(f"{name} declares user {spec['user']!r} / {spec['environment']}, which bind-sources.py "
                            "cannot read: write user: as uid:gid, or both PUID and PGID")  # fmt: skip
    for service, target in sorted(BIND_DIRECTORIES):
        if service in services and not any(bind.service == service and bind.target == target for bind in binds):
            messages.append(f"BIND_DIRECTORIES lists {service}'s {target}, which it no longer binds")
    tracked = tracked_files(repo_dir)
    if tracked is None:
        return messages
    known = set(tracked) | {str(parent) for path in tracked for parent in PurePosixPath(path).parents}
    project = BIND_SOURCES.roots_of(Path(repo_dir).absolute())
    data = os.environ.get("DATA_LOCATION")
    data_roots = BIND_SOURCES.roots_of(Path(repo_dir).absolute() / data) if data else set()
    for bind in binds:
        if not bind.creatable or (bind.service, bind.target) in BIND_DIRECTORIES:
            continue
        root = next((root for root in project if bind.source.is_relative_to(root)), None)
        relative = bind.source.relative_to(root).as_posix() if root else ""
        if relative in known:
            continue
        in_reach = root or any(bind.source.is_relative_to(data_root) for data_root in data_roots)
        if relative.startswith("config/") or (in_reach and looks_like_a_file(bind)):
            messages.append(f"{bind.service} binds {relative or bind.source}, which git does not track and looks "
                            "like a file a hook renders: bind it with `<<: *generated-file`, or list a "
                            "directory in BIND_DIRECTORIES")  # fmt: skip
    return messages


def backup_gaps(services):
    """Data Backrest mounts nowhere under /userdata, which is all s3-backup takes.

    What a service only reads counts too: hooks write the assistant's directory,
    and its container mounts it read-only. A directory only the host's scripts
    use, like maigret's, is not seen here.
    """
    data = os.environ.get("DATA_LOCATION")
    if "backrest" not in services or not data:
        return []
    stored = {}
    taken = set()
    for name, service in services.items():
        mounts = [(PurePosixPath(volume), target) for volume, target in service["named_volumes"].items()]
        mounts += [
            (bind.source.relative_to(data), bind.target)
            for bind in BIND_SOURCES.bind_mounts({name: service["bind_spec"]})
            if BIND_SOURCES.under(bind.source, {PurePosixPath(data)})
        ]
        for path, target in mounts:
            if name != "backrest":
                stored.setdefault(path, set()).add(name)
            elif target.startswith("/userdata/"):
                taken.add(path)
    messages = []
    used = set()
    for path, names in sorted(stored.items()):
        within = {path, *path.parents}
        if taken & within:
            continue
        reasons = {pattern for pattern in NOT_BACKED_UP if fnmatch.filter(map(str, within), pattern)}
        used |= reasons
        if not reasons:
            messages.append(f"nothing backs up {path}, which {', '.join(sorted(names))} mounts: mount it under "
                            "/userdata in backrest, or list it in NOT_BACKED_UP with the reason")  # fmt: skip
    for pattern in sorted(set(NOT_BACKED_UP) - used):
        messages.append(f"NOT_BACKED_UP lists {pattern}, which no service mounts or which is backed up")
    return messages


def restore_gaps(repo_dir, services):
    """Named volumes the restore guide's loop fills otherwise than Backrest saves them."""
    if "backrest" not in services:
        return []
    saved = {
        f"{target.removeprefix('/userdata/')}:{volume}"
        for volume, target in services["backrest"]["named_volumes"].items()
        if target.startswith("/userdata/")
    }
    loop = re.search(r"^for pair in (.*?)\ndo$", Path(repo_dir, "docs/BACKUP.md").read_text(), re.M | re.S)
    filled = set(re.findall(r"[\w-]+:\w+", loop[1])) if loop else set()
    return [
        *(f"docs/BACKUP.md does not fill {pair} from the snapshot, in the restore's loop"
          for pair in sorted(saved - filled)),
        *(f"docs/BACKUP.md fills {pair}, which Backrest does not save"
          for pair in sorted(filled - saved)),
    ]  # fmt: skip


def main():
    repo_dir = sys.argv[1]
    config = json.load(sys.stdin)
    services = {name: project(s) for name, s in config["services"].items()}
    findings = []

    def report(category, message):
        findings.append(f"{category} {message}")

    for message in layout_drift(repo_dir):
        report("LAYOUT", message)

    for message in dependabot_blind_spots(repo_dir):
        report("DEPENDABOT", message)

    for message in recreate_mapping_gaps(repo_dir, services):
        report("RECREATE", message)

    targets = rotation_targets(repo_dir)
    for message in [
        *gate_gaps(repo_dir, services, targets),
        *mark_gaps(repo_dir, targets),
        *reconfigure_gaps(repo_dir, services),
        *redis_dependency_gaps(services),
    ]:
        report("GATE", message)

    for message in script_image_pins(repo_dir, services):
        report("PIN", message)

    for message in sibling_skew(services):
        report("SIBLING", message)

    for message in bind_gaps(repo_dir, services):
        report("BIND", message)

    for message in [*backup_gaps(services), *restore_gaps(repo_dir, services)]:
        report("BACKUP", message)

    for message in misdirected_hosts(services, os.environ["HOST_NAME"], os.environ["HOST_LAN_IP"]):
        report("HOSTS", message)

    for message in unreachable_issuer(repo_dir, services, os.environ["HOST_NAME"]):
        report("ISSUER", message)

    if len(services) < MIN_SERVICES:
        report("FLOOR", f"rendered only {len(services)} services, expected at least {MIN_SERVICES}")

    health_deps = 0
    for name, service in sorted(services.items()):
        for target, condition in sorted(service["depends_on"].items()):
            if condition != "service_healthy":
                continue
            health_deps += 1
            if target not in services:
                report("HEALTH", f"{name} waits on {target}, which this profile does not render")
            elif not services[target]["has_healthcheck"] and target not in IMAGE_HEALTHCHECK:
                report("HEALTH", f"{name} waits for {target} to be healthy, but {target} declares no healthcheck")

    window = boot_window(repo_dir)
    if window is None:
        report("HEALTH", "compose.yaml defines no x-healthcheck-start-period, so no start window is checked")
    for name, service in sorted(services.items()):
        if window is None or service["start_period"] is None:
            continue
        seconds = seconds_of(service["start_period"])
        if seconds is None:
            report("HEALTH", f"{name}'s start_period {service['start_period']!r} is not a duration this check reads")
        elif seconds < window:
            report(
                "HEALTH",
                f"{name}'s start_period is shorter than x-healthcheck-start-period ({window:g} s): "
                "a slow cold boot turns it healthy one interval late",
            )

    if health_deps < MIN_HEALTH_DEPS:
        report("FLOOR", f"found only {health_deps} service_healthy dependencies, expected at least {MIN_HEALTH_DEPS}")

    reservations = 0
    for name, service in sorted(services.items()):
        if service["deploy_keys"]:
            sections = "/".join(service["deploy_keys"])
            report("RESOURCE", f"{name} declares deploy.{sections}, which compose drops outside swarm")

        limit = service["mem_limit"]
        if limit is None:
            report("RESOURCE", f"{name} declares no mem_limit, so it can take the whole host")
            continue

        reservation = service["mem_reservation"]
        if reservation is not None:
            reservations += 1
            if reservation >= limit:
                report("RESOURCE", f"{name} reserves as much memory as it may use, which reserves nothing")

        memswap = service["memswap_limit"]
        if memswap is not None and memswap <= limit and name not in NO_SWAP:
            report("RESOURCE", f"{name} sets memswap_limit at or below mem_limit, which disables its swap")

    if reservations < MIN_MEM_RESERVATIONS:
        report("FLOOR", f"only {reservations} services reserve memory, expected at least {MIN_MEM_RESERVATIONS}")

    for name, service in sorted(services.items()):
        if service["has_build"] and not service["skips_update_check"]:
            report("IMAGE", f"{name} is built here, so Dockhand's update check finds no registry "
                            "for it and logs a 401 every day: label it dockhand.update=false")
        image = service.get("image")
        if not image:
            if not service["has_build"]:
                report("IMAGE", f"{name} has neither an image nor a build")
            continue
        tag = image.split("@", 1)[0].rsplit("/", 1)[-1]
        # Dependabot only offers a tag with the same suffix, and linuxserver's
        # -lsNNN build number changes with every build: such a pin never moves.
        if re.search(r"-ls\d+$", tag):
            report("IMAGE", f"{name} uses {image}, whose -lsNNN build suffix Dependabot never "
                            "bumps: pin the plain version tag, with a digest")
        if "@sha256:" in image or tag.endswith(":local"):
            continue
        if ":" not in tag:
            report("IMAGE", f"{name} uses {image}, which has no tag")
        elif re.search(r":(latest|stable|main|master|edge|nightly)$", image):
            report("IMAGE", f"{name} uses {image}, a moving tag")

    routers = routers_of(services)
    access = authelia_access(repo_dir)
    rules = access["rules"] if access else []
    authelia_hosts = {host for rule in rules for host in rule["hosts"]}
    if len(routers) < MIN_ROUTERS:
        report("FLOOR", f"found only {len(routers)} Traefik routers, expected at least {MIN_ROUTERS}")

    for router, spec in sorted(routers.items()):
        if "rule" not in spec:
            continue
        if spec.get("entrypoints") in INTERNAL_ENTRYPOINTS:
            continue
        if "middlewares" not in spec:
            report("ROUTER", f"{router} ({spec['_service']}) is routed publicly with no middlewares")
        # Omitting `tls` does not break the router, which is the problem.
        # websecure sets http.tls.certresolver, and Traefik applies that default
        # only to routers declaring no TLS config of their own: `tls=true`
        # resolves to {options: default} with no certResolver and is served from
        # the wildcard `traefik` and `headscale` obtain, while a router saying
        # nothing inherits the resolver and orders a DNS-01 certificate of its
        # own - one per service, against a Let's Encrypt limit of 50 a week.
        # Measured on v3.7.13, one API snapshot, entrypoint resolver `dummy`:
        #   rule + entrypoints + tls=true -> {"options": "default"}
        #   rule + entrypoints            -> {"certResolver": "dummy", ...}
        if not any(key == "tls" or key.startswith("tls.") for key in spec):
            report("TLS", f"{router} ({spec['_service']}) is routed publicly with no tls label")
        # Without a rule for its host, default_policy deny answers every request
        # with a bare 403; routing-smoke sees it only for the services a boot starts.
        if uses_forward_auth(spec):
            host = re.search(r"Host\(`([a-z0-9-]+)\.", spec["rule"])
            if not authelia_hosts:
                report("AUTHELIA", "could not read access_control from config/authelia/configuration.yml.template")
            elif not host or host.group(1) not in authelia_hosts:
                report("AUTHELIA", f"{router} ({spec['_service']}) uses authelia@docker, "
                                   "but no access_control rule names its host")

    # The converse: a rule asking for a login that no router sends through
    # forward-auth protects nothing, and reads as a gate that is not there.
    routed_hosts, forward_auth_hosts = set(), set()
    for spec in routers.values():
        host = re.search(r"Host\(`([a-z0-9-]+)\.", spec.get("rule", ""))
        if host:
            routed_hosts.add(host.group(1))
            if uses_forward_auth(spec):
                forward_auth_hosts.add(host.group(1))
    for rule in rules:
        for host in sorted(rule["hosts"] - forward_auth_hosts):
            if rule["policy"] != "bypass":
                report("AUTHRULE", f"access_control gates {host}.<HOST_NAME> with {rule['policy']}, "
                                   "but no authelia@docker router serves that host")
    without_vpn = open_without_vpn(access, routers) if access else set()
    for message in ungrouped_access(access, routed_hosts, without_vpn) if access else []:
        report("ACCESS", message)
    for message in hub_gaps(repo_dir, services, routers, access, without_vpn):
        report("HUB", message)

    # Only the traefik.* labels are kept, so any at all is one too many.
    if services.get("authelia", {}).get("labels"):
        report("PORTAL", "authelia carries Traefik labels, which Traefik loads only seconds after Compose has started "
                         "the OIDC clients: declare its route and forward-auth on traefik")  # fmt: skip

    # A renumbered Traefik would have the gateway refuse every Control UI
    # request as coming from an untrusted proxy, with nothing else failing.
    if "openclaw" in services and "traefik" in services:
        expected = openclaw_proxy_address(repo_dir)
        actual = services["traefik"]["static_addresses"].get("openclaw_web", [])
        if expected not in actual:
            report("OPENCLAW", f"scripts/openclaw-pre-start.py trusts Traefik at {expected}, "
                               f"but Traefik's openclaw_web address is {' or '.join(actual) or 'not static'}")

    # A bare "443:443" binds [::] as well as 0.0.0.0, and an IPv6 listener in
    # front of a container with no IPv6 address is served by userland
    # docker-proxy, which rewrites the client address to a Docker gateway one -
    # inside ALLOW_IP_RANGES, so lan@docker admits every IPv6 caller. Measured.
    for name, service in sorted(services.items()):
        for port in service["ports"]:
            if not port.get("host_ip"):
                published = port.get("published") or port.get("target")
                report("PORT", f"{name} publishes {published} with no host address, so it binds [::] too")

    for name, service in sorted(services.items()):
        if any(map(exposes_docker_socket, service["bind_sources"])) and name not in DOCKER_SOCKET:
            report("SOCKET", f"{name} mounts the Docker socket: read it through socket-proxy "
                             "on docker_api, or list it in DOCKER_SOCKET with the reason")
    for name in sorted(set(DOCKER_SOCKET) - set(services)):
        report("SOCKET", f"DOCKER_SOCKET lists {name}, which this render does not contain")

    for name, service in sorted(services.items()):
        if service["no_new_privileges"] and name in GAINS_PRIVILEGES:
            report("PRIVILEGES", f"{name} runs with no-new-privileges: drop it from GAINS_PRIVILEGES")
        elif not service["no_new_privileges"] and name not in GAINS_PRIVILEGES:
            report("PRIVILEGES", f"{name} runs without no-new-privileges: build it on *service-defaults, "
                                 "or list it in GAINS_PRIVILEGES with the reason")

    for name, network in sorted((config.get("networks") or {}).items()):
        subnets = [
            entry.get("subnet") or ""
            for entry in ((network.get("ipam") or {}).get("config") or [])
        ]
        if not network.get("enable_ipv6") and not any(":" in subnet for subnet in subnets):
            continue
        if name not in IPV6_NETWORKS:
            report("NETWORK", f"{name} enables IPv6, which would put gluetun's namespace outside the VPN")

    roles = postgres_roles(repo_dir)
    if roles is None:
        report("POSTGRES", 'could not read SERVICES="..." from config/postgres/init-databases.sh')
    else:
        backed = {
            name for name, service in services.items()
            if "postgres" in service["depends_on"]
        }
        for name in sorted(backed - NO_PG_ROLE):
            if PG_ROLE_ALIAS.get(name, name) not in roles:
                report("POSTGRES", f"{name} depends on postgres but init-databases.sh creates no role for it")
        expected = {PG_ROLE_ALIAS.get(name, name) for name in backed}
        for role in sorted(roles - expected):
            report("POSTGRES", f"init-databases.sh creates role {role}, which no service depends on postgres for")
        # pg-major-upgrade.sh stops pi-<role> before it dumps the database.
        containers = {services[name]["container_name"] for name in backed}
        for role in sorted(roles & expected):
            if f"pi-{role}" not in containers:
                report("POSTGRES", f"no service of role {role} is named pi-{role}, which pg-major-upgrade.sh stops")
        # A typo here would leave a role on PASSWORD while its service reads a
        # file that init-databases.sh never used.
        own = postgres_roles(repo_dir, "OWN_PASSWORD_SERVICES")
        if own is None:
            report("POSTGRES", 'could not read OWN_PASSWORD_SERVICES="..." from config/postgres/init-databases.sh')
        for role in sorted((own or set()) - roles):
            report("POSTGRES", f"OWN_PASSWORD_SERVICES names {role}, which SERVICES does not create")
        # backrest-pre-start.sh adds each database's dump hook by itself, so the
        # writable bind db-backup.sh dumps into is the one step left to forget.
        backrest = services.get("backrest")
        for role in sorted(roles) if backrest else []:
            variable = role.upper().replace("-", "_") + "_SQL_BACKUP_DIR"
            directory = backrest["sql_backup_dirs"].get(variable, f"/userdata/{role}/backups")
            covering = [
                target for target in backrest["bind_targets"]
                if directory == target or directory.startswith(target.rstrip("/") + "/")
            ]
            if not covering:
                report("POSTGRES", f"backrest binds nothing at {directory}, where db-backup.sh dumps {role}")
            elif backrest["bind_targets"][max(covering, key=len)]:
                report("POSTGRES", f"backrest binds {directory}, where db-backup.sh dumps {role}, read-only")

    for name, service in sorted(services.items()):
        keys = set(service["homepage_label_keys"])
        missing = sorted({"homepage.name", "homepage.group"} - keys)
        if keys and missing:
            report("DASHBOARD", f"{name} has homepage.* labels but no {' or '.join(missing)}")

    # Homepage reads each of these files on every render, so one that no run
    # creates is an ENOENT thrown out of the dashboard page - which is what an
    # optional service that has never started leaves behind.
    placeholders = widget_secret_files(repo_dir)
    homepage = services.get("homepage")
    if homepage is not None:
        for message in disabled_tile_gaps(repo_dir, services):
            report("TILE", message)
        referenced = homepage_secret_vars(config["services"]["homepage"])
        if placeholders is None:
            report("WIDGET", "could not read WIDGET_SECRET_FILES from scripts/homepage-pre-start.sh")
        elif not referenced:
            report("WIDGET", "homepage declares no HOMEPAGE_FILE_* secret, so this check reads nothing")
        else:
            for name in sorted(referenced - placeholders):
                report("WIDGET", f"homepage opens {name} on every render, but no run creates it")
            for name in sorted(placeholders - referenced):
                report("WIDGET", f"homepage-pre-start.sh creates {name}, which no HOMEPAGE_FILE_* reads")

    for finding in findings:
        print(finding)
    print(f"CHECKED {len(services)} services, {health_deps} health dependencies, {len(routers)} routers")


main()
