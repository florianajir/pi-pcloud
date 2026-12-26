#!/usr/bin/env python3
"""The Python half of scripts/lib.sh: the helpers a host-side bootstrap needs,
under the same names and with the same behaviour as their shell counterparts.

Only what a Python bootstrap actually calls is mirrored here. lib.sh stays the
authority for everything else the hooks do (secret generation, config
rendering, the service-specific token helpers) - porting those too would leave
the stack with two implementations of one rule and no way to tell which of them
a given start used. When a helper is needed on both sides, mirror it here and
say so in a comment on both, so a change to one is a visible omission on the
other.

stdlib-only and 3.11-compatible on purpose: this runs on the host interpreter
(3.11 on Raspberry Pi OS bookworm), from a Type=oneshot systemd unit, at a
point in the boot where nothing beyond the base system is guaranteed to exist.
"""

import contextlib
import fcntl
import json
import os
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import Any, NoReturn
from urllib.parse import urlsplit

# --- Project paths (lib.sh's SCRIPT_DIR / PROJECT_DIR / ENV_FILE) ---

SCRIPT_DIR = Path(__file__).resolve().parent
PROJECT_DIR = Path(os.environ.get("PROJECT_DIR") or SCRIPT_DIR.parent)
ENV_FILE = Path(os.environ.get("ENV_FILE") or PROJECT_DIR / ".env")

# lib.sh derives this from `basename "$0" .sh`; argv[0] is the .py path here and
# .stem drops the suffix the same way, so the log prefix a hook writes does not
# change with the language its script happens to be in.
SCRIPT_NAME = os.environ.get("SCRIPT_NAME") or Path(sys.argv[0]).stem


# --- Logging ---

# Mirrors lib.sh's log_at: LOG_LEVEL, the level marker, colour on a terminal and
# a syslog prefix when stderr is the journal.
LOG_THRESHOLD = {"error": 3, "warn": 4, "warning": 4, "debug": 7}.get(os.environ.get("LOG_LEVEL", ""), 6)
LOG_MARKERS = {3: "ERROR: ", 4: "WARNING: "}
LOG_COLORS = {3: "\033[1;31m", 4: "\033[33m", 7: "\033[2m"}


def _log_style() -> str:
    try:
        stream = os.fstat(2)
    except OSError:
        return "plain"
    if os.environ.get("JOURNAL_STREAM") == f"{stream.st_dev}:{stream.st_ino}":
        return "journal"
    if os.isatty(2) and not os.environ.get("NO_COLOR") and os.environ.get("TERM", "dumb") != "dumb":
        return "color"
    return "plain"


LOG_STYLE = _log_style()


# stderr, like lib.sh's log(): stdout is a hook's return channel (several shell
# helpers are consumed as `value=$(helper)`), and a log line written there ends
# up parsed as data by the caller.
def log_at(priority: int, msg: str) -> None:
    if priority > LOG_THRESHOLD:
        return
    line = f"[{SCRIPT_NAME}] {datetime.now():%H:%M:%S} {LOG_MARKERS.get(priority, '')}{msg}"
    if LOG_STYLE == "journal":
        line = f"<{priority}>{line}"
    elif LOG_STYLE == "color" and priority in LOG_COLORS:
        line = f"{LOG_COLORS[priority]}{line}\033[0m"
    print(line, file=sys.stderr, flush=True)


def log_debug(msg: str) -> None:
    log_at(7, msg)


def log(msg: str) -> None:
    log_at(6, msg)


def log_warn(msg: str) -> None:
    log_at(4, msg)


def log_error(msg: str) -> None:
    log_at(3, msg)


def die(msg: str) -> NoReturn:
    log_error(msg)
    raise SystemExit(1)


# --- Environment helpers ---


