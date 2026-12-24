#!/usr/bin/env python3
"""scripts/uptime-kuma-bootstrap.py: which compose service each container is
filed under (a container it cannot place gets no monitor), which login path it
takes on the events Uptime Kuma announces, what a monitor takes from its group,
which service pauses it, that a second run changes none, and that it fails, once
every other step has run, when Uptime Kuma refuses one."""

import os
import sys
import tempfile
import types
from pathlib import Path

from testlib import ROOT, check, exit_and_stderr, finish, load_script, rendered_compose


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
    services = rendered_compose("all")["services"]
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


class FakeKuma(bootstrap.UptimeKumaBootstrap):
    """An Uptime Kuma with auth on, which takes every call but the one named `refuses`."""

    def __init__(self, refuses, answer, monitors):
        super().__init__("http://kuma.invalid")
        self.refuses, self.answer, self.monitors_before = refuses, answer, monitors
        self.calls = []
        self.added = {}

    def connect(self):
        self.sio.handlers["loginRequired"]()
        self.sio.handlers["monitorList"]({str(m["id"]): m for m in self.monitors_before})

    def public_status_page(self, slug):
        return None

    def _call(self, event, *args, timeout=None):
        name = ""
        if event == "setSettings":
            name = next(key for key in SETTINGS if args[0].get(key) != GENERAL.get(key))
        elif event in ("addNotification", "add", "editMonitor"):
            name = args[0]["name"]
        elif event in ("pauseMonitor", "resumeMonitor"):
            name = args[0]
        call = f"{event} {name}".strip()
        self.calls.append(call)
        if call == self.refuses:
            if isinstance(self.answer, Exception):
                raise self.answer
            return self.answer
        if event == "add":
            self.added[name] = args[0]
        # A name for an id, so that a payload says which group and which tier it points to.
        return {"ok": True, "id": name or 1, "monitorID": name, "data": dict(GENERAL)}


SETTINGS = ("disableAuth", "keepDataPeriodDays")
GENERAL = {"entryPage": "dashboard"}
REFUSAL = {"ok": False, "msg": "refused by Kuma"}
KUMA_COMPOSE = """\
services:
  traefik:
    container_name: pi-traefik
  kavita:
    container_name: pi-kavita
"""


def run_kuma(refuses=None, answer=REFUSAL, monitors=(), compose=KUMA_COMPOSE, resolver="192.0.2.53", **variables):
    """main() against a FakeKuma: (exit status, its log, that Uptime Kuma)."""
    kuma = FakeKuma(refuses, answer, monitors)
    bootstrap.UptimeKumaBootstrap = lambda _: kuma
    bootstrap.resolve_container_ip = lambda _: resolver
    with tempfile.TemporaryDirectory() as tmp:
        project = Path(tmp)
        (project / "compose").mkdir()
        (project / "compose" / "compose-core.yaml").write_text(compose, encoding="utf-8")
        (project / "config" / "ntfy").mkdir(parents=True)
        (project / "config" / "ntfy" / "ntfy.env").write_text("UPTIME_KUMA_ADMIN_PASSWORD=pw\n", encoding="utf-8")
        os.environ.update({
            "PROJECT_DIR": tmp, "ADMIN_USER": "admin", "HOST_NAME": "test.local",
            "ENABLED_SERVICES": "traefik,authelia,pihole,gluetun,system-tools,kavita", **variables,
        })  # fmt: skip
        status, logged = exit_and_stderr(bootstrap.main)
    return status, logged, kuma


def run_main(*args, **kwargs):
    """run_kuma, for the calls made: (exit status, its log, the calls)."""
    status, logged, kuma = run_kuma(*args, **kwargs)
    return status, logged, kuma.calls


SELDOM = {"retry": 3600, "maxretries": 1, "resend": 0}
# (monitor, its group, the service that owns it, the timing it sets itself, the tier it alerts)
MEMBERS = [
    ("traefik", "Core", "traefik", {}, "ntfy-critical"),
    ("route auth", "External Chain", "authelia", {}, "ntfy-high"),
    ("route qbittorrent", "Media & Downloads", "qbittorrent", {}, None),
    ("TLS certificate", "External Chain", "traefik", {"interval": 86400, **SELDOM}, "ntfy-high"),
    ("internet", "Internet", None, {"maxretries": 0}, None),
    ("dns resolution", "Internet", "pihole", {}, None),
    ("vpn public ip", "Internet", "gluetun", {}, None),
    ("backup freshness", "Personal Data", "system-tools", {"interval": 3600, **SELDOM}, "ntfy"),
]


def check_members():
    added = run_kuma()[2].added
    for name, group, _, own, tier in MEMBERS:
        monitor, timing = added[name], {**bootstrap.GROUPS_BY_NAME[group], **own}
        found = [monitor[key] for key in ("parent", "interval", "retryInterval", "maxretries", "resendInterval")]
        wanted = [group, *(timing[key] for key in ("interval", "retry", "maxretries", "resend"))]
        check(found == wanted, f"{name} takes its group's parent and timing, but its own: {found}, not {wanted}")
        alerts = monitor["notificationIDList"]
        check(alerts == ({tier: True} if tier else {}), f"{name} alerts {alerts}, not {tier}")
    alerts = added["Internet"]["notificationIDList"]
    check(alerts == {"ntfy-high": True}, f"a group whose monitors stay silent alerts for them: {alerts}")


