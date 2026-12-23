#!/usr/bin/env python3
"""qBittorrent as its two hooks leave it: the config qbittorrent-pre-start.sh
renders is the one it loads, and qbittorrent-bootstrap.sh configures it.

The bootstrap signs in nowhere: the AuthSubnetWhitelist lets 127.0.0.1 in, so it
checks the login by reading the PBKDF2 hash back from qBittorrent.conf. And
the relocation and category steps only warn when they fail. qBittorrent is not part of the CI boot (it
needs gluetun), so a bump that renamed a setting, moved a section of the file or
changed the hash would surface on the host, after an automatic merge.

Runs both hooks against the pinned image, in a throwaway project and a container
with no network. Touches nothing of the running stack. Run with
`make qbittorrent-check`, which CI runs when the image, a hook, the template,
lib.sh or this test changes.
"""

import ipaddress
import json
import os
import re
import secrets
import shutil
import subprocess
import tempfile
from pathlib import Path

from testlib import ROOT, check, docker, ensure_image, finish, pinned_image, print_logs, wait_until

READY_S = 90
USERNAME = "contract"
TEMPLATE = Path("config/qbittorrent/qBittorrent.conf.template")
# qbittorrent-pre-start.sh's NO_BYPASS_SUBNET: Shelfmark has to sign in.
SHELFMARK_SUBNET = ipaddress.ip_network("172.30.17.0/24")
# What the template sets, under the names the API gives it.
RENDERED = {
    "add_stopped_enabled": False,
    "torrent_stop_condition": "None",
    "save_path": "/downloads",
    "temp_path": "/downloads/incomplete",
    "queueing_enabled": True,
    "listen_port": 6881,
    "bypass_auth_subnet_whitelist_enabled": True,
    "web_ui_reverse_proxy_enabled": True,
    "web_ui_reverse_proxies_list": "172.30.11.250/32",
}


def write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


class Hooks:
    """The stack's own scripts, pointed at a project made for the occasion."""

    def __init__(self, project, container):
        self.project = project
        self.container = container
        self.ntfy_token = secrets.token_hex(8)
        write(project / ".env", f"ADMIN_USER={USERNAME}\nDATA_LOCATION={project}/data\n")
        ntfy_env = f"NTFY_QBITTORRENT_TOKEN={self.ntfy_token}\nNTFY_QBITTORRENT_TOPIC=downloads\n"
        write(project / "config/ntfy/ntfy.env", ntfy_env)
        (project / TEMPLATE.parent).mkdir(parents=True)
        shutil.copy(ROOT / TEMPLATE, project / TEMPLATE)

    def sh(self, *args):
        env = {
            **os.environ,
            "PROJECT_DIR": str(self.project),
            "ENV_FILE": str(self.project / ".env"),
            "QB_CONTAINER": self.container,
            "LOG_LEVEL": "info",
        }
        return subprocess.run(["sh", *args], capture_output=True, text=True, env=env)

    def run(self, name):
        return self.sh(str(ROOT / "scripts" / name))

    def password(self):
        generated = (self.project / "config/qbittorrent/qbittorrent.env").read_text()
        return re.search(r"^QBITTORRENT_PASSWORD=(.+)$", generated, re.M)[1]

    def login_is(self, username, password):
        script = '. "$1/scripts/lib.sh" && qbittorrent_credentials_match "$2" "$3" "$4"'
        return self.sh("-c", script, "sh", str(ROOT), self.container, username, password).returncode == 0


def start(image, name, config):
    docker(
        "create", "--name", name, "--network", "none", "-e", "PUID=1000", "-e", "PGID=1000",
        "-e", "WEBUI_PORT=8080", "-e", "TORRENTING_PORT=6881", image,
    )  # fmt: skip
    docker("cp", str(config), f"{name}:/config/")
    docker("start", name)


def api(name, path):
    answer = docker("exec", name, "curl", "-fsS", f"http://127.0.0.1:8080/api/v2/{path}", check=False)
    return json.loads(answer.stdout) if answer.returncode == 0 else {}


def healthy(name):
    # compose's own health check.
    return docker("exec", name, "curl", "-f", "http://localhost:8080/", check=False).returncode == 0


