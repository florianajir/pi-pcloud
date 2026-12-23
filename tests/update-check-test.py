#!/usr/bin/env python3
"""scripts/update-check.py against a stand-in GitHub API and ntfy server on
loopback: what is pushed, when nothing is, and that a release is pushed once."""

import json
import os
import subprocess
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from testlib import check, finish, load_script

check_script = load_script("update-check.py")
pilib = check_script.pilib

HEAD = "a" * 40
RELEASES = {"tag": "v2026.12.24"}
COMPARE = {}
PUSHES = []


def commit(subject):
    return {"commit": {"message": f"{subject}\n\nbody"}}


class Stub(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def answer(self, status, body):
        payload = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self):
        if self.path == "/repos/owner/repo/releases/latest":
            if RELEASES["tag"]:
                return self.answer(200, {"tag_name": RELEASES["tag"]})
        elif self.path.startswith("/repos/owner/repo/compare/") and COMPARE:
            return self.answer(200, COMPARE)
        elif self.path.startswith("/repos/owner/repo/issues?labels=upgrade-action"):
            return self.answer(200, [
                {"number": 939, "title": "Remove Tailscale SSH", "pull_request": {}},
                {"number": 12, "title": "Old one, not in this update", "pull_request": {}},
            ])  # fmt: skip
        self.answer(404, {"message": "Not Found"})

    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"])).decode()
        PUSHES.append({"path": self.path, "headers": dict(self.headers), "body": body})
        self.answer(200, {})


def serve():
    server = HTTPServer(("127.0.0.1", 0), Stub)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return f"http://127.0.0.1:{server.server_port}"


def git_checkout(path):
    def run(*args):
        subprocess.run(["git", "-C", str(path), *args], check=True, capture_output=True)

    path.mkdir()
    run("init", "-q")
    run("remote", "add", "origin", "git@github.com:owner/repo.git")
    run("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "init")


def run_check():
    PUSHES.clear()
    return check_script.main()


def test_helpers():
    print("reading remotes and subjects")
    check(check_script.github_repo("https://github.com/owner/repo.git") == "owner/repo", "https remote")
    check(check_script.github_repo("git@github.com:owner/repo") == "owner/repo", "ssh remote")
    check(check_script.github_repo("https://example.org/owner/repo.git") == "", "a remote off GitHub is ignored")
    check(check_script.split_subject("feat(x): y (#12)\n\nz") == ("feat(x): y", 12), "the PR number is split off")
    check(check_script.split_subject("direct push") == ("direct push", None), "a subject without a number")


def test_summary():
    print("what a push says")
    commits = [commit(f"feat: change {i} (#{100 + i})") for i in range(12)] + [commit("chore(deps): bump x (#1)")]
    title, priority, message = check_script.summarize("v1", commits, 300, [])
    check(priority == "default" and title == "pi-pcloud update available", f"no action, default priority: {title}")
    check("12 changes and 1 image or dependency updates among the first 13 of 300 commits" in message,
          f"counts, and a truncated compare says so: {message.splitlines()[0]}")  # fmt: skip
    check("- feat: change 9 (#109)" in message and "change 10" not in message, "ten changes are listed")
    check("- and 2 more" in message, "the rest is counted")
    check("bump x" not in message, "dependency bumps are only counted")
    title, priority, message = check_script.summarize("v1", commits, 13, [(939, "Remove Tailscale SSH")])
    check(priority == "high" and "action" in title, f"an action raises the priority: {title}")
    check("Before `make update`:\n- #939 Remove Tailscale SSH" in message, "and is listed before the changes")
    check(len(message.encode()) < 4096, "the message fits in an ntfy push")


def test_flow(work):
    print("a full run")
    base = serve()
    os.environ["NTFY_URL"] = base
    check_script.GITHUB_API = base
    check_script.STATE_DIR = work / "state"
    check_script.ANNOUNCED_FILE = work / "state" / "announced"
    check_script.NTFY_ENV_FILE = work / "ntfy.env"
    (work / "ntfy.env").write_text("NTFY_UPDATE_CHECK_PASSWORD=p\"a\\ss\nNTFY_UPDATE_CHECK_TOPIC=monitoring\n")
    pilib.PROJECT_DIR = work / "checkout"
    git_checkout(pilib.PROJECT_DIR)

    COMPARE.clear()
    COMPARE.update({"ahead_by": 0, "commits": [], "html_url": "https://github.com/owner/repo/compare/x...y"})
    check(run_check() == 0 and not PUSHES, "an install that has the release gets no push")

    behind = [commit('fix: a "quoted" thing (#939)'), commit("chore(deps): b (#2)")]
    COMPARE.update({"ahead_by": 2, "commits": behind})
    check(run_check() == 0 and len(PUSHES) == 1, "an install behind the release gets one push")
    push = PUSHES[0] if PUSHES else {"headers": {}, "body": "", "path": ""}
    check(push["path"] == "/monitoring", f"to monitoring: {push['path']}")
    check(push["headers"].get("Priority") == "high", "the upgrade-action pull request raises the priority")
    check(push["headers"].get("Click", "").endswith("/compare/x...y"), "the push opens the compare page")
    check("\n- #939 Remove Tailscale SSH\n" in push["body"], f"line breaks survive curl's config: {push['body']!r}")
    check("Old one" not in push["body"], "a labelled pull request outside the update is not listed")
    check('a "quoted" thing' in push["body"], "quotes survive curl's config")
    check(pilib.read_stripped(check_script.ANNOUNCED_FILE) == "v2026.12.24", "the tag is recorded")

    check(run_check() == 0 and not PUSHES, "the same release is not pushed twice")
    RELEASES["tag"] = "v2026.12.25"
    check(run_check() == 0 and len(PUSHES) == 1, "the next release is")

    os.environ["NTFY_URL"] = "http://127.0.0.1:9"
    RELEASES["tag"] = "v2026.12.26"
    check(run_check() == 1, "a failed push fails the run")
    check(pilib.read_stripped(check_script.ANNOUNCED_FILE) == "v2026.12.25", "and leaves the release to the next")
    os.environ["NTFY_URL"] = base

    COMPARE.clear()
    check(run_check() == 0 and not PUSHES, "a HEAD GitHub does not know is skipped")
    RELEASES["tag"] = ""
    check(run_check() == 0 and not PUSHES, "a repository without a release is skipped")


test_helpers()
test_summary()
with tempfile.TemporaryDirectory() as tmp:
    test_flow(Path(tmp))
finish()
