#!/usr/bin/env python3
"""When scripts/beszel-agent-bootstrap.py fails: the hub that did not take the
sign-in through Authelia, the S3 keys, the ntfy password or an alert has to show
in its exit status, which rotate-secret.sh reads; and which alerts it writes.
PocketBase's API is a stand-in."""

import contextlib
import copy
import io
import os
import re
import runpy
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from testlib import ROOT, check, exit_and_stderr, finish, load_script, rendered_compose

bootstrap = load_script("beszel-agent-bootstrap.py")

SIGN_IN = "/api/collections/users"
SETTINGS = "/api/settings"
USER_SETTINGS = "/api/collections/user_settings/records"
WEBHOOK = f"{USER_SETTINGS}/u1"
SYSTEM = "/api/collections/systems/records/s1"
ALERTS = "/api/collections/alerts/records"
ADMIN = {"user1": "admin"}
RECORDS = {
    "systems": [{"id": "s1", "name": "pi", "status": "up", "users": []}],
    "user_settings": [
        {"id": "u1", "user": "user1", "settings": {"webhooks": ["ntfy://beszel:old@ntfy/monitoring?scheme=http"]}}
    ],
    "alerts": [],
}


def run(refused=(), unreadable=(), empty=(), users=ADMIN, offers_sign_in=True, oidc_secret="secret"):
    """main() on an install that already has its agent's credentials: its
    status, the paths written to and the log. The hub offers the sign-in it took,
    unless `offers_sign_in` is False."""
    written = []
    auth_methods = {}

    def get(_hub, _path, **_):
        return auth_methods

    def records(_hub, collection, **_):
        if collection in unreadable:
            raise bootstrap.CurlError([], 22, "HTTP 500")
        if collection == "users":
            return [{"id": user, "role": role} for user, role in users.items()]
        # A copy: the bootstrap edits the records it patches.
        return [] if collection in empty else copy.deepcopy(RECORDS[collection])

    def send(_hub, _method, path, payload):
        written.append(path)
        if path in refused:
            raise bootstrap.CurlError([], 22, "HTTP 400")
        if path == SIGN_IN and offers_sign_in:
            auth_methods.update(payload)
        return {"id": "u1", "settings": {}}

    bootstrap.Hub.get, bootstrap.Hub.records, bootstrap.Hub.send = get, records, send
    bootstrap.pilib.authelia_secret = lambda _file: oidc_secret
    rc, log = exit_and_stderr(lambda: sys.exit(bootstrap.main()))
    return rc, written, log


def check_first_start():
    """The agent's credentials on a hub nobody has set up yet."""
    collections = {"users": [{"id": "user1", "email": "me@example.com"}], "universal_tokens": [], "systems": []}
    sent = []
    hub = SimpleNamespace(
        records=lambda name, **_: collections[name],
        get=lambda path: {"/api/beszel/getkey": {"key": "the hub's"}}[path],
        send=lambda *call: sent.append(call),
    )
    stand_ins = mock.patch.multiple(bootstrap, Hub=lambda _token: hub, finish_bootstrap=lambda *_: 0)
    with tempfile.TemporaryDirectory() as tmp, stand_ins:
        agent_env = bootstrap.AgentEnv(Path(tmp) / "agent")
        for start in ("first", "second"):
            status, log = exit_and_stderr(lambda: sys.exit(bootstrap.bootstrap_agent(agent_env, "me@example.com", "")))
            check(status == 0, f"the {start} start gives the agent its credentials: {log}")
        token, key = agent_env.get("TOKEN"), agent_env.get("KEY")
    created = ("POST", "/api/collections/universal_tokens/records", {"user": "user1", "token": token})
    check(sent == [created], f"  one token, the user's: {sent}")
    check(key == "the hub's", f"  and the hub's key: {key}")


def alerts_sent(alerts, **env):
    """What the hook writes to a hub of two systems that has these alerts, with
    these values in .env."""
    collections = {
        "systems": [{"id": "s1"}, {"id": "s2"}],
        "users": [{"id": "user1", "role": "admin"}, {"id": "user2", "role": "user"}],
        "alerts": alerts,
    }
    sent = []
    hub = SimpleNamespace(records=lambda name, **_: collections[name], send=lambda *call: sent.append(call))
    with mock.patch.object(bootstrap, "get_env_value", lambda key: env.get(key, "")):
        taken, log = exit_and_stderr(lambda: sys.exit(not bootstrap.configure_resource_alerts(hub)))
    check(not taken, f"a hub that takes its alerts succeeds: {log}")
    return sent


