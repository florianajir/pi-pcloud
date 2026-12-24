#!/usr/bin/env python3
"""When scripts/beszel-agent-bootstrap.py fails: the hub that did not take the
sign-in through Authelia, the S3 keys, the ntfy password or an alert has to show
in its exit status, which rotate-secret.sh reads; and which alerts it writes.
PocketBase's API is a stand-in."""

import copy
import sys
import tempfile
from pathlib import Path

from testlib import check, exit_and_stderr, finish, load_script

bootstrap = load_script("beszel-agent-bootstrap.py")

SIGN_IN = "/api/collections/users"
SETTINGS = "/api/settings"
USER_SETTINGS = "/api/collections/user_settings/records"
WEBHOOK = f"{USER_SETTINGS}/u1"
SYSTEM = "/api/collections/systems/records/s1"
ALERTS = "/api/collections/alerts/records"
ADMIN = {"user1": "admin"}
CREDENTIALS = "EMAIL=me@example.com\nPASSWORD=pw\n"
OVERWRITE = "BESZEL_TEMP_ALERT_OVERWRITE=true\n"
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
    bootstrap.pilib.get_oidc_secret = lambda *_: oidc_secret
    rc, log = exit_and_stderr(lambda: sys.exit(bootstrap.main()))
    return rc, written, log


class AlertsHub:
    """A hub with two systems, one admin and one other account."""

    def __init__(self, alerts):
        self.alerts = alerts
        self.sent = []

    def records(self, collection, **_):
        return {
            "systems": [{"id": "s1"}, {"id": "s2"}],
            "users": [{"id": "user1", "role": "admin"}, {"id": "user2", "role": "user"}],
            "alerts": self.alerts,
        }[collection]

    def send(self, method, path, payload):
        self.sent.append((method, path, payload))


def alerts_sent(alerts, env=""):
    """What the hook writes to a hub that has these alerts, with these lines in .env."""
    bootstrap.pilib.ENV_FILE.write_text(CREDENTIALS + env)
    hub = AlertsHub(alerts)
    exit_and_stderr(lambda: bootstrap.configure_resource_alerts(hub))
    bootstrap.pilib.ENV_FILE.write_text(CREDENTIALS)
    return hub.sent


def check_alerts():
    # docs/MONITORING.md's table.
    documented = {"Temperature": (70, 5), "CPU": (90, 5), "Memory": (90, 5), "Disk": (85, 5)}
    wanted = [
        {"user": "user1", "system": system, "name": name, "value": value, "min": minutes}
        for system in ("s1", "s2")
        for name, (value, minutes) in documented.items()
    ]

    def order(alert):
        return alert["system"], alert["name"]

    sent = alerts_sent([])
    created = [payload for method, path, payload in sent if (method, path) == ("POST", ALERTS)]
    check(len(created) == len(sent), f"missing alerts are created: {sent}")
    check(sorted(created, key=order) == sorted(wanted, key=order), f"  for the admin, on every system: {created}")

    in_place = [{"id": f"a{number}", **alert} for number, alert in enumerate(wanted)]
    for env in ("", OVERWRITE):
        check(alerts_sent(in_place, env) == [], f"alerts already in place are not written again {env}")

    edited = copy.deepcopy(in_place)
    edited[1]["value"] = 95
    check(alerts_sent(edited) == [], "a value edited in the UI is kept")
    sent = alerts_sent(edited, OVERWRITE)
    check(sent == [("PATCH", f"{ALERTS}/a1", {"value": 90, "min": 5})], f"  unless told to overwrite it: {sent}")

    sent = alerts_sent(in_place, f"{OVERWRITE}BESZEL_TEMP_ALERT_VALUE=65.5\nBESZEL_TEMP_ALERT_MIN=ten\n")
    values = [payload for _, _, payload in sent]
    check(values == [{"value": 65.5, "min": 5}] * 2, f"the temperature follows .env, where it is a number: {values}")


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

    check_alerts()
    finish()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp:
        bootstrap.pilib.ENV_FILE = Path(tmp) / ".env"
        bootstrap.pilib.ENV_FILE.write_text(CREDENTIALS)
        bootstrap.NTFY_ENV_FILE = Path(tmp) / "ntfy.env"
        bootstrap.NTFY_ENV_FILE.write_text("NTFY_BESZEL_PASSWORD=rotated\nNTFY_BESZEL_TOPIC=monitoring\n")
        bootstrap.AGENT_ENV_FILE = Path(tmp) / "agent.env"
        bootstrap.AGENT_ENV_FILE.write_text("TOKEN=token\nKEY=key\n")
        bootstrap.pilib.wait_for_container = bootstrap.pilib.wait_for_health = lambda *_: True
        # DISABLE_PASSWORD_AUTH, as compose sets it.
        bootstrap.pilib.container_env_value = lambda *_: "true"
        bootstrap.restart_agent_if_needed = lambda _env: None
        bootstrap.login = lambda *_: "token"
        main()
