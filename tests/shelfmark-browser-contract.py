#!/usr/bin/env python3
"""Shelfmark's bypasser with Chrome's sandbox on, as compose starts it.

The service runs as uid 1000 with no capabilities, under upstream's browser
seccomp profile (config/shelfmark/browser-seccomp.json) with
BYPASS_BROWSER_SANDBOX on. The CI boot only waits for the health endpoint,
which answers without a browser, so a bump whose Chromium needs a call the
copied profile refuses, or whose entrypoint stops supporting a non-root start,
would leave every bypass failing with every other check green.

Starts the pinned image in its own container and network, then has the
bypasser fetch Shelfmark's own page, so nothing leaves the runner. Touches
nothing of the running stack. Run with `make shelfmark-check`, which CI runs
when the image, the profile or this test changes.
"""

import secrets
import subprocess
import sys
import time

from testlib import ROOT, check, ensure_image, finish, pinned_image

PROFILE = ROOT / "config/shelfmark/browser-seccomp.json"
READY_S = 120
FETCH_S = 180

# Run in the container as the app runs the bypasser: gevent-patched, through
# the helper subprocess DOCKERMODE selects.
PROBE = """
from gevent import monkey; monkey.patch_all()
from shelfmark.bypass import internal_bypasser as bypasser
print("namespaces", bypasser._can_create_sandbox_namespaces())
print("sandbox", bypasser._use_browser_sandbox())
page = bypasser.get("http://127.0.0.1:8084/", retry=1) or ""
print("fetched", "<html" in page.lower())
"""


def docker(*args, check=True):
    return subprocess.run(["docker", *args], capture_output=True, text=True, check=check)


def start(image, name, network):
    docker("network", "create", network)
    docker(
        "run", "-d", "--name", name, "--network", network,
        "--user", "1000:1000", "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges:true",
        "--security-opt", f"seccomp={PROFILE}",
        "--shm-size", "256m", "--tmpfs", "/config:uid=1000,gid=1000",
        "--env", "ONBOARDING=false", "--env", "USING_EXTERNAL_BYPASSER=false",
        "--env", "BYPASS_BROWSER_SANDBOX=true",
        image,
    )  # fmt: skip


def wait_until_healthy(name):
    deadline = time.monotonic() + READY_S
    while time.monotonic() < deadline:
        if docker("exec", name, "curl", "-fsS", "http://localhost:8084/api/health", check=False).returncode == 0:
            return True
        time.sleep(2)
    print(docker("logs", "--tail", "20", name, check=False).stdout)
    return False


def main():
    image = pinned_image("shelfmark", "SHELFMARK_CONTRACT_IMAGE")
    ensure_image(image)
    print(f"shelfmark-browser-contract: {image}")
    suffix = secrets.token_hex(4)
    name, network = f"shelfmark-contract-{suffix}", f"shelfmark-contract-net-{suffix}"
    try:
        start(image, name, network)
        if not wait_until_healthy(name):
            check(False, f"Shelfmark answers /api/health within {READY_S} s, as uid 1000 with no capabilities")
            return
        probe = subprocess.run(
            ["docker", "exec", "-w", "/app", "-e", "DOCKERMODE=true", name,
             "timeout", str(FETCH_S), "/app/.venv/bin/python", "-c", PROBE],
            capture_output=True, text=True,
        )  # fmt: skip
        found = dict(line.split(" ", 1) for line in probe.stdout.splitlines() if " " in line)
        tail = (probe.stdout + probe.stderr)[-1500:]
        check(found.get("namespaces") == "True", f"the profile admits the sandbox's namespaces\n{tail}")
        check(found.get("sandbox") == "True", f"the bypasser starts Chrome with its sandbox\n{tail}")
        check(found.get("fetched") == "True", f"the sandboxed browser fetches a page\n{tail}")
    finally:
        docker("rm", "-f", name, check=False)
        docker("network", "rm", network, check=False)
        finish()


if __name__ == "__main__":
    sys.exit(main())
