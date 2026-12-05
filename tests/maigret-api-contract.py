#!/usr/bin/env python3
"""The maigret HTTP contract config/openclaw/plugins/maigret is built on,
asserted against the image compose pins.

The plugin drives the scan the way maigret's own page does, through private
endpoints: a session and the CSRF token embedded in the page, POST /api/scan,
then a server-sent event stream whose `start`, `found`, `progress` and `done`
events it parses. None of that is documented, and upstream publishes one image
per commit with no release notes, so a bump that renames an event or a field
would leave the assistant's maigret_search failing at the first request, or
reporting no account at all, and nothing else in CI would notice.

Searches two names on GitHub alone, as the plugin searches a person's name and
a made-up control: `github`, which GitHub holds, and a random one. One site
keeps it to seconds, and the restriction goes through the page's own settings
form, which is also what the stack's instance reads its options from.

Touches nothing of the running stack: own container, own network, no volumes,
no published ports. Run with `make maigret-check`, which CI runs when the
image or the plugin changes.
"""

import json
import os
import re
import secrets
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
# The same pattern the plugin reads the token with.
CSRF_TOKEN = re.compile(r'name="csrf_token" value="([^"]+)"')
SITE = "GitHub"
HELD = "github"
READY_S = 180
SEARCH_S = 180

passed = 0
failed = 0


def check(label, ok, got=""):
    global passed, failed
    if ok:
        passed += 1
        print(f"PASS {label}")
    else:
        failed += 1
        print(f"FAIL {label}" + (f"\n  got [{got}]" if got != "" else ""))
    return ok


def pinned_image():
    image = os.environ.get("MAIGRET_CONTRACT_IMAGE", "")
    if image:
        return image
    compose = ["docker", "compose", "--env-file", "/dev/null", "-f", str(ROOT / "compose.yaml")]
    rendered = subprocess.run(
        [*compose, "config", "--format", "json"],
        env={**os.environ, "COMPOSE_PROFILES": "maigret", "DATA_LOCATION": "/nonexistent/maigret-contract"},
        capture_output=True,
        text=True,
    )
    try:
        return json.loads(rendered.stdout)["services"]["maigret"]["image"]
    except (json.JSONDecodeError, KeyError):
        sys.exit("maigret-api-contract: could not read the maigret image from compose.yaml")


def ensure_image(image):
    if subprocess.run(["docker", "image", "inspect", image], capture_output=True).returncode == 0:
        return
    print(f"pulling {image}")
    if subprocess.run(["docker", "pull", "-q", image], capture_output=True).returncode != 0:
        sys.exit(f"maigret-api-contract: could not pull {image}")


def start_container(image, name, network):
    """With the hardening compose gives the service: a read-only root, /tmp as
    its only writable path and its home, uid 1000. The reports maigret writes
    before the stream's `done` have to fit in that."""
    subprocess.run(["docker", "network", "create", network], capture_output=True, check=True)
    subprocess.run(
        ["docker", "run", "-d", "--name", name, "--network", network,
         "--user", "1000:1000", "--read-only", "--cap-drop", "ALL",
         "--security-opt", "no-new-privileges:true", "--tmpfs", "/tmp", "--workdir", "/tmp",
         "--env", "HOME=/tmp", image],
        capture_output=True, check=True,
    )  # fmt: skip
    address = subprocess.run(
        ["docker", "inspect", "-f", "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}", name],
        capture_output=True, text=True, check=True,
    ).stdout.strip()  # fmt: skip
    return f"http://{address}:5000"


def request(url, data=None, headers=None, timeout=30):
    body = urllib.parse.urlencode(data).encode() if data is not None else None
    req = urllib.request.Request(url, data=body, headers=headers or {})
    if body is not None:
        req.add_header("Content-Type", "application/x-www-form-urlencoded")
    return urllib.request.urlopen(req, timeout=timeout)


def wait_until_ready(base, name):
    """The site database is refreshed before the web server starts."""
    deadline = time.monotonic() + READY_S
    while time.monotonic() < deadline:
        try:
            with request(f"{base}/", timeout=5) as response:
                if response.status == 200:
                    return
        except (urllib.error.URLError, OSError):
            pass
        time.sleep(2)
    logs = subprocess.run(["docker", "logs", "--tail", "20", name], capture_output=True, text=True)
    sys.exit(f"maigret-api-contract: maigret never answered on / within {READY_S} s\n{logs.stdout}{logs.stderr}")