def check_alerts():
    table = (ROOT / "docs/MONITORING.md").read_text(encoding="utf-8")
    documented = re.findall(r"^\| (\w+) \| .*?(\d+)(?:%| °C) \| .*?(\d+) min \|$", table, re.MULTILINE)
    check(len(documented) == 4, f"docs/MONITORING.md gives the four thresholds: {documented}")
    wanted = [
        {"user": "user1", "system": system, "name": name, "value": int(value), "min": int(minutes)}
        for system in ("s1", "s2")
        for name, value, minutes in documented
    ]

    sent = alerts_sent([])
    created = len(sent) == len(wanted) and all(("POST", ALERTS, alert) in sent for alert in wanted)
    check(created, f"the admin gets the documented alerts, on every system: {sent}")

    overwrite = {"BESZEL_TEMP_ALERT_OVERWRITE": "true"}
    in_place = [{"id": f"{alert['system']}-{alert['name']}", **alert} for alert in wanted]
    check(alerts_sent(in_place, **overwrite) == [], "alerts already in place are not written again")

    edited = [alert | {"value": 95} if alert["id"] == "s1-CPU" else alert for alert in in_place]
    check(alerts_sent(edited) == [], "a value edited in the UI is kept")
    sent = alerts_sent(edited, **overwrite)
    check(sent == [("PATCH", f"{ALERTS}/s1-CPU", {"value": 90, "min": 5})], f"  unless told to overwrite it: {sent}")

    for minutes in ("ten", "nan", "inf", "-5"):
        sent = alerts_sent(in_place, BESZEL_TEMP_ALERT_VALUE="65.5", BESZEL_TEMP_ALERT_MIN=minutes, **overwrite)
        values = [payload for _, _, payload in sent]
        followed = values == [{"value": 65.5, "min": 5}] * 2
        check(followed, f"the temperature follows .env, but its minutes not when {minutes}: {values}")


def assistant(**env):
    """What config/system-tools/app.py defines when it starts with this
    environment. FastAPI, which only its image has, is a stand-in."""
    fastapi = {"fastapi": mock.MagicMock(), "fastapi.responses": mock.MagicMock()}
    with mock.patch.dict(sys.modules, fastapi), mock.patch.dict(os.environ, env, clear=True):
        return runpy.run_path(str(ROOT / "config/system-tools/app.py"))


def check_assistant_thresholds():
    """The assistant's `anomalies` topic calls abnormal what the default alerts
    push to the phone."""
    alerts = bootstrap.resource_alerts()
    wanted = {
        constant: alerts[name]["value"]
        for constant, name in (("DISK_PCT", "Disk"), ("MEMORY_PCT", "Memory"), ("TEMP_C", "Temperature"))
    }
    table = (ROOT / "docs/AI.md").read_text(encoding="utf-8")
    rows = re.findall(r"^\| \w+ \| `(\w+)`: (\d+)(?:%| °C)", table, re.MULTILINE)
    documented = {constant: int(value) for constant, value in rows}

    for source, values in (("app.py", assistant()), ("docs/AI.md", documented)):
        ours = {constant: values.get(constant) for constant in wanted}
        check(ours == wanted, f"{source} gives the assistant Beszel's default thresholds, {wanted}: {ours}")


def check_assistant_temperature():
    """`anomalies` judges by the variable that moves Beszel's temperature alert,
    read as the hook reads it."""
    for value in ("", "0", "65.5", "ten", "nan", "inf", "-5"):
        in_env = mock.patch.object(bootstrap, "get_env_value", {"BESZEL_TEMP_ALERT_VALUE": value}.get)
        with in_env, contextlib.redirect_stderr(io.StringIO()):
            wanted = bootstrap.resource_alerts()["Temperature"]["value"]
        ours = assistant(BESZEL_TEMP_ALERT_VALUE=value)["TEMP_C"]
        check(ours == wanted, f"'{value}' gives the assistant Beszel's threshold, {wanted}: {ours}")

    with mock.patch.dict(os.environ, BESZEL_TEMP_ALERT_VALUE="65.5"):
        environment = rendered_compose("system-tools")["services"]["system-tools"]["environment"]
    with tempfile.TemporaryDirectory() as hostfs:
        sensor = Path(hostfs, "sys/class/thermal/thermal_zone0/temp")
        sensor.parent.mkdir(parents=True)
        # Without DOCKER_SOCK, it would ask this machine's Docker.
        app = assistant(**environment | {"HOSTFS": hostfs, "DOCKER_SOCK": f"{hostfs}/docker.sock"})
        for reading, abnormal in ((65400, False), (65500, True)):
            sensor.write_text(f"{reading}\n")
            anomalies = app["topic_anomalies"]()
            found = "(threshold 65.5C)" in anomalies
            check(found == abnormal, f"compose hands on a threshold of 65.5, for {reading / 1000}C: {anomalies}")


