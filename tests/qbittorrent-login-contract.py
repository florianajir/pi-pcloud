#!/usr/bin/env python3
"""qBittorrent's WebUI login, as qbittorrent-bootstrap.sh sets and checks it.

The bootstrap sets the login through setPreferences without signing in, which
the AuthSubnetWhitelist allows from 127.0.0.1, then reads the PBKDF2 hash back
from qBittorrent.conf (lib.sh qbittorrent_credentials_match) since that bypass
accepts any password. qBittorrent is not part of the CI boot (it needs gluetun),
so a bump that moved the file, the section or the hash format would surface as
a failed start on the host, after an automatic merge.

Starts the pinned image in its own container, with no network. Touches nothing
of the running stack. Run with `make qbittorrent-check`, which CI runs when the
image, lib.sh's qBittorrent helpers or this test changes.
"""

import json
import os
import secrets
import subprocess
import tempfile
import time
from pathlib import Path

from testlib import ROOT, check, ensure_image, finish, pinned_image

READY_S = 90
USERNAME = "contract"
# '+', '&' and a space: the characters a form body would mangle.
PASSWORD = f"pw+&{secrets.token_hex(4)} x"
CONF = "/config/qBittorrent/qBittorrent.conf"
SEED = "[LegalNotice]\nAccepted=true\n\n[WebUI]\nAuthSubnetWhitelist=127.0.0.1/32\nAuthSubnetWhitelistEnabled=true\n"


def docker(*args, check=True, stdin=None):
    return subprocess.run(["docker", *args], capture_output=True, text=True, check=check, input=stdin)


def start(image, name):
    docker("create", "--name", name, "--network", "none", "-e", "PUID=1000", "-e", "PGID=1000", image)
    with tempfile.TemporaryDirectory() as tmp:
        seed = Path(tmp) / "qBittorrent"
        seed.mkdir()
        (seed / "qBittorrent.conf").write_text(SEED)
        docker("cp", str(seed), f"{name}:/config/")
    docker("start", name)


def wait_for_webui(name):
    deadline = time.monotonic() + READY_S
    while time.monotonic() < deadline:
        probe = ["exec", name, "curl", "-fsS", "http://127.0.0.1:8080/api/v2/app/webapiVersion"]
        if docker(*probe, check=False).returncode == 0:
            return True
        time.sleep(2)
    print(docker("logs", "--tail", "20", name, check=False).stdout)
    return False


def set_login(name):
    prefs = json.dumps({"web_ui_username": USERNAME, "web_ui_password": PASSWORD})
    result = docker(
        "exec", "-i", name, "curl", "-sS", "-o", "/dev/null", "-w", "%{http_code}",
        "-H", "Referer: http://127.0.0.1:8080", "--data-urlencode", "json@-",
        "http://127.0.0.1:8080/api/v2/app/setPreferences",
        stdin=prefs, check=False,
    )  # fmt: skip
    return result.stdout.strip()


def matches(name, username, password):
    script = '. "$1/scripts/lib.sh" && qbittorrent_credentials_match "$2" "$3" "$4"'
    env = {**os.environ, "PROJECT_DIR": str(ROOT)}
    args = ["sh", "-c", script, "sh", str(ROOT), name, username, password]
    return subprocess.run(args, capture_output=True, env=env).returncode == 0


def main():
    image = pinned_image("qbittorrent", "QBITTORRENT_CONTRACT_IMAGE")
    ensure_image(image)
    print(f"qbittorrent-login-contract: {image}")
    name = f"qbittorrent-contract-{secrets.token_hex(4)}"
    try:
        start(image, name)
        if not wait_for_webui(name):
            check(False, f"the WebUI answers within {READY_S} s")
            return
        code = set_login(name)
        check(code == "200", f"setPreferences from 127.0.0.1 is accepted without signing in (HTTP {code})")
        # The bootstrap's own wait: qBittorrent saves the file a few seconds later.
        deadline = time.monotonic() + 15
        while not matches(name, USERNAME, PASSWORD) and time.monotonic() < deadline:
            time.sleep(1)
        check(matches(name, USERNAME, PASSWORD), f"within 15 s, {CONF} holds a hash the password verifies against")
        check(not matches(name, USERNAME, PASSWORD + "!"), "  and another password does not")
        check(not matches(name, "someone", PASSWORD), "  nor another username")
    finally:
        docker("rm", "-f", "-v", name, check=False)
    finish()


if __name__ == "__main__":
    main()
