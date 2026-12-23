#!/usr/bin/env python3
"""Push to ntfy `monitoring` when a release this install lacks is out, with
what `make update` would bring. Runs on the host, from
pi-pcloud-update-check.timer.

A release marks main only while its CI is green (.github/workflows/release.yml),
so HEAD is compared with the latest release, never with main itself. One push
per release: the last tag announced is kept in the unit's state directory.
"""

import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

import pilib

STATE_DIR = Path(os.environ.get("STATE_DIRECTORY") or "/var/lib/pi-pcloud-update-check")
ANNOUNCED_FILE = STATE_DIR / "announced"
NTFY_ENV_FILE = Path(os.environ.get("NTFY_ENV_FILE") or pilib.PROJECT_DIR / "config/ntfy/ntfy.env")
NTFY_USER = "update-check"
GITHUB_API = os.environ.get("GITHUB_API_URL", "https://api.github.com").rstrip("/")
UPGRADE_LABEL = "upgrade-action"
DEPENDENCY_PREFIX = "chore(deps)"
LISTED_CHANGES = 10
GITHUB_REMOTE = re.compile(r"github\.com[:/]([\w.-]+/[\w.-]+?)(?:\.git)?/?$")
PR_SUFFIX = re.compile(r"\s*\(#(\d+)\)$")


class NotFound(Exception):
    pass


def git(*args: str) -> str:
    # The checkout belongs to the project owner and this runs as root, which
    # git otherwise refuses as dubious ownership. Read-only commands only.
    proc = subprocess.run(
        ["git", "-C", str(pilib.PROJECT_DIR), "-c", "safe.directory=*", *args],
        capture_output=True, text=True, check=False,
    )  # fmt: skip
    return proc.stdout.strip() if proc.returncode == 0 else ""


def github_repo(remote_url: str) -> str:
    match = GITHUB_REMOTE.search(remote_url)
    return match.group(1) if match else ""


def github(path: str):
    request = urllib.request.Request(
        f"{GITHUB_API}{path}",
        headers={"Accept": "application/vnd.github+json", "User-Agent": "pi-pcloud-update-check"},
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.load(response)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            raise NotFound(path) from exc
        raise


def split_subject(message: str) -> tuple[str, int | None]:
    """A squash-merge subject without its `(#123)` suffix, and that number."""
    subject = message.splitlines()[0].strip() if message else ""
    match = PR_SUFFIX.search(subject)
    if not match:
        return subject, None
    return subject[: match.start()], int(match.group(1))


def summarize(tag: str, commits: list, ahead_by: int, actions: list) -> tuple[str, str, str]:
    """The push for a release: title, priority and message. `commits` are the
    compare API's, `actions` the (number, title) of the upgrade-action pull
    requests among them."""
    subjects = [split_subject(c.get("commit", {}).get("message", "")) for c in commits]
    changes = [(s, n) for s, n in subjects if s and not s.startswith(DEPENDENCY_PREFIX)]
    updates = len(subjects) - len(changes)

    counted = f"{len(changes)} changes and {updates} image or dependency updates"
    if ahead_by > len(commits):
        counted += f" among the first {len(commits)} of {ahead_by} commits"
    lines = [f"{tag} is out: {counted} since this install."]

    if actions:
        lines += ["", "Before `make update`:"]
        lines += [f"- #{number} {title}" for number, title in actions]

    if changes:
        lines += ["", "Changes:"]
        lines += [f"- {s}" + (f" (#{n})" if n else "") for s, n in changes[:LISTED_CHANGES]]
        if len(changes) > LISTED_CHANGES:
            lines.append(f"- and {len(changes) - LISTED_CHANGES} more")

    if actions:
        return "pi-pcloud update: action needed first", "high", "\n".join(lines)
    return "pi-pcloud update available", "default", "\n".join(lines)


def upgrade_actions(repo: str, commits: list) -> list:
    numbers = {n for _, n in (split_subject(c.get("commit", {}).get("message", "")) for c in commits) if n}
    if not numbers:
        return []
    labelled = github(f"/repos/{repo}/issues?labels={UPGRADE_LABEL}&state=closed&per_page=100")
    return sorted((i["number"], i["title"]) for i in labelled if "pull_request" in i and i["number"] in numbers)


def main() -> int:
    head = git("rev-parse", "HEAD")
    repo = github_repo(git("config", "--get", "remote.origin.url"))
    if not head or not repo:
        pilib.log_debug("not a checkout of a GitHub repository; nothing to compare")
        return 0

    try:
        release = github(f"/repos/{repo}/releases/latest")
    except NotFound:
        pilib.log_debug(f"{repo} has no release yet")
        return 0
    tag = release["tag_name"]
    if pilib.read_stripped(ANNOUNCED_FILE) == tag:
        pilib.log_debug(f"{tag} already announced")
        return 0

    try:
        diff = github(f"/repos/{repo}/compare/{head}...{tag}")
    except NotFound:
        pilib.log_debug(f"{head[:12]} is not on {repo}; nothing to compare")
        return 0
    if diff["ahead_by"] == 0:
        pilib.log_debug(f"this install already has {tag}")
        return 0

    commits = diff.get("commits", [])
    title, priority, message = summarize(tag, commits, diff["ahead_by"], upgrade_actions(repo, commits))

    password = pilib.read_env_value_from_file(NTFY_ENV_FILE, "NTFY_UPDATE_CHECK_PASSWORD")
    if not password:
        pilib.log_error(f"NTFY_UPDATE_CHECK_PASSWORD missing from {NTFY_ENV_FILE}")
        return 1
    topic = pilib.read_env_value_from_file(NTFY_ENV_FILE, "NTFY_UPDATE_CHECK_TOPIC") or "monitoring"
    tags = "warning" if priority == "high" else "package"
    if not pilib.ntfy_publish(NTFY_USER, password, topic, title, priority, tags, message, click=diff["html_url"]):
        return 1

    STATE_DIR.mkdir(parents=True, exist_ok=True)
    pilib.write_file_atomic(ANNOUNCED_FILE, tag + "\n")
    pilib.log(f"announced {tag}")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (urllib.error.URLError, OSError, ValueError, KeyError) as exc:
        pilib.die(f"could not check for a release: {exc}")