def main():
    others = {SETTINGS, SYSTEM, WEBHOOK, ALERTS}
    everything = {SIGN_IN, *others}

    rc, written, log = run()
    check(rc == 0 and set(written) == everything, f"a hub that takes everything succeeds: {rc} {written}")
    check("ERROR" not in log and "WARNING" not in log, f"  with nothing to report: {log}")

    for problem, hub in (
        ("a sign-in the hub refuses", {"refused": [SIGN_IN]}),
        ("a sign-in the hub takes but does not offer", {"offers_sign_in": False}),
        ("a client secret that cannot be read", {"oidc_secret": ""}),
    ):
        rc, written, log = run(**hub)
        check(rc == 1, f"{problem} fails the hook")
        check("ERROR" in log and "Authelia" in log, f"  which the log names: {log}")
        check(others <= set(written), f"  once its other steps have run: {written}")

    rc, written, log = run(refused=[SETTINGS])
    check(rc == 1, "refused PocketBase settings, which carry the S3 keys, fail the hook")
    check("PocketBase settings" in log, f"  which the log names: {log}")
    check(set(written) == everything, f"  once its other steps have run: {written}")

    rc, written, log = run(refused=[WEBHOOK])
    check(rc == 1, "a refused webhook, which carries the ntfy password, fails the hook")
    check("ntfy webhook" in log, f"  which the log names: {log}")
    check(ALERTS in written, f"  once the alerts are set: {written}")

    with mock.patch.object(bootstrap, "NTFY_ENV_FILE", Path("/nonexistent/ntfy.env")):
        rc, written, log = run()
    check(rc == 1 and "ERROR: NTFY_BESZEL_PASSWORD not found" in log, f"so does a missing ntfy password: {log}")
    check(set(written) == everything - {WEBHOOK}, f"  once every other step has run: {written}")

    rc, written, _ = run(unreadable=["user_settings"])
    check(rc == 1 and ALERTS in written, f"so do webhooks that cannot be read: {written}")

    rc, written, _ = run()
    check(USER_SETTINGS not in written, f"settings an admin already has are not created again: {written}")
    rc, written, _ = run(empty=["user_settings"])
    ours = [path for path in written if path.startswith(USER_SETTINGS)]
    check(rc == 0 and ours == [USER_SETTINGS, WEBHOOK], f"an admin with none gets settings, then the webhook: {ours}")
    rc, _, _ = run(empty=["user_settings"], refused=[USER_SETTINGS])
    check(rc == 1, "  and settings the hub refuses fail the hook")
    rc, written, _ = run(users={"user1": "admin", "user2": "admin"}, refused=[USER_SETTINGS])
    check(rc == 1 and WEBHOOK in written, f"  once the other admins have their webhook: {written}")
    rc, written, _ = run(users={"user1": "admin", "user2": "user"})
    check(rc == 0 and USER_SETTINGS not in written, f"an account that is no admin gets no settings: {written}")
    rc, written, log = run(users={"user1": "user"})
    check(WEBHOOK not in written, f"  nor the webhook in those it has: {written}")
    check(rc == 1 and "no admin" in log, f"  and a hub with no admin to notify fails the hook: {log}")

    rc, written, log = run(refused=[ALERTS])
    check(rc == 1 and "CPU alert" in log, f"a refused alert fails the hook, which the log names: {log}")
    check(written.count(ALERTS) == 4, f"  once the others are tried: {written}")
    rc, _, log = run(unreadable=["alerts"])
    check(rc == 1 and "resource alerts" in log, f"  and so do alerts that cannot be read: {log}")
    rc, written, _ = run(empty=["systems"])
    check(rc == 0 and ALERTS not in written, f"a hub whose agent has not connected yet has none to set: {written}")
    rc, _, log = run(refused=[SYSTEM])
    check(rc == 0 and "WARNING" in log, "refused system access only warns")

    check_first_start()
    check_alerts()
    check_assistant_thresholds()
    check_assistant_temperature()
    finish()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp:
        bootstrap.pilib.ENV_FILE = Path(tmp) / ".env"
        bootstrap.pilib.ENV_FILE.write_text("EMAIL=me@example.com\nPASSWORD=pw\n")
        bootstrap.NTFY_ENV_FILE = Path(tmp) / "ntfy.env"
        bootstrap.NTFY_ENV_FILE.write_text("NTFY_BESZEL_PASSWORD=rotated\nNTFY_BESZEL_TOPIC=monitoring\n")
        bootstrap.AGENT_ENV_FILE = Path(tmp) / "agent.env"
        bootstrap.AGENT_ENV_FILE.write_text("TOKEN=token\nKEY=key\n")
        bootstrap.pilib.wait_for_container = bootstrap.pilib.wait_for_health = lambda *_: True
        bootstrap.restart_agent_if_needed = lambda _env: None
        bootstrap.login = lambda *_: "token"
        main()
