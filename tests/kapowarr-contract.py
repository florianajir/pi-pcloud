#!/usr/bin/env python3
"""Kapowarr as kapowarr-bootstrap.sh leaves it: its API gives back the root
folders, the settings and the qBittorrent client the hook writes.

The hook only warns when Kapowarr refuses a folder or a setting, and Kapowarr is
not part of the CI boot (it needs gluetun): a release that renamed
extract_issue_ranges would merge by itself, and Kavita would then open archives
of archives.

Runs the hook twice against the pinned image, sharing the namespace of a
qBittorrent named `gluetun`, as on the host, on a network with no way out. That
qBittorrent lets no address in without the login. Touches nothing of the running
stack. Run with `make kapowarr-check`, which CI runs when either image, the hook,
lib.sh or this test changes.
"""

import base64
import hashlib
import os
import secrets
import subprocess
import tempfile
from pathlib import Path

from testlib import (
    ROOT,
    check,
    container_address,
    docker,
    ensure_image,
    finish,
    load_script,
    pinned_image,
    print_logs,
    rendered_compose,
    wait_until,
)

READY_S = 90
USERNAME = "contract"


def write_project(project, password):
    """What the hook reads, and the config of a qBittorrent with that login."""
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha512", password.encode(), salt, 100_000)
    stored = ":".join(base64.b64encode(part).decode() for part in (salt, digest))
    files = {
        ".env": f"ADMIN_USER={USERNAME}\n",
        "config/qbittorrent/qbittorrent.env": f"QBITTORRENT_PASSWORD={password}\n",
        "qBittorrent/qBittorrent.conf": (
            "[LegalNotice]\nAccepted=true\n\n"
            f'[WebUI]\nUsername={USERNAME}\nPassword_PBKDF2="@ByteArray({stored})"\n'
        ),
    }
    for name, text in files.items():
        path = project / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)


def create(service, name, image, *options):
    """A container with the settings compose gives <service>."""
    environment = [f"--env={key}={value}" for key, value in service["environment"].items()]
    docker("create", "--name", name, *environment, *options, image)


def wait_healthy(service, name):
    """By compose's own health check, a CMD for both services."""
    command = service["healthcheck"]["test"][1:]
    healthy = wait_until(lambda: docker("exec", name, *command, check=False).returncode == 0, READY_S)
    if not healthy:
        print_logs(name)
    check(healthy, f"{name} is healthy within {READY_S} s")
    return healthy


def run_hook(project, container):
    env = {
        **os.environ,
        "PROJECT_DIR": str(project),
        "ENV_FILE": str(project / ".env"),
        "KAPOWARR_CONTAINER": container,
        "SELECTED_SERVICES": "gluetun qbittorrent kapowarr",
        "LOG_LEVEL": "info",
    }
    hook = subprocess.run(["sh", str(ROOT / "scripts/kapowarr-bootstrap.sh")], capture_output=True, text=True, env=env)
    return hook.returncode, hook.stdout + hook.stderr


def check_configured(address, password):
    """Against the hook's own lists, so that a setting added there is checked here."""
    hook = load_script("kapowarr-bootstrap.py")
    hook.BASE = f"http://{address}:5656/api"
    key = hook.wait_for_api_key(1)
    check(key, "Kapowarr gives its API key without a login")
    if not key:
        return

    def read(path):
        return hook.call("GET", path, params={"api_key": key})[1]["result"]

    folders = sorted(entry["folder"].rstrip("/") for entry in read("/rootfolder"))
    check(folders == sorted(hook.ROOT_FOLDERS), f"each root folder is there once (found {folders})")

    settings = read("/settings")
    for name, desired in hook.DESIRED_SETTINGS.items():
        found = settings.get(name, "no such setting")
        check(hook.settings_match(found, desired), f"{name} is {desired!r} (found {found!r})")

    clients = read("/externalclients")
    check(len(clients) == 1, f"qBittorrent is the one download client (found {len(clients)})")
    expected = {
        "title": "qBittorrent",
        "client_type": "qBittorrent",
        "download_type": hook.TORRENT,
        "enabled": True,
        "base_url": hook.QB_BASE_URL,
        "username": USERNAME,
    }
    for client in clients:
        found = {name: client.get(name) for name in expected}
        check(found == expected, f"  with the fields the hook sends (found {found})")
        check(client.get("password") == password, "  and qBittorrent's password")


def main():
    image = pinned_image("kapowarr", "KAPOWARR_CONTRACT_IMAGE")
    services = rendered_compose("kapowarr,qbittorrent")["services"]
    kapowarr, qbittorrent = services["kapowarr"], services["qbittorrent"]
    ensure_image(image)
    ensure_image(qbittorrent["image"])
    print(f"kapowarr-contract: {image}")
    network = f"kapowarr-contract-{secrets.token_hex(4)}"
    app, client = f"{network}-kapowarr", f"{network}-qbittorrent"
    password = secrets.token_hex(16)
    try:
        with tempfile.TemporaryDirectory() as tmp:
            write_project(Path(tmp), password)
            docker("network", "create", "--internal", network)
            create(qbittorrent, client, qbittorrent["image"], "--network", network, "--network-alias", "gluetun")
            docker("cp", f"{tmp}/qBittorrent", f"{client}:/config/")
            docker("start", client)
            # Only the folders compose mounts: Kapowarr refuses a root folder that does not exist.
            folders = [f"--tmpfs={volume['target']}" for volume in kapowarr["volumes"]]
            create(kapowarr, app, image, "--network", f"container:{client}", *folders)
            docker("start", app)
            if not (wait_healthy(qbittorrent, client) and wait_healthy(kapowarr, app)):
                return

            status, output = run_hook(Path(tmp), app)
            check(status == 0 and "WARNING" not in output, f"the hook configures Kapowarr (exit {status})\n{output}")
            status, output = run_hook(Path(tmp), app)
            check(status == 0 and not output, f"a second run finds nothing to change (exit {status})\n{output}")
            check_configured(container_address(client), password)
    finally:
        docker("rm", "-f", "-v", app, client, check=False)
        docker("network", "rm", network, check=False)
        finish()


if __name__ == "__main__":
    main()
