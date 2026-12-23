#!/usr/bin/env python3
"""When scripts/beszel-agent-bootstrap.py fails: the hub that did not take the
S3 keys or the ntfy password has to show in its exit status, which
rotate-secret.sh reads. PocketBase's API is a stand-in."""

import copy
import sys
import tempfile
from pathlib import Path

from testlib import check, exit_and_stderr, finish, load_script

bootstrap = load_script("beszel-agent-bootstrap.py")

SETTINGS = "/api/settings"
USER_SETTINGS = "/api/collections/user_settings/records"
WEBHOOK = f"{USER_SETTINGS}/u1"
SYSTEM = "/api/collections/systems/records/s1"
ALERTS = "/api/beszel/user-alerts"
RECORDS = {
    "systems": [{"id": "s1", "name": "pi", "status": "up", "users": []}],
    "user_settings": [
        {"id": "u1", "user": "user1", "settings": {"webhooks": ["ntfy://beszel:old@ntfy/monitoring?scheme=http"]}}
    ],
}


def run(refused=(), unreadable=(), empty=(), users=("user1",)):
    """main_passwordless() on an install that already has its agent's
    credentials: its status, the paths written to and the log."""
    written = []

    def records(_hub, collection, **_):
        if collection in unreadable:
            raise bootstrap.CurlError([], 22, "HTTP 500")
        if collection == "users":
            return [{"id": user} for user in users]
        # A copy: the bootstrap edits the records it patches.
        return [] if collection in empty else copy.deepcopy(RECORDS[collection])

    def send(_hub, _method, path, _payload):
        written.append(path)
        if path in refused:
            raise bootstrap.CurlError([], 22, "HTTP 400")
        return {"id": "u1", "settings": {}}

    bootstrap.Hub.records, bootstrap.Hub.send = records, send
    rc, log = exit_and_stderr(lambda: sys.exit(bootstrap.main_passwordless(agent_env, "me@example.com", "pw")))
    return rc, written, log


def main():
    everything = {SETTINGS, SYSTEM, WEBHOOK, ALERTS}

    rc, written, log = run()
    check(rc == 0 and set(written) == everything, f"a hub that takes everything succeeds: {rc} {written}")
    check("ERROR" not in log and "WARNING" not in log, f"  with nothing to report: {log}")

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
    check(USER_SETTINGS not in written, f"settings a user already has are not created again: {written}")
    rc, written, _ = run(empty=["user_settings"])
    ours = [path for path in written if path.startswith(USER_SETTINGS)]
    check(rc == 0 and ours == [USER_SETTINGS, WEBHOOK], f"a user with no settings gets them, then the webhook: {ours}")
    rc, _, _ = run(empty=["user_settings"], refused=[USER_SETTINGS])
    check(rc == 1, "  and settings the hub refuses fail the hook")
    rc, written, _ = run(users=["user1", "user2"], refused=[USER_SETTINGS])
    check(rc == 1 and WEBHOOK in written, f"  once the other users have their webhook: {written}")

    rc, _, log = run(refused=[SYSTEM, ALERTS])
    check(rc == 0 and "WARNING" in log, "refused system access and alerts, which carry no credential, only warn")
    rc, _, _ = run(unreadable=["systems"])
    check(rc == 0, "  and so do systems that cannot be read")

    finish()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp:
        bootstrap.pilib.ENV_FILE = Path(tmp) / ".env"
        bootstrap.NTFY_ENV_FILE = Path(tmp) / "ntfy.env"
        bootstrap.NTFY_ENV_FILE.write_text("NTFY_BESZEL_PASSWORD=rotated\nNTFY_BESZEL_TOPIC=monitoring\n")
        agent_env = bootstrap.AgentEnv(Path(tmp) / "agent.env")
        agent_env.path.write_text("TOKEN=token\nKEY=key\n")
        bootstrap.restart_agent_if_needed = lambda _env: None
        bootstrap.login = lambda *_: "token"
        main()
