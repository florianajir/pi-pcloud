#!/usr/bin/env python3
"""What scripts/yuvomi-bootstrap.py asks of Yuvomi and writes to it. A stand-in
answers the requests as Yuvomi does; tests/first-accounts.py checks on CI's
stack that the account it makes is then linked to Authelia."""

import json

from testlib import check, exit_and_stderr, finish, load_script

bootstrap = load_script("yuvomi-bootstrap.py")
bootstrap.wait_for_health = lambda _container: True
SETTINGS = {
    "ADMIN_USER": "alice",
    "PASSWORD": "admin-password",
    "EMAIL": "alice@example.com",
    "TIMEZONE": "Europe/Paris",
    "DEFAULT_LANGUAGE": "fr-FR",
}


class Yuvomi:
    """Its first account, and what the hook asked of it."""

    def __init__(self, languages=("en", "fr"), keeps_email=True):
        self.account = None
        self.linked = False
        self.languages = languages
        self.keeps_email = keeps_email
        self.open_sessions = 0
        self.argv = []
        self.bodies = []

    def curl(self, *args, body=None):
        self.argv.extend(args)
        route = next(arg for arg in args if arg.startswith("http")).removeprefix(bootstrap.API)
        if route == "/version":
            return json.dumps({"setup_required": self.account is None})
        if route == "/auth/oidc/config":
            return json.dumps({"password_login_enabled": not self.linked})
        self.bodies.append(body)
        sent = json.loads(body)
        if route == "/auth/setup":
            if sent.get("language", "en") not in self.languages:
                raise bootstrap.CurlError([], 22, "400")
            self.account = sent
            return "{}"
        if route == "/auth/login":
            if any(sent[key] != self.account[key] for key in ("username", "password")):
                raise bootstrap.CurlError([], 22, "401")
            self.open_sessions += 1
            cookies = "set-cookie: yuvomi.sid=s%3A1; Path=/; HttpOnly\r\nset-cookie: csrf-token=t1; Path=/\r\n"
            return f"HTTP/1.1 200 OK\r\n{cookies}\r\n{{}}"
        if "Cookie: yuvomi.sid=s%3A1; csrf-token=t1" not in args or "X-CSRF-Token: t1" not in args:
            raise bootstrap.CurlError([], 22, "401")
        if route == "/auth/logout":
            self.open_sessions -= 1
            return "{}"
        if self.keeps_email:
            self.account.update(sent)
        return json.dumps({"user": {"email": self.account.get("email")}})


def run(yuvomi, **settings):
    yuvomi.argv, yuvomi.bodies = [], []
    bootstrap.docker_curl = yuvomi.curl
    bootstrap.docker_curl_json = lambda *args, **options: json.loads(yuvomi.curl(*args, **options))
    bootstrap.pilib.get_env_value = lambda name: (SETTINGS | settings).get(name, "")
    return exit_and_stderr(bootstrap.main)


def main():
    yuvomi = Yuvomi()
    status, log = run(yuvomi)
    password = yuvomi.account.pop("password")
    wanted = {
        "username": "alice",
        "display_name": "alice",
        "timezone": "Europe/Paris",
        "language": "fr",
        "email": "alice@example.com",
    }
    check(status == 0 and yuvomi.account == wanted, f"a first start creates the administrator: {yuvomi.account}")
    check(yuvomi.open_sessions == 0, f"  leaving no session open: {yuvomi.open_sessions}")
    check(not any("admin-password" in body for body in yuvomi.bodies), "  without giving Yuvomi PASSWORD")
    shown = [*yuvomi.argv, log]
    check(len(password) > 30 and not any(password in text for text in shown), "  nor showing the one it generates")
    check("yet to sign in" in log, f"  and says who has to sign in: {log}")

    status, log = run(yuvomi)
    check(status == 0 and yuvomi.bodies == [], f"the next start writes nothing: {status} {yuvomi.bodies}")
    check("yet to sign in" in log, f"  and says it again: {log}")
    yuvomi.linked = True
    status, log = run(yuvomi)
    check((status, yuvomi.bodies, log) == (0, [], ""), f"  until Authelia signs them in: {status} {log}")

    yuvomi = Yuvomi(languages=("en",))
    status, _ = run(yuvomi)
    check(status == 0 and "language" not in yuvomi.account, f"a language Yuvomi lacks is left out: {status}")

    yuvomi = Yuvomi()
    status, _ = run(yuvomi, ADMIN_USER="al ice")
    check(status == 0 and yuvomi.account["username"] == "admin", "an ADMIN_USER Yuvomi refuses becomes `admin`")

    status, log = run(Yuvomi(keeps_email=False))
    check(status == 1 and "address" in log, f"an address Yuvomi does not keep fails the hook: {status} {log}")

    finish()


if __name__ == "__main__":
    main()