def read_env_value_from_file(path, key: str) -> str:
    """Last assignment of `key` in `path`, verbatim, or "" if absent.

    Mirrors lib.sh: `grep "^$key=" | tail -n1 | cut -d'=' -f2-`. Last wins, no
    unquoting, no whitespace trimming - the scripts read .env verbatim while
    Compose applies its own parser, and lib.sh's env_value_is_safe is what keeps
    the two from ever seeing different values. A missing file is "" rather than
    an error, as in the shell.

    startswith(), not a regex: `grep "^$key="` treats the key as a BRE, which no
    caller wants and which would misfire on a key holding a regex character.
    """
    prefix = key + "="
    try:
        text = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    value = ""
    for line in text.splitlines():
        if line.startswith(prefix):
            value = line[len(prefix) :]
    return value


def get_env_value(key: str) -> str:
    return read_env_value_from_file(ENV_FILE, key)


def required(key: str) -> str:
    return get_env_value(key) or die(f"{key} is not set in .env")


def is_truthy(value: str) -> bool:
    """Whether a value of .env turns its option on."""
    return (value or "").strip().lower() in ("1", "true", "yes", "on")


def service_enabled(service: str) -> bool:
    """Whether COMPOSE_PROFILES selects the service. Asks run-if-enabled.sh, as
    lib.sh's service_enabled does, so the rule for a missing, empty or listed
    value lives in one script."""
    proc = subprocess.run(["/bin/sh", str(SCRIPT_DIR / "run-if-enabled.sh"), service], capture_output=True, check=False)
    return proc.returncode == 0


def service_selected(service: str) -> bool:
    """Whether the stack runs the service, even as another's dependency, which
    service_enabled cannot see. Mirrors lib.sh: stack-up.sh and services.sh
    export the answer to their hooks."""
    selected = os.environ.get("SELECTED_SERVICES") or compose("config", "--services").stdout
    return service in selected.split()


def resolve_data_location_path() -> Path:
    """DATA_LOCATION from .env, made absolute against PROJECT_DIR, trailing
    slashes stripped (every caller appends "/something" and a doubled slash
    reaches anything that prints or compares these paths).
    """
    data_location = get_env_value("DATA_LOCATION") or "./data"
    while len(data_location) > 1 and data_location.endswith("/"):
        data_location = data_location[:-1]
    if data_location.startswith("/"):
        return Path(data_location)
    return PROJECT_DIR / data_location


# --- Files and permissions ---


def write_file_atomic(path, content: str) -> None:
    """Write via a temp file in the destination directory, then rename.

    `open(path, "w")` truncates before the content is known to be complete, so a
    failure half-way leaves an empty file behind - and every "already generated?"
    guard in this repo reads an empty file as generated, forever. The temp file
    is created beside the destination so the replace is atomic and inherits the
    directory's filesystem.
    """
    path = Path(path)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def read_stripped(path) -> str:
    """A file's content, stripped; "" when it is missing or unreadable."""
    try:
        return Path(path).read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def read_if_exists(path) -> str | None:
    """A file's content, None when there is no such file. One that is there and
    cannot be read ends the run: taken for missing, it would be replaced."""
    try:
        return Path(path).read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError) as exc:
        die(f"cannot read {path}: {exc}")


def read_json(path, default):
    """The JSON in a file, `default` when there is no such file. A damaged one,
    or one holding another type than `default`'s, ends the run as an unreadable
    one does."""
    text = read_if_exists(path)
    if text is None:
        return default
    try:
        value = json.loads(text)
    except json.JSONDecodeError as exc:
        die(f"cannot read {path}: {exc}")
    if not isinstance(value, type(default)):
        die(f"cannot read {path}: not a JSON {'object' if isinstance(default, dict) else 'array'}")
    return value


def safe_chmod(mode: int, path) -> None:
    try:
        os.chmod(path, mode)
    except OSError:
        log_warn(f"could not chmod {mode:o} {path} (insufficient permissions?)")


