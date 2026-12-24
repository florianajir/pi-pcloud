#!/usr/bin/env python3
"""Shelfmark's bypasser with Chrome's sandbox on and the VPN's proxy, as compose starts it.

The service runs as uid 1000 with no capabilities, under upstream's browser
seccomp profile (config/shelfmark/browser-seccomp.json) with
BYPASS_BROWSER_SANDBOX on. The CI boot only waits for the health endpoint,
which answers without a browser, so a bump whose Chromium needs a call the
copied profile refuses, whose entrypoint stops supporting a non-root start, or
whose browser no longer takes gluetun's proxy, would leave every bypass failing
with every other check green.

Starts the pinned image in its own container and network, with a stand-in for
gluetun's proxy that answers every request itself: the page can only have come
through it, and nothing leaves the runner. Touches nothing of the running
stack. Run with `make shelfmark-check`, which CI runs when the image, the
profile, the proxy's address or this test changes.
"""

import secrets
import subprocess
import sys
from urllib.parse import urlsplit

from testlib import ROOT, check, docker, ensure_image, finish, pinned_image, print_logs, shell_value, wait_until

PROFILE = ROOT / "config/shelfmark/browser-seccomp.json"
PROXY = shell_value("shelfmark-settings-bootstrap.sh", "GLUETUN_HTTP_PROXY")
READY_S = 120
FETCH_S = 180

# The page is repeated because the bypasser takes a short one for still loading.
STAND_IN = f"""
from http.server import BaseHTTPRequestHandler, HTTPServer
class Proxy(BaseHTTPRequestHandler):
    def do_GET(self):
        page = b"<html><body>" + b"from the proxy " * 50 + b"</body></html>"
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(page)))
        self.end_headers()
        self.wfile.write(page)
HTTPServer(("", {urlsplit(PROXY).port}), Proxy).serve_forever()
"""

# Run in the container as the app runs the bypasser: gevent-patched, through
# the helper subprocess DOCKERMODE selects.
PROBE = """
from gevent import monkey; monkey.patch_all()
from shelfmark.bypass import internal_bypasser as bypasser
print("namespaces", bypasser._can_create_sandbox_namespaces())
print("sandbox", bypasser._use_browser_sandbox())
page = bypasser.get("http://book.test/", retry=1) or ""
print("fetched", "from the proxy" in page)
"""


def start(image, name, proxy, network):
    docker("network", "create", network)
    docker(
        "run", "-d", "--name", proxy, "--network", network, "--network-alias", urlsplit(PROXY).hostname,
        "--entrypoint", "/app/.venv/bin/python", image, "-c", STAND_IN,
    )  # fmt: skip
    docker(
        "run", "-d", "--name", name, "--network", network,
        "--user", "1000:1000", "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges:true",
        "--security-opt", f"seccomp={PROFILE}",
        "--shm-size", "256m", "--tmpfs", "/config:uid=1000,gid=1000",
        "--env", "ONBOARDING=false", "--env", "USING_EXTERNAL_BYPASSER=false",
        "--env", "BYPASS_BROWSER_SANDBOX=true",
        "--env", "PROXY_MODE=http", "--env", f"HTTP_PROXY={PROXY}",
        image,
    )  # fmt: skip


def healthy(name):
    return docker("exec", name, "curl", "-fsS", "http://localhost:8084/api/health", check=False).returncode == 0


def main():
    image = pinned_image("shelfmark", "SHELFMARK_CONTRACT_IMAGE")
    ensure_image(image)
    print(f"shelfmark-browser-contract: {image}")
    suffix = secrets.token_hex(4)
    name, proxy, network = (f"shelfmark-contract{role}-{suffix}" for role in ("", "-proxy", "-net"))
    try:
        start(image, name, proxy, network)
        if not wait_until(lambda: healthy(name), READY_S):
            print_logs(name)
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
        check(found.get("fetched") == "True", f"the sandboxed browser fetches a page through {PROXY}\n{tail}")
    finally:
        docker("rm", "-f", name, proxy, check=False)
        docker("network", "rm", network, check=False)
        finish()


if __name__ == "__main__":
    sys.exit(main())
