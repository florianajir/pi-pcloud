#!/usr/bin/env python3
"""scripts/uptime-kuma-bootstrap.py: which compose service each container is
filed under (a container it cannot place gets no monitor), and which login path
it takes on the events Uptime Kuma announces."""

import json
import os
import subprocess
import sys
import tempfile
import types
from pathlib import Path

from testlib import ROOT, check, exit_and_stderr, finish, load_script


class FakeClient:
    """socketio.Client, which is installed only in the bootstrap's image."""

    def __init__(self, **_):
        self.handlers = {}

    def on(self, event, handler):
        self.handlers[event] = handler


socketio = types.ModuleType("socketio")
socketio.Client = FakeClient
sys.modules["socketio"] = socketio
bootstrap = load_script("uptime-kuma-bootstrap.py")

COMPOSE = """\
x-defaults: &defaults
  restart: unless-stopped
  lookalike:
    container_name: pi-lookalike

services:
  plain:
    container_name: pi-plain
  anchored: &anchored
    <<: *defaults
    container_name: pi-anchored
  commented:  # a note
    container_name: pi-commented  # another
  nameless:
    image: example/nameless:1

volumes:
  data:
"""


def check_container_services():
    with tempfile.TemporaryDirectory() as tmp:
        (Path(tmp) / "compose").mkdir()
        (Path(tmp) / "compose" / "compose-core.yaml").write_text(COMPOSE, encoding="utf-8")
        found = bootstrap.container_services_from_compose(tmp)
    check(found.get("pi-plain") == "plain", f"a plain service key: {found}")
    check(found.get("pi-anchored") == "anchored", f"a key carrying an anchor: {found}")
    check(found.get("pi-commented") == "commented", f"a key followed by a comment: {found}")
    check("pi-lookalike" not in found, f"a key under an x- block is no service: {found}")
    check(list(found) == ["pi-plain", "pi-anchored", "pi-commented"], f"in file order: {list(found)}")


def check_container_services_of_the_stack():
    """The line parser finds the containers compose renders."""
    compose = ["docker", "compose", "--env-file", "/dev/null", "-f", str(ROOT / "compose.yaml")]
    render = subprocess.run(
        [*compose, "config", "--format", "json", "--no-env-resolution"],
        env={**os.environ, "COMPOSE_PROFILES": "all", "DATA_LOCATION": "/nonexistent/uptime-kuma-test"},
        capture_output=True,
        text=True,
    )
    check(render.returncode == 0, f"compose.yaml renders: {render.stderr}")
    if render.returncode != 0:
        return
    services = json.loads(render.stdout)["services"]
    rendered = {spec["container_name"]: name for name, spec in services.items() if "container_name" in spec}
    parsed = bootstrap.container_services_from_compose(str(ROOT))
    check(bool(rendered), "the render names containers")
    differing = sorted(parsed.items() ^ rendered.items())
    check(not differing, f"the parser and the render disagree on: {differing}")


def announced_by(*events):
    """A client after the server sent these events, through its registered handlers."""
    api = bootstrap.UptimeKumaBootstrap("http://kuma.invalid")
    for event in events:
        api.sio.handlers[event]()
    return api


REFUSED = {"ok": False, "msg": "authIncorrectCreds", "msgi18n": True}


def login_calls(api, need_setup, login_answer):
    """The calls setup_or_login makes when Kuma answers needSetup with need_setup and
    the login with login_answer (raised if it is an exception), its exit status and its log."""
    calls = []
    answers = {"needSetup": need_setup, "setup": {"ok": True}, "login": login_answer}

    def call(event, *_, **__):
        calls.append(event)
        if isinstance(answers[event], Exception):
            raise answers[event]
        return answers[event]

    api._call = call
    api.wait_ready = lambda: calls.append("wait_ready")
    status, logged = exit_and_stderr(lambda: api.setup_or_login("admin", "password"))
    return calls, status, logged


# (event announced, setup needed, login answer, calls made, exit status, reset hint, why)
LOGIN_PATHS = [
    ("autoLogin", False, REFUSED, ["wait_ready"], 0, False,
        "auth disabled never tries the password, which may have drifted"),
    ("loginRequired", True, {"ok": True}, ["needSetup", "setup", "login", "wait_ready"], 0, False,
        "a fresh instance gets its admin, then signs in on the same connection"),
    ("loginRequired", False, {"ok": True}, ["needSetup", "login", "wait_ready"], 0, False,
        "auth enabled signs in"),
    ("loginRequired", False, REFUSED, ["needSetup", "login"], 1, True,
        "a refused password stops the bootstrap, saying how to reset it"),
    ("loginRequired", False, {"ok": False, "msg": "Too frequently, try again later."},
        ["needSetup", "login"], 1, False, "the rate limiter is no wrong password"),
    ("loginRequired", False, {"tokenRequired": True}, ["needSetup", "login"], 1, False,
        "nor is a 2FA prompt"),
    ("loginRequired", False, TimeoutError("Timeout waiting for login response"), ["needSetup", "login"], 1,
        False, "nor a login that never answers"),
]


def check_login_wait():
    bootstrap.LOGIN_WAIT_SECONDS = 0
    status, logged = exit_and_stderr(announced_by()._wait_for_login_mode)
    check(status == 1 and "neither autoLogin nor loginRequired" in logged,
        f"silence past the ceiling fails the bootstrap, never guesses a mode: exit {status}, {logged}")
    status, _ = exit_and_stderr(announced_by("autoLogin")._wait_for_login_mode)
    check(status == 0, f"an announced mode ends the wait: exit {status}")


def check_login_paths():
    check(announced_by().login_mode is None, "nothing announced yet is no mode, however long it takes")
    for event, need_setup, answer, expected, expected_status, hint, why in LOGIN_PATHS:
        api = announced_by(event)
        mode = "auto" if event == "autoLogin" else "login"
        check(api.login_mode == mode, f"{event}: mode {api.login_mode}, not {mode}")
        check(api.auth_already_disabled() == (mode == "auto"), f"{event}: auth disabled only after autoLogin")
        calls, status, logged = login_calls(api, need_setup, answer)
        check(calls == expected and status == expected_status, f"{why}: {calls}, exit {status}")
        check(("reset-password" in logged) == hint, f"{why}: reset hint {not hint}: {logged}")


def main():
    check_container_services()
    check_container_services_of_the_stack()
    check_login_wait()
    check_login_paths()
    finish()


if __name__ == "__main__":
    main()