def fix_ownership(path) -> None:
    """Give a generated file the project directory's owner.

    The systemd unit runs the hooks as root, so anything they create is
    root:root - and a 0600 root:root file that compose reads as an env_file is
    one the next non-root `make update` cannot open at all. Best-effort: a
    non-root run cannot chown and does not need to.

    Recursive on a directory, like lib.sh's `chown -R`.
    """
    try:
        stat = PROJECT_DIR.stat()
    except OSError:
        return
    if (stat.st_uid, stat.st_gid) == (0, 0):
        return

    path = Path(path)
    targets = [path, *path.rglob("*")] if path.is_dir() else [path]
    for target in targets:
        with contextlib.suppress(OSError):
            os.chown(target, stat.st_uid, stat.st_gid)


@contextlib.contextmanager
def directory_lock(path):
    """An exclusive lock on a directory, held for the block: the same step
    started twice - a timer landing on a start - runs once at a time, and the
    second finds the first's work in place."""
    fd = os.open(path, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def has_secret_file(path) -> bool:
    """Whether a generated secret is in place. Its directory may belong to the
    container that reads it, mode 0700: a non-root run cannot look inside, and
    could not write a new one either, so for it the secret is there."""
    try:
        return bool(Path(path).read_text(encoding="utf-8").strip())
    except FileNotFoundError:
        return False
    except PermissionError:
        return True


# --- Homepage's widget keys, which Grafana reads too ---


def widget_secret_file(name: str) -> Path:
    file = PROJECT_DIR / "config" / "homepage" / "secrets" / name
    if not file.exists():
        die(f"{file} is missing; scripts/homepage-pre-start.sh creates it")
    return file


def widget_secret(name: str) -> str:
    """The stored key, "" until a hook has one."""
    return (read_if_exists(widget_secret_file(name)) or "").strip()


def store_widget_secret(name: str, secret: str) -> None:
    """In place: Grafana bind-mounts these files and reads them as its own uid,
    so each keeps the inode and the 0644 homepage-pre-start.sh gave it."""
    file = widget_secret_file(name)
    file.write_text(secret, encoding="utf-8")
    fix_ownership(file)


# --- Memory figures ---

# The stack ships overcommitted on purpose (docs/ARCHITECTURE.md, "Rationing CPU
# and memory"): a ceiling is what a service may take when it misbehaves, not what
# it holds. So nothing warns at 1x, which any interesting selection crosses on a
# Pi, but past more ceiling than the host the stack was tuned for ever carried.
RAM_RATIO_WARN = 2.5


def host_memory() -> dict[str, int]:
    """/proc/meminfo in MiB, empty where there is none."""
    try:
        lines = Path("/proc/meminfo").read_text(encoding="utf-8").splitlines()
    except OSError:
        return {}
    return {key: int(value.split()[0]) // 1024 for key, value in (line.split(":", 1) for line in lines)}


def human_mib(mib: int) -> str:
    return f"{mib / 1024:.1f}G" if mib >= 1024 else f"{mib}M"


# --- Docker ---


def docker(*args: str, input: str | None = None, timeout: float | None = 600) -> subprocess.CompletedProcess:
    """One docker CLI call, its output captured as text and its status left to
    the caller, its stdin `input` or nothing - never the operator's terminal.
    Raises subprocess.TimeoutExpired past `timeout`: the hooks run under a
    oneshot unit with no TimeoutStartSec, where a call that never returns would
    hang the whole start."""
    return subprocess.run(
        ["docker", *args],
        input=input,
        stdin=subprocess.DEVNULL if input is None else None,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def _docker_stdout(args: list[str]) -> str:
    """The call's stdout, "" when it fails, cannot start or times out."""
    try:
        proc = docker(*args)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return proc.stdout if proc.returncode == 0 else ""


def docker_inspect(target: str, fmt: str) -> str:
    """One field of `docker inspect`, "" when the target does not exist."""
    return _docker_stdout(["inspect", "--format", fmt, target]).strip()


def container_is_running(name: str) -> bool:
    return name in _docker_stdout(["ps", "--format", "{{.Names}}"]).splitlines()


def container_env_value(container: str, key: str) -> str:
    """Last value of `key` in a running container's baked environment.

    Reads the container's config rather than `docker exec printenv`, so it also
    sees a variable the image's entrypoint never exports into a shell.
    """
    out = _docker_stdout(["inspect", "--format", "{{range .Config.Env}}{{println .}}{{end}}", container])
    prefix = key + "="
    value = ""
    for line in out.splitlines():
        if line.startswith(prefix):
            value = line[len(prefix) :]
    return value


def container_is_healthy(name: str) -> bool:
    return docker_inspect(name, "{{if .State.Health}}{{.State.Health.Status}}{{end}}") == "healthy"


def wait_until(what: str, ready, max_retries: int, interval: float) -> bool:
    """lib.sh's wait_until: `ready()` retried, the wait logged at debug and a
    timeout as an error."""
    log_debug(f"Waiting for {what}...")
    for _ in range(max_retries):
        if ready():
            log_debug(f"Done waiting for {what}")
            return True
        time.sleep(interval)
    log_error(f"Timed out waiting for {what}")
    return False


def wait_for_container(name: str, max_retries: int = 120, interval: float = 2) -> bool:
    return wait_until(f"the {name} container", lambda: container_is_running(name), max_retries, interval)


def wait_for_health(name: str, max_retries: int = 120, interval: float = 2) -> bool:
    return wait_until(f"{name} to be healthy", lambda: container_is_healthy(name), max_retries, interval)


def postgres_sql(database: str, sql: str, **variables: str) -> subprocess.CompletedProcess:
    """Run SQL as the superuser in the stack's Postgres, for the rare row a
    service offers no API for. Values go in as psql variables (:'name'), never
    spliced into the statement; the output is one row per line, unaligned."""
    args = [arg for name, value in variables.items() for arg in ("-v", f"{name}={value}")]
    # `docker exec`, not `docker compose exec`, which loads the whole project
    # on every call.
    return docker(
        "exec", "-i", "pi-postgres", "psql", "-q", "-At", "-v", "ON_ERROR_STOP=1",
        *args, "-U", "postgres", "-d", database, input=sql,
    )  # fmt: skip


def compose(*args: str, check: bool = False, timeout: float | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["docker", "compose", *args],
        cwd=str(PROJECT_DIR),
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        timeout=timeout,
        check=check,
    )


def compose_render(*flags: str) -> dict:
    """The services compose renders for the project, by name. Mirrors lib.sh: the
    render holds .env values, so keep names and paths of it; --no-env-resolution,
    or compose inlines each env_file as well."""
    render = compose("config", "--format", "json", "--no-env-resolution", *flags)
    if render.returncode != 0:
        die("docker compose could not render the project (`docker compose config --quiet` says why)")
    return json.loads(render.stdout).get("services") or {}


# --- HTTP to a compose service ---

# Mirrors lib.sh's docker_curl: curl runs on the host, which Docker lets reach a
# container's unpublished ports at its address on any bridge network (Engine 28
# release notes); only the name needs resolving.
#
# The timeouts matter: hooks run under a Type=oneshot unit with no
# TimeoutStartSec, so a service that accepts the connection and never answers
# would hang the whole start sequence forever.
CURL_TIMEOUTS = ["--connect-timeout", "5", "--max-time", "30"]
DOCKER_CURL_NETWORK = os.environ.get("DOCKER_CURL_NETWORK") or "frontend"


class CurlError(RuntimeError):
    """A non-2xx response or a transport failure. curl runs with -f, so a 4xx is
    an exit code here rather than a body the caller has to inspect."""

    def __init__(self, args: list[str], returncode: int, stderr: str):
        self.returncode = returncode
        self.stderr = stderr.strip()
        # The command is deliberately not interpolated into the message: a
        # caller passing a URL with a query string could put a token in it.
        super().__init__(f"curl exited {returncode}: {self.stderr or 'no error output'}")


# curl's exits for an address nothing answers on: the container behind a cached
# one may have been recreated since.
CURL_UNREACHABLE = (6, 7, 28)
_dns_addresses: dict[str, str] = {}


def _address_answering(name: str, *containers: str) -> str:
    """The address of whichever of `containers` answers to `name` on
    DOCKER_CURL_NETWORK, "" when none does."""
    fmt = (
        '{{if .State.Running}}{{with index .NetworkSettings.Networks "%s"}}'
        '{{.IPAddress}} {{join .DNSNames " "}}{{end}}{{end}}'
    )
    # Not _docker_stdout: one missing or stopped container fails the whole
    # inspect, and the others' lines are still the answer.
    try:
        proc = docker("inspect", "--type", "container", "--format", fmt % DOCKER_CURL_NETWORK, *containers)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    for line in proc.stdout.splitlines():
        address, *names = line.split() or [""]
        if name in names:
            return address
    return ""


def docker_dns_address(name: str) -> str:
    """The address Docker's DNS gives `name` on DOCKER_CURL_NETWORK, "" when no
    running container answers to that name there. Mirrors lib.sh's, and keeps
    what it found for the rest of the process: a bootstrap calls the same few
    services many times."""
    if name not in _dns_addresses:
        address = _address_answering(name, name, f"pi-{name}")
        if not address:
            ids = _docker_stdout(["ps", "-q", "--filter", f"network={DOCKER_CURL_NETWORK}"]).split()
            address = _address_answering(name, *ids) if ids else ""
        if not address:
            return ""
        _dns_addresses[name] = address
    return _dns_addresses[name]


def curl_resolve_flags(args) -> list[str]:
    """A `--resolve` pin for each http(s) URL among curl's arguments, so the URL
    and its Host header stay what the service expects. Mirrors lib.sh's
    docker_curl_resolve, and fails like curl on an unknown host (exit 6)."""
    flags = []
    for arg in args:
        if not arg.startswith(("http://", "https://")):
            continue
        url = urlsplit(arg)
        host = url.hostname or ""
        if host == "localhost" or not host.strip("0123456789."):
            continue
        address = docker_dns_address(host)
        if not address:
            raise CurlError([], 6, f"{host} has no address on the {DOCKER_CURL_NETWORK} network")
        port = url.port or (443 if url.scheme == "https" else 80)
        flags += ["--resolve", f"{host}:{port}:{address}"]
    return flags


def _run_curl(cmd: list[str], config: str, body: str | None, timeout: float) -> subprocess.CompletedProcess:
    """curl, run with `config` through a pipe and `body` on stdin; forgets every
    cached address when nothing answered on one."""
    # Not the body in the config: curl 7.88, bookworm's, refuses one whose line
    # is over 100 KiB.
    if body is not None:
        config += 'data-binary = "@-"\n'
    options = config.encode()
    reader, writer = os.pipe()
    # Nobody reads yet: one larger than a pipe holds would wait for ever.
    os.set_blocking(writer, False)
    try:
        if os.write(writer, options) < len(options):
            raise OSError("curl's options are larger than a pipe holds")
        os.close(writer)
        proc = subprocess.run(
            [*cmd, "--config", f"/dev/fd/{reader}"], input=body or "", pass_fds=(reader,),
            capture_output=True, text=True, timeout=timeout, check=False,
        )  # fmt: skip
    finally:
        os.close(reader)
    if proc.returncode in CURL_UNREACHABLE:
        _dns_addresses.clear()
    return proc


def docker_curl(*args: str, body: str | None = None, timeout: float = 60) -> str:
    """One curl call to a service on DOCKER_CURL_NETWORK; returns stdout.

    The body and every `-H` go in through pipes, never on the command line:
    argv is in the host's process table, where any local `ps` can read it for
    the length of the call, and most of them carry a credential (a password, an
    OIDC client secret, an API key, a session token).
    """
    cmd = ["curl", "-fsS", *CURL_TIMEOUTS, *curl_resolve_flags(args)]
    headers = []
    remaining = iter(args)
    for arg in remaining:
        if arg in ("-H", "--header"):
            headers.append(next(remaining))
        else:
            cmd.append(arg)

    try:
        proc = _run_curl(cmd, curl_config(headers), body, timeout)
    except subprocess.TimeoutExpired as exc:
        raise CurlError(cmd, -1, "curl did not return") from exc
    except OSError as exc:
        raise CurlError(cmd, -1, str(exc)) from exc

    if proc.returncode != 0:
        raise CurlError(cmd, proc.returncode, proc.stderr)
    return proc.stdout


def _curl_config_value(value: str) -> str:
    """Quoted, with the quote, the backslash and the line breaks escaped, since
    a raw newline would end the value."""
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return '"' + escaped.replace("\n", "\\n").replace("\r", "\\r").replace("\t", "\\t") + '"'


def curl_config(headers: list[str], body: str | None = None, **options: str) -> str:
    """What a curl run with `--config -` reads on stdin, which keeps a
    credential off every argv. `options` are curl's own long ones (url, user)."""
    lines = [*options.items(), *(("header", header) for header in headers)]
    if body is not None:
        # data-raw, not data-binary: a body starting with @ is not a file name.
        lines.append(("data-raw", body))
    return "".join(f"{name} = {_curl_config_value(value)}\n" for name, value in lines)


def docker_curl_json(*args: str, body: str | None = None, timeout: float = 60):
    """docker_curl, with the response parsed. An empty body is {} rather than a
    decode error: several PocketBase endpoints answer 204 to a successful PATCH.
    """
    out = docker_curl(*args, body=body, timeout=timeout).strip()
    if not out:
        return {}
    try:
        return json.loads(out)
    except json.JSONDecodeError as exc:
        raise CurlError(list(args), 0, f"response was not JSON: {exc}") from exc


def docker_curl_status(method: str, url: str, headers: list[str], body: str | None = None) -> tuple[int, str]:
    """One call to a service on DOCKER_CURL_NETWORK, as (status, body); status 0
    when it did not answer. As with docker_curl, a credential in a header
    is in no argv on the host's process table."""
    try:
        proc = _run_curl(
            ["curl", "-sS", *CURL_TIMEOUTS, *curl_resolve_flags([url]), "-w", "\\n%{http_code}"],
            curl_config(headers, url=url, request=method), body, 60,
        )  # fmt: skip
    except (CurlError, subprocess.TimeoutExpired):
        return 0, ""
    payload, _, status = proc.stdout.rpartition("\n")
    status = status.strip()
    return (int(status) if status.isdigit() else 0), payload


def bearer_api(base: str, token: str, method: str, path: str, body=None) -> tuple[int, Any]:
    """docker_curl_status with an access token and JSON both ways: (status,
    parsed body), {} for a body that is not JSON."""
    status, payload = docker_curl_status(
        method,
        base + path,
        [f"Authorization: Bearer {token}", "Content-Type: application/json"],
        None if body is None else json.dumps(body),
    )
    try:
        return status, json.loads(payload) if payload.strip() else {}
    except json.JSONDecodeError:
        return status, {}


def ntfy_publish(user: str, password: str, topic: str, title: str, priority: str, tags: str, message: str,
                 click: str = "") -> bool:  # fmt: skip
    """Publish to ntfy from the host; False when the notification did not go
    out. Mirrors lib.sh's ntfy_publish: NTFY_URL overrides the container
    lookup, and the credentials reach curl on stdin, off the process table."""
    base_url = os.environ.get("NTFY_URL", "").rstrip("/")
    if not base_url:
        container = os.environ.get("NTFY_CONTAINER", "pi-ntfy")
        addresses = docker_inspect(container, "{{range .NetworkSettings.Networks}}{{.IPAddress}} {{end}}").split()
        if not addresses:
            log_warn(f"could not resolve {container} address; skipping notification")
            return False
        base_url = f"http://{addresses[0]}"

    headers = [f"Title: {title}", f"Priority: {priority}", f"Tags: {tags}"] + ([f"Click: {click}"] if click else [])
    config = curl_config(headers, message, user=f"{user}:{password}")
    cmd = ["curl", "-fsS", "-K", "-", "--retry", "3", "--max-time", "15", "-o", "/dev/null", f"{base_url}/{topic}"]
    try:
        proc = subprocess.run(cmd, input=config, capture_output=True, text=True, timeout=120, check=False)
    except (OSError, subprocess.TimeoutExpired):
        proc = None
    if proc is not None and proc.returncode == 0:
        return True
    log_warn(f"failed to publish notification to ntfy topic '{topic}'")
    return False


# --- LLDAP ---

LLDAP = "http://lldap:17170"
# Its administrator, whatever ADMIN_USER says.
LLDAP_ADMIN = "admin"
# The stack's administrators, as Authelia's rules and the OIDC clients name them.
ADMIN_GROUP = "admin"
# The people who live here: what the services are open to, and who the assistant
# answers.
HOUSEHOLD_GROUP = "household"


def lldap_sign_in() -> str:
    """An access token for LLDAP's administrator, with the password Authelia
    binds with: `make rotate-password` changes it and leaves .env's PASSWORD."""
    password = authelia_secret("ldap_password") or die(
        "no ldap_password among Authelia's secrets; authelia-pre-start.sh writes it"
    )
    return docker_curl_json(
        "-H", "Content-Type: application/json", f"{LLDAP}/auth/simple/login",
        body=json.dumps({"username": LLDAP_ADMIN, "password": password}),
    )["token"]  # fmt: skip


def lldap_graphql(token: str, query: str, **variables) -> dict:
    """The data one GraphQL call returns. LLDAP answers 200 even to a call it
    refuses, with the reason in `errors`: that ends the script."""
    answer = docker_curl_json(
        "-H", "Content-Type: application/json", "-H", f"Authorization: Bearer {token}", f"{LLDAP}/api/graphql",
        body=json.dumps({"query": query, "variables": variables}),
    )  # fmt: skip
    if answer.get("errors"):
        die("LLDAP refused a call: " + "; ".join(error["message"] for error in answer["errors"]))
    return answer["data"]


# --- Keys other services' hooks generate ---

LIDARR = "http://pi-lidarr:8686"


def lidarr_api_key() -> str:
    env_file = PROJECT_DIR / "config" / "lidarr" / "lidarr.env"
    return read_env_value_from_file(env_file, "LIDARR__AUTH__APIKEY") or die(
        f"no LIDARR__AUTH__APIKEY in {env_file}; lidarr-pre-start.sh writes it"
    )


def gateway_key(consumer: str) -> str:
    """The key agentgateway accepts from one of its clients."""
    key_file = resolve_data_location_path() / "agentgateway" / "secrets" / f"{consumer}_llm_key"
    key = read_stripped(key_file) or die(f"no key in {key_file}; agentgateway-pre-start.sh writes it")
    return f"sk-{key}"


# --- Authelia's secrets ---


def authelia_secret(file_name: str) -> str:
    """A secret authelia-pre-start.sh wrote, "" when out of reach. Read through
    the container when this run cannot open the file: Authelia's entrypoint
    gives the whole directory to root."""
    path = resolve_data_location_path() / "authelia-config" / "secrets" / file_name
    return read_stripped(path) or _docker_stdout(["exec", "pi-authelia", "cat", f"/config/secrets/{file_name}"]).strip()


def get_oidc_secret(client_name: str) -> str:
    """lib.sh's get_oidc_secret: an Authelia OIDC client's secret, or a
    LookupError when there is none, an empty file included."""
    secret = authelia_secret(f"oidc_{client_name}_secret.txt")
    if not secret:
        raise LookupError(f"no OIDC client secret for {client_name}; authelia-pre-start.sh writes it")
    return secret
