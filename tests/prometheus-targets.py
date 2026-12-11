"""Every Prometheus target whose service is running gets scraped.

A target that stops answering costs nothing visible: Prometheus marks it down on
a page nobody opens, nothing alerts on `up`, and the Grafana panels that read it
go blank. An image bump that moves or breaks a metrics endpoint fails here
instead. CI runs this after the post-start hooks, which write the credentials
some targets need.

A target whose service is not running is skipped: an optional service left
disabled is down by design (docs/MONITORING.md).
"""

import json
import re
import subprocess
import sys
import time
from urllib.parse import urlsplit

# A target gets a little over two of its own scrape intervals: one that just
# got its credentials has been scraped with them at least once by then. Per
# target, since Nextcloud's is 2 minutes.
DEADLINE_SLACK_SECONDS = 15
POLL_SECONDS = 5
DURATION_UNITS = {"ms": 0.001, "s": 1, "m": 60, "h": 3600}


def docker(*args):
    return subprocess.run(["docker", *args], capture_output=True, text=True, check=True).stdout


def stack_containers():
    """{service: container} of the running compose project Prometheus is in;
    empty when Prometheus is not running."""
    rows = docker(
        "ps",
        "--format",
        '{{.Label "com.docker.compose.project"}} {{.Label "com.docker.compose.service"}} {{.Names}}',
    )
    rows = [row.split() for row in rows.splitlines() if len(row.split()) == 3]
    project = next((project for project, service, _ in rows if service == "prometheus"), None)
    return {service: name for row_project, service, name in rows if row_project == project}


def active_targets(container):
    raw = docker("exec", container, "wget", "-qO-", "http://localhost:9090/api/v1/targets?state=active")
    return json.loads(raw)["data"]["activeTargets"]


def service_of(target):
    host = urlsplit(target["scrapeUrl"]).hostname
    return "prometheus" if host == "localhost" else host


def seconds(duration):
    """A Prometheus duration such as `30s` or `2m`, in seconds."""
    parts = re.findall(r"(\d+)(ms|s|m|h)", duration)
    if not parts:
        raise ValueError(f"unexpected scrape interval {duration!r}")
    return sum(int(value) * DURATION_UNITS[unit] for value, unit in parts)


def main():
    containers = stack_containers()
    if "prometheus" not in containers:
        print("prometheus is not running; nothing to check")
        return 0
    started = time.monotonic()
    while True:
        targets = [target for target in active_targets(containers["prometheus"]) if service_of(target) in containers]
        down = [target for target in targets if target["health"] != "up"]
        waited = time.monotonic() - started
        if all(waited >= 2 * seconds(target["scrapeInterval"]) + DEADLINE_SLACK_SECONDS for target in down):
            break
        time.sleep(POLL_SECONDS)
    for target in down:
        job, url = target["labels"]["job"], target["scrapeUrl"]
        print(f"{job} ({url}) is down: {target['lastError'] or 'never scraped'}", file=sys.stderr)
    if down:
        return 1
    print(f"prometheus scrapes every running target: {', '.join(sorted(t['labels']['job'] for t in targets))}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