def session(base):
    """The session cookie and CSRF token, taken from the page as the plugin
    takes them."""
    with request(f"{base}/") as response:
        cookies = response.headers.get_all("Set-Cookie") or []
        page = response.read().decode("utf-8", "replace")
    cookie = "; ".join(header.split(";")[0] for header in cookies)
    match = CSRF_TOKEN.search(page)
    return cookie, match.group(1) if match else ""


def events(response):
    """Each `data:` block of the stream, decoded, until `done` or the budget."""
    deadline = time.monotonic() + SEARCH_S
    block = []
    for raw in response:
        line = raw.decode("utf-8", "replace").rstrip("\r\n")
        if line:
            if line.startswith("data:"):
                block.append(line[5:].strip())
            continue
        if block:
            event = json.loads("".join(block))
            block = []
            yield event
            if event.get("type") == "done":
                return
        if time.monotonic() > deadline:
            return


def run(base):
    cookie, token = session(base)
    check("GET / sets a session cookie", bool(cookie))
    check("the page carries the CSRF token in the form the plugin reads", bool(token))
    if not (cookie and token):
        return

    form = {"csrf_token": token, "site": SITE, "top_sites": "500", "timeout": "10"}
    try:
        with request(f"{base}/settings", data=form, headers={"Cookie": cookie}) as response:
            saved = response.status
    except urllib.error.HTTPError as error:
        saved = error.code
    check(f"the settings form restricts the search to {SITE}", saved < 400, saved)

    control = f"zq{secrets.token_hex(6)}"
    cookie, token = session(base)
    headers = {"Cookie": cookie, "X-CSRF-Token": token}
    try:
        with request(f"{base}/api/scan", data={"usernames": f"{HELD} {control}", "mode": "fast"},
                     headers=headers) as response:  # fmt: skip
            job_id = json.loads(response.read()).get("job_id", "")
    except (urllib.error.HTTPError, json.JSONDecodeError) as error:
        job_id = ""
        check("POST /api/scan with the X-CSRF-Token header answers a job_id", False, error)
        return
    check("POST /api/scan with the X-CSRF-Token header answers a job_id", isinstance(job_id, str) and bool(job_id))

    stream_url = f"{base}/api/scan/{urllib.parse.quote(job_id)}/stream"
    with request(stream_url, headers={"Cookie": cookie}, timeout=SEARCH_S) as response:
        kind = response.headers.get("Content-Type", "")
        check("the stream is text/event-stream", kind.startswith("text/event-stream"), kind)
        seen = list(events(response))

    starts = [event for event in seen if event.get("type") == "start"]
    check(
        "one `start` per name, in the order sent, each with its site total",
        [event.get("username") for event in starts] == [HELD, control]
        and all(isinstance(event.get("total"), int) and event["total"] >= 1 for event in starts),
        starts,
    )
    found = [event for event in seen if event.get("type") == "found"]
    held = [event for event in found if event.get("username") == HELD]
    check(
        f"a `found` names the site and the profile URL of {HELD} on {SITE}",
        any(event.get("site") == SITE and str(event.get("url", "")).startswith("http") for event in held),
        found,
    )
    check("no `found` for the made-up name", not [event for event in found if event.get("username") == control])
    if len(starts) == 2:
        second = seen.index(starts[1])
        check("the first name's accounts come before the second name's `start`",
              all(seen.index(event) < second for event in held), seen)  # fmt: skip
    progress = [event for event in seen if event.get("type") == "progress"]
    check(
        "`progress` reports checked and total",
        bool(progress) and all(isinstance(event.get("checked"), int) and isinstance(event.get("total"), int)
                               for event in progress),
        progress[:3],
    )  # fmt: skip
    errors = [event for event in seen if event.get("type") == "error"]
    check("no `error` event", not errors, errors)
    check(f"the stream ends on `done` within {SEARCH_S} s", bool(seen) and seen[-1].get("type") == "done",
          seen[-1:] if seen else "")  # fmt: skip


def main():
    image = pinned_image()
    ensure_image(image)
    print(f"maigret-api-contract: {image}")
    suffix = secrets.token_hex(4)
    name, network = f"maigret-contract-{suffix}", f"maigret-contract-net-{suffix}"
    try:
        base = start_container(image, name, network)
        wait_until_ready(base, name)
        run(base)
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True)
        subprocess.run(["docker", "network", "rm", network], capture_output=True)
    print(f"maigret-api-contract: {passed} passed, {failed} failed")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
