#!/usr/bin/env python3
"""scripts/uptime-kuma-bootstrap.py: which compose service each container is
filed under (a container it cannot place gets no monitor), and which login path
it takes on the events Uptime Kuma announces."""

import sys
import tempfile
import types
from pathlib import Path

from testlib import check, exit_and_stderr, finish, load_script


class FakeClient:
    """socketio.Client, which is installed only in the bootstrap's image."""

    def __init__(self, **_):
        self.handlers = {}

    def on(self, event, handler):
        self.handlers[event] = handler


socketio = types.ModuleType("socketio")
socketio.Client = FakeClient
sys.modules.setdefault("socketio", socketio)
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


def announced_by(*events):
    """A client after the server sent these events, through its registered handlers."""
    api = bootstrap.UptimeKumaBootstrap("http://kuma.invalid")
    for event in events:
        api.sio.handlers[event]()
    return api


REFUSED = {"ok": False, "msg": "authIncorrectCreds", "msgi18n": True}


def login_calls(api, login_answer):
    """The calls setup_or_login makes when Kuma answers the login with login_answer
    (raised if it is an exception), its exit status and its log."""
    calls = []

    def call(event, *_, **__):
        calls.append(event)
        if event == "login" and isinstance(login_answer, Exception):
            raise login_answer
        return login_answer if event == "login" else {"ok": True}

    api._call = call
    api.wait_ready = lambda: calls.append("wait_ready")
    status, logged = exit_and_stderr(lambda: api.setup_or_login("admin", "password"))
    return calls, status, logged


# (events announced, login answer, mode, calls made, exit status, reset hint, why)
LOGIN_PATHS = [
    (("autoLogin",), REFUSED, "auto", ["wait_ready"], 0, False,
        "auth disabled never tries the password, which may have drifted"),
    (("setup", "loginRequired"), {"ok": True}, "setup", ["setup", "login", "wait_ready"], 0, False,
        "a fresh instance gets its admin, then signs in on the same connection"),
    (("loginRequired",), {"ok": True}, "login", ["login", "wait_ready"], 0, False, "auth enabled signs in"),
    (("loginRequired",), REFUSED, "login", ["login"], 1, True,
        "a refused password stops the bootstrap, saying how to reset it"),
    (("loginRequired",), {"ok": False, "msg": "Too frequently, try again later."}, "login", ["login"], 1, False,
        "the rate limiter is no wrong password"),
    (("loginRequired",), {"tokenRequired": True}, "login", ["login"], 1, False, "nor is a 2FA prompt"),
    (("loginRequired",), TimeoutError("Timeout waiting for login response"), "login", ["login"], 1, False,
        "nor a login that never answers"),
]


def check_login_paths():
    check(announced_by().login_mode is None, "nothing announced yet is no mode, however long it takes")
    for events, answer, mode, expected, expected_status, hint, why in LOGIN_PATHS:
        api = announced_by(*events)
        check(api.login_mode == mode, f"{events}: mode {api.login_mode}, not {mode}")
        check(api.auth_already_disabled() == (mode == "auto"), f"{events}: auth disabled only after autoLogin")
        calls, status, logged = login_calls(api, answer)
        check(calls == expected and status == expected_status, f"{why}: {calls}, exit {status}")
        check(("reset-password" in logged) == hint, f"{why}: reset hint {not hint}: {logged}")


def main():
    check_container_services()
    check_login_paths()
    finish()


if __name__ == "__main__":
    main()