def library_categories():
    """The bootstrap's own list, "<name>:<save path>" separated by spaces."""
    script = (ROOT / "scripts/qbittorrent-bootstrap.sh").read_text()
    entries = re.search(r'^LIBRARY_CATEGORIES="(.+)"$', script, re.M)[1].split()
    return dict(entry.split(":", 1) for entry in entries)


def check_rendered_config(name):
    """False when 127.0.0.1 is not let in: the bootstrap would retry for minutes."""
    preferences = api(name, "app/preferences")
    check(preferences, "127.0.0.1 reads the preferences without signing in")
    if not preferences:
        return False
    for key, expected in RENDERED.items():
        found = preferences.get(key)
        found = found.rstrip("/") if key.endswith("_path") and found else found
        check(found == expected, f"the template's {key} is loaded: {expected!r} (found {found!r})")
    whitelist = preferences.get("bypass_auth_subnet_whitelist", "")
    ranges = [ipaddress.ip_network(item, strict=False) for item in re.split(r"[\s,]+", whitelist) if item]
    loopback = ipaddress.ip_address("127.0.0.1")
    check(any(loopback in net for net in ranges), f"the login bypass covers 127.0.0.1 (found {whitelist!r})")
    # By range: 172.30.0.0/16 covers it without spelling it.
    covered = any(net.version == 4 and net.overlaps(SHELFMARK_SUBNET) for net in ranges)
    check(not covered, f"  and not Shelfmark's network (found {whitelist!r})")
    return True


def check_bootstrap(hooks, name):
    first = hooks.run("qbittorrent-bootstrap.sh")
    check(first.returncode == 0, f"the bootstrap succeeds\n{first.stderr}")
    password = hooks.password()
    check(hooks.login_is(USERNAME, password), "the saved login is ADMIN_USER and the generated password")
    check(not hooks.login_is(USERNAME, password + "!"), "  and not another password")
    check(not hooks.login_is("someone", password), "  nor another username")

    preferences = api(name, "app/preferences")
    check(preferences.get("category_changed_tmm_enabled") is True, "a new category moves the torrent's files")
    check(preferences.get("autorun_enabled") is True, "a finished torrent runs a program")
    program = preferences.get("autorun_program", "")
    check(hooks.ntfy_token not in program, "  without ntfy's token in its arguments")
    header_file = re.search(r"-H @(\S+)", program)
    # As abc, the user qBittorrent runs it as.
    header = docker("exec", "-u", "abc", name, "cat", header_file[1], check=False).stdout if header_file else ""
    check(header == f"Authorization: Bearer {hooks.ntfy_token}\n", f"  but in a file it can read (found {header!r})")
    mode = docker("exec", name, "stat", "-c", "%a", header_file[1], check=False).stdout.strip() if header_file else ""
    check(mode == "600", f"  and nobody else can (mode {mode})")
    found = {category: entry.get("savePath") for category, entry in api(name, "torrents/categories").items()}
    check(found == library_categories(), f"each library has its category and folder (found {found})")

    second = hooks.run("qbittorrent-bootstrap.sh")
    check(second.returncode == 0 and not second.stderr, f"a second run finds nothing to change\n{second.stderr}")


def main():
    image = pinned_image("qbittorrent", "QBITTORRENT_CONTRACT_IMAGE")
    ensure_image(image)
    print(f"qbittorrent-login-contract: {image}")
    name = f"qbittorrent-contract-{secrets.token_hex(4)}"
    try:
        with tempfile.TemporaryDirectory() as tmp:
            hooks = Hooks(Path(tmp), name)
            rendered = hooks.run("qbittorrent-pre-start.sh")
            check(rendered.returncode == 0, f"the pre-start hook renders the config\n{rendered.stderr}")
            start(image, name, Path(tmp) / "data/qbittorrent/qBittorrent")
            if not wait_until(lambda: healthy(name), READY_S):
                print_logs(name)
                check(False, f"the WebUI answers within {READY_S} s")
                return
            if check_rendered_config(name):
                check_bootstrap(hooks, name)
    finally:
        docker("rm", "-f", "-v", name, check=False)
        finish()


if __name__ == "__main__":
    main()
