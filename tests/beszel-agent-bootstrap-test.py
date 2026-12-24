#!/usr/bin/env python3
"""When scripts/beszel-agent-bootstrap.py fails: the hub that did not take the
sign-in through Authelia, the S3 keys or the ntfy password has to show in its
exit status, which rotate-secret.sh reads. PocketBase's API is a stand-in."""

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
ALERTS = "/api/beszel/user-alerts"
ADMIN = {"user1": "admin"}
RECORDS = {
    "systems": [{"id": "s1", "name": "pi", "status": "up", "users": []}],
    "user_settings": [
        {"id": "u1", "user": "user1", "settings": {"webhooks": ["ntfy://beszel:old@ntfy/monitoring?scheme=http"]}}
    ],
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

    rc, _, log = run(refused=[SYSTEM, ALERTS])
    check(rc == 0 and "WARNING" in log, "refused system access and alerts, which carry no credential, only warn")
    rc, _, _ = run(unreadable=["systems"])
    check(rc == 0, "  and so do systems that cannot be read")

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
        # DISABLE_PASSWORD_AUTH, as compose sets it.
        bootstrap.pilib.container_env_value = lambda *_: "true"
        bootstrap.restart_agent_if_needed = lambda _env: None
        bootstrap.login = lambda *_: "token"
        main()
