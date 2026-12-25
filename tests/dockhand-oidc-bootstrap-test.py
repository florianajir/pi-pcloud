#!/usr/bin/env python3
"""scripts/dockhand-oidc-bootstrap.py against a stand-in for Dockhand: its API, which
wants a session once sign-in is on, and the one table and the files the hook writes."""

import contextlib
import io
import json
import re
import sys
from subprocess import CompletedProcess

from testlib import check, exit_and_stderr, finish, load_script

hook = load_script("dockhand-oidc-bootstrap.py")
hook.wait_for_health = lambda _name: True

SETTINGS = {
    "HOST_NAME": "pi.test",
    "ADMIN_USER": "op",
    "EMAIL": "op@example.com",
    "PASSWORD": "admin-password",
    "TIMEZONE": "Europe/Paris",
}
MASKED = ("clientSecret", "config", "password")


def masked(row):
    return {key: "********" if key in MASKED else value for key, value in row.items()}


class Dockhand:
    """What the hook relies on in Dockhand; <refuse> names one call it answers 500 to,
    <stops_at> one from which it answers nothing any more."""

    def __init__(self, refuse=(), stops_at=(), encrypts=True):
        self.refuse, self.stops_at, self.encrypts = refuse, stops_at, encrypts
        self.stopped = False
        self.auth = {"authEnabled": False, "defaultProvider": "local"}
        self.general = {"defaultTimezone": "UTC"}
        self.users, self.providers, self.channels, self.environments = [], [], [], []
        self.collections = {"/users": self.users, "/auth/oidc": self.providers, "/notifications": self.channels}
        self.bindings, self.sessions, self.files = {}, set(), {}
        self.writes, self.clock = [], 0

    def add_environment(self):
        self.environments.append({"id": len(self.environments) + 1, "name": "local", "timezone": "UTC"})

    def store(self, rows, row_id, body):
        self.clock += 1
        row = next((row for row in rows if row["id"] == row_id), None)
        if row is None:
            row = {"id": len(rows) + 1, "isSso": False}
            rows.append(row)
        row |= body | {"updatedAt": f"2026-01-01T00:00:{self.clock:02}"}
        return row

    def call(self, method, url, headers, body=None):
        path = url.partition("/api")[2]
        session = "".join(headers).partition("dockhand_session=")[2]
        body = None if body is None else json.loads(body)
        self.stopped = self.stopped or (method, path) == self.stops_at
        if self.stopped:
            return 0, ""
        if path == "/auth/logout":
            self.sessions.discard(session)
            return 200, "{}"
        public = path in ("/auth/session", "/auth/providers")
        if self.auth["authEnabled"] and not public and session not in self.sessions:
            return 401, "{}"
        if (method, path) == self.refuse:
            return 500, json.dumps({"error": f"cannot store {body}"})
        if method != "GET":
            self.writes.append((method, path))
        return self.answer(method, path, body)

    def answer(self, method, path, body):
        collection, _, row_id = path.rpartition("/")
        if method == "GET" and path in self.collections:
            return 200, json.dumps([masked(row) for row in self.collections[path]])
        if method == "POST" and path in self.collections:
            return 200, json.dumps(masked(self.store(self.collections[path], None, body)))
        if method == "PUT" and collection in self.collections:
            return 200, json.dumps(masked(self.store(self.collections[collection], int(row_id), body)))
        match method, path.strip("/").split("/"):
            case "GET", ["auth", "session"]:
                found = {"authEnabled": self.auth["authEnabled"]}
            case "GET", ["auth", "providers"]:
                offered = [{"type": "oidc"} for provider in self.providers if provider["enabled"]]
                found = {"providers": offered, "defaultProvider": self.auth["defaultProvider"]}
            case "PUT", ["auth", "settings"]:
                self.auth |= body
                found = self.auth
            case "GET", ["environments"]:
                found = self.environments
            case "GET", ["environments", row_id, "notifications"]:
                found = self.bindings.get(int(row_id), [])
            case ("POST" | "PUT"), ["environments", row_id, "notifications", *_]:
                self.bindings[int(row_id)] = [body]
                found = body
            case "POST", ["environments", row_id, "timezone"]:
                if body["timezone"] == "US/Eastern":
                    return 400, "{}"
                found = self.environments[int(row_id) - 1]
                found["timezone"] = {"Asia/Kolkata": "Asia/Calcutta"}.get(body["timezone"], body["timezone"])
            case "GET", ["settings", "general"]:
                found = self.general
            case "POST", ["settings", "general"]:
                self.general |= body
                found = self.general
        return 200, json.dumps(found)

    def docker(self, *args, input=None):
        command = args[args.index(hook.CONTAINER) + 1 :]
        output = ""
        if command[0] == "cat":
            output = "".join(self.files.get(name, "") for name in command[1:])
        elif command[0] == "tee":
            self.files[command[1]] = input
        elif "INSERT INTO sessions" in input:
            if self.users:
                self.sessions.add(re.search(r"SELECT '([\w-]{40,})'", input)[1])
            output = str(len(self.sessions))
        elif "client_secret" in input:
            output = str(int(self.encrypts))
        return CompletedProcess(args, 0, output, "")


