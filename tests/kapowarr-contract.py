#!/usr/bin/env python3
"""Kapowarr as kapowarr-bootstrap.sh leaves it: its API gives back the root
folders, the settings and the qBittorrent client the hook writes.

Kapowarr is not part of the CI boot (it needs gluetun), so without this a release
that renamed extract_issue_ranges would merge by itself, and Kavita would then
open archives of archives.

Runs the hook twice against the pinned image, sharing the namespace of a
qBittorrent named `gluetun`, as on the host, on a network with no way out. The
stack's two qBittorrent hooks configure that one. Touches nothing of the running
stack. Run with `make kapowarr-check`.
"""

import os
import re
import secrets
import shutil
import tempfile
from pathlib import Path

from testlib import (
    ROOT,
    check,
    container_address,
    docker,
    ensure_image,
    finish,
    healthy,
    load_script,
    print_logs,
    rendered_compose,
    run_sh,
    wait_until,
)

READY_S = 90
USERNAME = "contract"
TEMPLATE = Path("config/qbittorrent/qBittorrent.conf.template")


def write_project(project):
    (project / TEMPLATE.parent).mkdir(parents=True)
    shutil.copy(ROOT / TEMPLATE, project / TEMPLATE)
    # Only qBittorrent's own hook skips the login: Kapowarr has to sign in.
    settings = f"ADMIN_USER={USERNAME}\nDATA_LOCATION={project}/data\nALLOW_IP_RANGES=127.0.0.1/32\n"
    (project / ".env").write_text(settings)
    # qBittorrent's hook fails without it.
    ntfy_env = project / "config/ntfy/ntfy.env"
    ntfy_env.parent.mkdir()
    ntfy_env.write_text("NTFY_QBITTORRENT_TOKEN=contract\nNTFY_QBITTORRENT_TOPIC=downloads\n")


def generated_password(project):
    generated = (project / "config/qbittorrent/qbittorrent.env").read_text()
    return re.search(r"^QBITTORRENT_PASSWORD=(.+)$", generated, re.M)[1]


def create(service, name, image, *options):
    """A container with the settings compose gives <service>."""
    environment = [f"--env={key}={value}" for key, value in service["environment"].items()]
    docker("create", "--name", name, *environment, *options, image)


def wait_healthy(service, name):
    ready = wait_until(lambda: healthy(service, name), READY_S)
    if not ready:
        print_logs(name)
    check(ready, f"{name} is healthy within {READY_S} s")
    return ready


def run_hook(project, name, **containers):
    """(exit status, output): kapowarr-bootstrap.py logs to stdout, lib.sh to stderr."""
    selected = "gluetun qbittorrent kapowarr"
    hook = run_sh(project, str(ROOT / "scripts" / name), SELECTED_SERVICES=selected, **containers)
    return hook.returncode, hook.stdout + hook.stderr


def check_configured(hook, key, password):
    """Against the hook's own lists, so that a setting added there is checked here."""

    def read(path):
        return hook.call("GET", path, params={"api_key": key})[1]["result"]

    folders = sorted(entry["folder"].rstrip("/") for entry in read("/rootfolder"))
    check(folders == sorted(hook.ROOT_FOLDERS), f"each root folder is there once (found {folders})")

    settings = read("/settings")
    for name, desired in hook.DESIRED_SETTINGS.items():
        found = settings.get(name, "no such setting")
        check(hook.settings_match(found, desired), f"{name} is {desired!r} (found {found!r})")

    expected = {
        "title": "qBittorrent",
        "client_type": "qBittorrent",
        "download_type": hook.TORRENT,
        "enabled": True,
        "base_url": hook.QB_BASE_URL,
        "username": USERNAME,
        "password": password,
    }
    found = [{name: client.get(name) for name in expected} for client in read("/externalclients")]
    check(found == [expected], f"qBittorrent is the one download client, as the hook sends it (found {found})")


def main():
    services = rendered_compose("kapowarr,qbittorrent")["services"]
    kapowarr, qbittorrent = services["kapowarr"], services["qbittorrent"]
    image = os.environ.get("KAPOWARR_CONTRACT_IMAGE") or kapowarr["image"]
    ensure_image(image)
    ensure_image(qbittorrent["image"])
    print(f"kapowarr-contract: {image}")
    network = f"kapowarr-contract-{secrets.token_hex(4)}"
    app, client = f"{network}-kapowarr", f"{network}-qbittorrent"
    try:
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp)
            write_project(project)
            status, output = run_hook(project, "qbittorrent-pre-start.sh")
            check(status == 0, f"qBittorrent's pre-start hook renders its config\n{output}")
            docker("network", "create", "--internal", network)
            create(qbittorrent, client, qbittorrent["image"], "--network", network, "--network-alias", "gluetun")
            docker("cp", str(project / "data/qbittorrent/qBittorrent"), f"{client}:/config/")
            docker("start", client)
            # Only the folders compose mounts: Kapowarr refuses a root folder that does not exist.
            folders = [f"--tmpfs={volume['target']}" for volume in kapowarr["volumes"]]
            create(kapowarr, app, image, "--network", f"container:{client}", *folders)
            docker("start", app)
            if not (wait_healthy(qbittorrent, client) and wait_healthy(kapowarr, app)):
                return

            status, output = run_hook(project, "qbittorrent-bootstrap.sh", QB_CONTAINER=client)
            check(status == 0, f"qBittorrent's bootstrap sets its login\n{output}")
            hook = load_script("kapowarr-bootstrap.py")
            hook.BASE = f"http://{container_address(client)}:5656/api"
            key = hook.wait_for_api_key(3)
            check(key, "Kapowarr gives its API key without a login")
            if not key:
                # The hook would retry for five minutes, twice.
                return

            status, output = run_hook(project, "kapowarr-bootstrap.sh", KAPOWARR_CONTAINER=app)
            check(status == 0, f"the hook configures Kapowarr (exit {status})\n{output}")
            status, output = run_hook(project, "kapowarr-bootstrap.sh", KAPOWARR_CONTAINER=app)
            check(status == 0 and not output, f"a second run finds nothing to change (exit {status})\n{output}")
            check_configured(hook, key, generated_password(project))
    finally:
        docker("rm", "-f", "-v", app, client, check=False)
        docker("network", "rm", network, check=False)
        finish()


if __name__ == "__main__":
    main()
