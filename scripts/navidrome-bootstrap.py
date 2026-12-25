#!/usr/bin/env python3
"""Post-start for Navidrome: create its first admin from .env's ADMIN_USER and
PASSWORD, through the endpoint its first-run page posts to, then install and
configure the plugin that signs people in through Authelia.

Until an admin exists, Navidrome offers that page to whoever opens it first.
/auth/createAdmin answers 403 once one exists; the hook then checks that
ADMIN_USER signs in, so an account claimed from the LAN before it ran is loud.
scripts/rotate-password.sh changes this account's password with PASSWORD.
"""

import hashlib
import json
import tempfile
import urllib.request
from pathlib import Path

import pilib
from pilib import die, docker_curl, log, log_debug, wait_for_health, wait_until

CONTAINER = "pi-navidrome"
NAVIDROME = "http://pi-navidrome:4533"

# Not an image, so Dependabot does not bump it: take a new release by hand.
PLUGIN = "oidc-login"
PLUGIN_URL = f"https://github.com/navidrome/oidc-plugin/releases/download/v0.0.2/{PLUGIN}.ndp"
PLUGIN_SHA256 = "4d682091a40448208000b91cbfdce3f67962667395d24cc59e91662f0215b60f"


def post_status(path: str, credentials: dict) -> str:
    # --no-fail: a 401 or 403 is an answer here, not an error.
    return docker_curl(
        "-o", "/dev/null", "-w", "%{http_code}", "--no-fail",
        "-X", "POST", "-H", "Content-Type: application/json", f"{NAVIDROME}{path}",
        body=json.dumps(credentials),
    ).strip()


def ensure_admin() -> str:
    """What keeps ADMIN_USER from being Navidrome's admin, "" when nothing does."""
    user = pilib.get_env_value("ADMIN_USER")
    password = pilib.get_env_value("PASSWORD")
    if not (user and password):
        die("ADMIN_USER or PASSWORD is not set in .env; cannot create Navidrome's admin")

    credentials = {"username": user, "password": password}
    try:
        status = post_status("/auth/createAdmin", credentials)
        if status == "200":
            log(f"Created Navidrome's admin account {user}")
            return ""
        if status != "403":
            die(f"Navidrome's createAdmin answered HTTP {status}")
        login = post_status("/auth/login", credentials)
    except pilib.CurlError as exc:
        die(f"could not reach Navidrome: {exc}")
    if login != "200":
        return (
            f"Navidrome already has an admin, but {user} cannot sign in with PASSWORD (HTTP {login}): "
            "the first-run page was claimed before this hook ran, or the password was changed in Navidrome"
        )
    log_debug(f"Navidrome's admin {user} already exists")
    return ""


def run_docker(what: str, *command: str, input: str | None = None) -> str:
    proc = pilib.docker(*command, input=input)
    if proc.returncode != 0:
        die(f"could not {what}: {proc.stderr.strip()}")
    return proc.stdout


def plugin_command(*args: str, input: str | None = None) -> str:
    command = ("exec", "-i", CONTAINER, "/app/navidrome", "plugin", *args, "--nobanner", "--loglevel", "error")
    return run_docker(f"run Navidrome's `plugin {args[0]}`", *command, input=input)


def installed_plugin() -> dict:
    """What Navidrome knows of the plugin, {} before it has the file."""
    plugins = json.loads(plugin_command("list", "--format", "json")) or []
    return next((plugin for plugin in plugins if plugin["id"] == PLUGIN), {})


def wanted_settings() -> dict:
    """The plugin page's fields. Linking by username is safe with LLDAP alone,
    where people cannot choose theirs: it keeps the accounts made by hand."""
    provider = {
        "id": "authelia",
        "label": "Authelia",
        "issuer": f"https://auth.{pilib.get_env_value('HOST_NAME') or 'pi.lan'}",
        "clientId": "navidrome",
        "clientSecret": pilib.get_oidc_secret("navidrome"),
    }
    return {
        "sha256": PLUGIN_SHA256,
        "config": {"idps": [provider]},
        "allUsers": True,
        "linkByUsername": True,
        "createUsers": True,
        "enabled": True,
    }


def current_settings(plugin: dict, wanted: dict) -> dict:
    seen = {field: plugin.get(field) for field in wanted}
    return seen | {"config": json.loads(plugin.get("config") or "{}")}


def install_plugin() -> None:
    try:
        with urllib.request.urlopen(PLUGIN_URL, timeout=60) as response:
            package = response.read()
    except OSError as exc:
        die(f"could not download Navidrome's sign-in plugin: {exc}")
    if hashlib.sha256(package).hexdigest() != PLUGIN_SHA256:
        die(f"{PLUGIN_URL} is not the file this script pins; not installing it")
    with tempfile.TemporaryDirectory() as directory:
        file = Path(directory) / f"{PLUGIN}.ndp"
        file.write_bytes(package)
        run_docker("copy the sign-in plugin", "cp", str(file), f"{CONTAINER}:/data/plugins/{file.name}")
    plugin_command("rescan")


def sign_in_is_offered() -> bool:
    """Whether its page shows the button, which comes a few seconds after a start."""

    def shows_the_button() -> bool:
        try:
            return PLUGIN in docker_curl(f"{NAVIDROME}/app/")
        except pilib.CurlError:
            return False

    return wait_until("Navidrome's sign-in button", shows_the_button, 30, 2)


def ensure_sign_in() -> None:
    try:
        wanted = wanted_settings()
    except LookupError as exc:
        die(str(exc))
    plugin = installed_plugin()
    if current_settings(plugin, wanted) == wanted and sign_in_is_offered():
        log_debug("Navidrome already signs people in through Authelia")
        return

    if plugin.get("sha256") != PLUGIN_SHA256:
        install_plugin()
    plugin_command(
        "edit", PLUGIN, "--all-users", "--link-by-username", "--create-users", "--config-file", "-",
        input=json.dumps(wanted["config"]),
    )  # fmt: skip
    plugin_command("enable", PLUGIN)
    # The running server does not see what its command line changes:
    # https://github.com/navidrome/navidrome/issues/6833
    run_docker("restart Navidrome", "restart", CONTAINER)
    if not sign_in_is_offered():
        die(f"Navidrome did not load its sign-in plugin: {installed_plugin().get('lastError') or 'see its log'}")
    log("Navidrome now signs people in through Authelia")


def main() -> int:
    if not wait_for_health(CONTAINER):
        die("Navidrome did not become healthy")
    admin_problem = ensure_admin()
    # Everyone else still signs in when the admin's password is the only problem.
    ensure_sign_in()
    if admin_problem:
        die(admin_problem)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