def client_secret(secret):
    if not secret:
        raise LookupError("no OIDC client secret")
    return secret


def run(dockhand, *args, secret="client-secret", ntfy="ntfy-password", **settings):
    """The hook, started with <args>: (its status, its stdout, its stderr, the writes it made)."""
    known = SETTINGS | settings
    hook.docker_curl_status, hook.docker = dockhand.call, dockhand.docker
    hook.get_env_value = hook.pilib.get_env_value = lambda key: known.get(key, "")
    hook.pilib.get_oidc_secret = lambda _client: client_secret(secret)
    hook.pilib.read_env_value_from_file = lambda _path, key: "monitoring" if key.endswith("_TOPIC") else ntfy
    dockhand.writes.clear()
    sys.argv = ["dockhand-oidc-bootstrap.py", *args]
    stdout = io.StringIO()
    with contextlib.redirect_stdout(stdout):
        status, stderr = exit_and_stderr(lambda: sys.exit(hook.main()))
    shown = stdout.getvalue() + stderr
    leaked = [value for value in (secret, ntfy, known["PASSWORD"]) if value and value in shown]
    check(not leaked, f"no run prints a credential: {shown}")
    check(dockhand.stopped or not dockhand.sessions, "every run closes the session it opened")
    return status, stdout.getvalue(), stderr, list(dockhand.writes)


def configured(**settings):
    dockhand = Dockhand()
    dockhand.add_environment()
    run(dockhand, **settings)
    return dockhand


def first_start():
    dockhand = Dockhand()
    status, _, stderr, writes = run(dockhand)
    check(status == 0, f"an empty volume is configured: {stderr}")
    check(
        writes[:2] == [("POST", "/users"), ("PUT", "/auth/settings")] and dockhand.auth["authEnabled"],
        f"  closed to whoever is not signed in before anything else: {writes}",
    )
    account = dockhand.users[0]
    check((account["username"], account["password"]) == ("op", "admin-password"), "  with its local administrator")
    provider = dockhand.providers[0]
    seen = [provider[field] for field in ("issuerUrl", "redirectUri", "adminClaim", "adminValue", "clientSecret")]
    wanted = ["https://auth.pi.test", "https://dockhand.pi.test/api/auth/oidc/callback", "groups", "admin"]
    check(seen == [*wanted, "client-secret"], f"  Authelia's provider: {seen}")
    check(dockhand.auth["defaultProvider"] == "oidc", f"  as the default sign-in: {dockhand.auth}")
    urls = dockhand.channels[0]["config"]["urls"]
    check(urls == ["ntfy://dockhand:ntfy-password@ntfy/monitoring"], f"  and its ntfy channel: {urls}")
    recorded = " ".join(dockhand.files.values())
    check("client-secret" not in recorded and "ntfy-password" not in recorded, "  keeping no secret in its records")
    _, _, _, writes = run(dockhand)
    check(writes == [], f"a second start writes nothing: {writes}")

    status, _, stderr, writes = run(Dockhand(), secret="")
    check(status == 1 and "no OIDC client secret" in stderr, f"a missing client secret fails the hook: {stderr}")
    check(("PUT", "/auth/settings") in writes, f"  once Dockhand is closed: {writes}")
    status, _, _, writes = run(Dockhand(), ADMIN_USER="")
    check((status, writes) == (1, []), f"without ADMIN_USER, no account is made under another name: {writes}")


def environments():
    dockhand = configured()
    zone = dockhand.environments[0]["timezone"]
    check(zone == "Europe/Paris", f"an environment takes TIMEZONE: {zone}")
    bound = dockhand.bindings[1][0]
    check(bound["enabled"] and bound["eventTypes"] == ["container_oom"], f"  and tells ntfy of OOM kills: {bound}")
    check(run(dockhand)[3] == [], "  once")
    dockhand.bindings[1][0]["eventTypes"] = ["container_unhealthy"]
    _, _, _, writes = run(dockhand)
    check(writes == [("PUT", "/environments/1/notifications/1")], f"  again if its events changed: {writes}")

    zone = configured(TIMEZONE="Etc/UTC").general["defaultTimezone"]
    check(zone == "UTC", f"Etc/UTC goes under the name Dockhand takes: {zone}")
    dockhand = configured(TIMEZONE="Asia/Kolkata")
    status, _, stderr, _ = run(dockhand, TIMEZONE="Asia/Kolkata")
    check((status, stderr) == (0, ""), f"a zone Dockhand stores under another name is not a change: {stderr}")
    dockhand = Dockhand()
    dockhand.add_environment()
    status, _, stderr, _ = run(dockhand, TIMEZONE="US/Eastern")
    check(status == 1 and "TIMEZONE" in stderr, f"one it refuses fails the hook: {stderr}")
    check(dockhand.channels and dockhand.bindings, "  which still sets the ntfy channel")