def check_pauses():
    """A monitor paused with the wrong service alerts nobody while its own runs."""
    owners = {service for _, _, service, *_ in MEMBERS if service}
    for disabled in (None, *sorted(owners)):
        calls = run_main(ENABLED_SERVICES=",".join(owners - {disabled}))[2]
        paused = [name for name, *_ in MEMBERS if f"pauseMonitor {name}" in calls]
        wanted = [name for name, _, service, *_ in MEMBERS if service and service == disabled]
        check(paused == wanted, f"{disabled or 'no owner'} disabled pauses {paused}, not {wanted}")
    paused = [call for call in run_main(ENABLED_SERVICES="")[2] if call.startswith("pause")]
    check(not paused, f"an unknown list of services pauses none: {paused}")


def check_second_run():
    """An edit restarts a monitor, so an instance that is up to date must get none."""
    first = run_kuma()[2]
    left = {
        name: {**monitor, "id": name, "active": f"pauseMonitor {name}" not in first.calls}
        for name, monitor in first.added.items()
    }
    for why, name, changed, wanted in (
        ("nothing to change", "kavita", {}, []),
        ("a field that drifted", "kavita", {"interval": 1}, ["editMonitor kavita"]),
        ("a pause by hand", "kavita", {"active": False}, ["resumeMonitor kavita"]),
        ("a pause by hand, on a monitor no service owns", "internet", {"active": False}, []),
    ):
        known = {**left, name: {**left[name], **changed}}
        calls = run_main(monitors=known.values())[2]
        written = [call for call in calls if call.startswith(("add ", "edit", "pause", "resume"))]
        check(written == wanted, f"a second run, {why}: {written}, not {wanted}")


# (call refused, what the error names, calls that are then left out)
REFUSALS = [
    ("setSettings disableAuth", "Failed to set disableAuth", []),
    ("setSettings keepDataPeriodDays", "Failed to set keepDataPeriodDays, checkUpdate", []),
    ("addNotification ntfy-critical", "notification 'ntfy-critical'", []),
    ("add traefik", "monitor 'traefik'", []),
    ("add route auth", "monitor 'route auth'", []),
    ("add TLS certificate", "monitor 'TLS certificate'", []),
    ("add internet", "monitor 'internet'", []),
    ("add dns resolution", "monitor 'dns resolution'", []),
    ("add vpn public ip", "monitor 'vpn public ip'", []),
    ("add backup freshness", "monitor 'backup freshness'", []),
    ("addStatusPage", "Homepage status page", ["saveStatusPage"]),
    ("saveStatusPage", "Homepage status page", []),
]


def check_refusals():
    status, logged, every_call = run_main()
    check(status == 0 and "ERROR" not in logged, f"an Uptime Kuma that takes everything: exit {status}, {logged}")
    for refuses, named, left_out in REFUSALS:
        check(refuses in every_call, f"the hook makes the call {refuses}: {every_call}")
        for answer in (REFUSAL, TimeoutError("no answer")):
            status, logged, calls = run_main(refuses, answer)
            errors = [line for line in logged.splitlines() if "ERROR: " in line]
            check(status == 1, f"{refuses} answered {answer!r} fails the hook: exit {status}")
            check(len(errors) == 1 and named in errors[0], f"  with one error, which names it: {errors}")
            wanted = [call for call in every_call if call not in left_out]
            check(calls == wanted, f"  once the other steps have run: {sorted(set(wanted) ^ set(calls))}")

    for refuses, named in (
        ("addDockerHost", "Failed to save the Docker host"),
        ("add pi-pcloud", "Failed to ensure group 'pi-pcloud'"),
        ("add Core", "Failed to ensure group 'Core'"),
    ):
        status, logged, calls = run_main(refuses)
        check(status == 1 and named in logged, f"{refuses}, refused: exit {status}, {logged}")
        check(calls[-1] == refuses, f"  and stops there, since the monitors need it: {calls[-1]}")

    status, logged, calls = run_main("getSettings")
    check(status == 1 and "Failed to set disableAuth" in logged, f"settings that cannot be read: {status}, {logged}")
    written = [call for call in calls if call.startswith("setSettings")]
    check(not written, f"  and none is written over them: {written}")

    known = [{"id": 7, "name": "kavita", "active": True}]
    for refuses, named, variables in (
        ("editMonitor kavita", "Failed to ensure monitor 'kavita'", {}),
        ("pauseMonitor 7", "Failed to pause monitor 'kavita'", {"ENABLED_SERVICES": "traefik"}),
    ):
        status, logged, calls = run_main(refuses, monitors=known, **variables)
        check(refuses in calls and status == 1 and named in logged, f"{refuses}, refused: exit {status}, {logged}")
        check(calls[-1] == "saveStatusPage", f"  once the other steps have run: {calls[-1]}")


def check_what_is_missing():
    for why, named, arguments in (
        ("a Pi-hole that does not resolve", "pi-pihole did not resolve", {"resolver": ""}),
        ("no HOST_NAME", "HOST_NAME is not set", {"HOST_NAME": ""}),
        ("no container in the compose files", "No container names found", {"compose": "services:\n"}),
    ):
        status, logged, calls = run_main(**arguments)
        check(status == 1 and named in logged, f"{why} leaves monitors out, and fails: exit {status}, {logged}")
        check(calls[-1] == "saveStatusPage", f"  once the other steps have run: {calls[-1]}")

    unmapped = KUMA_COMPOSE + "  novel:\n    container_name: pi-novel\n"
    for why, arguments in (
        ("a container mapped to no group", {"compose": unmapped}),
        ("an unknown list of services", {"ENABLED_SERVICES": ""}),
    ):
        status, logged, _ = run_main(**arguments)
        check(status == 0 and "WARNING" in logged, f"{why} has a fallback, and only warns: exit {status}, {logged}")


def main():
    check_container_services()
    check_container_services_of_the_stack()
    check_login_wait()
    check_login_paths()
    check_members()
    check_pauses()
    check_second_run()
    check_refusals()
    check_what_is_missing()
    finish()


if __name__ == "__main__":
    main()