def drift():
    oidc = [("PUT", "/auth/oidc/1")]
    dockhand = configured()
    writes = run(dockhand, secret="rotated")[3]
    check(writes == oidc and dockhand.providers[0]["clientSecret"] == "rotated", f"a rotated client secret: {writes}")
    status, _, _, writes = run(dockhand, secret="")
    check((status, writes) == (1, []), f"one that cannot be read leaves Dockhand's in place: {writes}")
    dockhand.providers[0]["adminValue"] = "everyone"
    writes = run(dockhand, secret="rotated")[3]
    check(writes == oidc and dockhand.providers[0]["adminValue"] == "admin", f"a changed admin group: {writes}")
    dockhand.answer("PUT", "/auth/oidc/1", dockhand.providers[0] | {"clientSecret": "typed by hand"})
    writes = run(dockhand, secret="rotated")[3]
    check(writes == oidc and dockhand.providers[0]["clientSecret"] == "rotated", f"a secret typed over: {writes}")
    dockhand.files.clear()
    check(run(dockhand, secret="rotated")[3] == [*oidc, ("PUT", "/notifications/1")], "lost records are written again")
    writes = run(dockhand, secret="rotated", ntfy="rotated-too")[3]
    urls = dockhand.channels[0]["config"]["urls"]
    check(writes == [("PUT", "/notifications/1")] and "rotated-too" in urls[0], f"a rotated ntfy password: {writes}")
    dockhand.auth["defaultProvider"] = "local"
    writes = run(dockhand, secret="rotated", ntfy="rotated-too")[3]
    check(writes == [("PUT", "/auth/settings")], f"another default sign-in: {writes}")


def failures():
    dockhand = Dockhand(refuse=("POST", "/auth/oidc"))
    status, _, stderr, _ = run(dockhand)
    check(status == 1 and "HTTP 500 to POST /auth/oidc" in stderr, f"a refused write fails the hook: {stderr}")
    status, _, stderr, _ = run(Dockhand(stops_at=("GET", "/notifications")))
    first = stderr.find("HTTP 0 to GET /notifications")
    check(status == 1 and -1 < first < stderr.find("could not close"), f"one that stops is reported first: {stderr}")
    dockhand = Dockhand(encrypts=False)
    status, _, stderr, _ = run(dockhand)
    check(status == 1 and "unencrypted" in stderr, f"so does a client secret stored in clear: {stderr}")
    check(dockhand.files == {}, "  which is not recorded as done")
    dockhand = Dockhand()
    status, _, stderr, _ = run(dockhand, ntfy="")
    check(status == 1 and "NTFY_DOCKHAND_PASSWORD" in stderr, f"so does a missing ntfy password: {stderr}")
    check(dockhand.auth["defaultProvider"] == "oidc", "  once the sign-in is set")


def rotate_password():
    dockhand = configured()
    rotated = {"PASSWORD": "new-password"}
    status, stdout, _, writes = run(dockhand, "rotate-password", **rotated)
    check((status, stdout) == (0, "op\n"), f"a rotation names the account it changed: {status} {stdout!r}")
    check(writes == [("PUT", "/users/1")], f"  and changes no other: {writes}")
    check(dockhand.users[0]["password"] == "new-password", "  which has the new one")

    status, stdout, stderr, writes = run(dockhand, "rotate-password", ADMIN_USER="other", **rotated)
    check((status, stdout, writes) == (1, "", []) and " op" in stderr, f"an account of another name fails it: {stderr}")
    dockhand.store(dockhand.users, None, {"username": "second"})
    status, stdout, stderr, _ = run(dockhand, "rotate-password", **rotated)
    check((status, stdout) == (0, "op\n") and "second" in stderr, f"one more account is only named: {stderr}")
    dockhand.users.pop()
    dockhand.refuse = ("PUT", "/users/1")
    status, stdout, _, _ = run(dockhand, "rotate-password", **rotated)
    check((status, stdout) == (1, ""), f"so does a refused password: {status} {stdout!r}")
    dockhand.users[0]["isSso"] = True
    status, stdout, _, writes = run(dockhand, "rotate-password", **rotated)
    check((status, stdout, writes) == (0, "", []), f"without a local account, it says and changes nothing: {stdout!r}")
    check(run(dockhand, "rotate")[0] == 1, "an unknown command is refused")


def main():
    for case in (first_start, environments, drift, failures, rotate_password):
        case()
    finish()


if __name__ == "__main__":
    main()
