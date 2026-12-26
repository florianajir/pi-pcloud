#!/usr/bin/env python3
"""What scripts/yuvomi-bootstrap.py asks of Yuvomi and writes to it. A stand-in
answers the requests as Yuvomi does; tests/first-accounts.py checks on CI's
stack that the account it makes is then linked to Authelia."""

import json
import subprocess

from testlib import check, exit_and_stderr, finish, load_script

bootstrap = load_script("yuvomi-bootstrap.py")
SETTINGS = {
    "ADMIN_USER": "alice",
    "PASSWORD": "admin-password",
    "EMAIL": "alice@example.com",
    "TIMEZONE": "Europe/Paris",
    "DEFAULT_LANGUAGE": "fr-FR",
    "HOST_NAME": "example.com",
}
CALENDARS = "https://nextcloud.example.com/remote.php/dav/calendars/family-assistant/"


class Yuvomi:
    """Its first account, and what the hook asked of it."""

    def __init__(self, languages=("en", "fr"), keeps_email=True, calendars=("personal_shared_by_alice/", "family/")):
        self.account = None
        # {address: whether it is shown}, as Yuvomi lists those of a new account.
        self.found = {CALENDARS + calendar: False for calendar in calendars}
        self.connected = None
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
        if route == "/calendar/caldav/accounts":
            if not self.found:
                raise bootstrap.CurlError([], 22, "400")
            self.connected = sent
            calendars = [{"url": url, "enabled": shown} for url, shown in self.found.items()]
            return json.dumps({"data": {"accountId": 7, "calendars": calendars}})
        if route == "/calendar/caldav/accounts/7/calendars":
            self.found[sent["calendarUrl"]] = sent["enabled"]
            return "{}"
        if self.keeps_email:
            self.account.update(sent)
        return json.dumps({"user": {"email": self.account.get("email")}})


def run(yuvomi, nextcloud=True, healthy=True, routed=True, assistant=True, app_password="app-password", **settings):
    yuvomi.argv, yuvomi.bodies = [], []
    bootstrap.pilib.container_is_running = lambda _name: nextcloud
    bootstrap.wait_for_health = lambda name: healthy or name != bootstrap.NEXTCLOUD
    bootstrap.wait_until = lambda _what, ready, *_limits: ready()
    bootstrap.docker = lambda *args: subprocess.CompletedProcess(args, 0 if routed else 1, "", "")
    bootstrap.occ = lambda *args: subprocess.CompletedProcess(args, 0 if assistant else 1, "", "")
    bootstrap.mint_app_password = lambda _account, _name: app_password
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
    wanted = {
        "name": "Nextcloud",
        "caldavUrl": "https://nextcloud.example.com/remote.php/dav",
        "username": "family-assistant",
        "password": "app-password",
    }
    check(yuvomi.connected == wanted, f"it connects Nextcloud with the assistant's account: {yuvomi.connected}")
    shown = [url for url, shown in yuvomi.found.items() if shown]
    check(shown == [f"{CALENDARS}family/"], f"  and shows the Family calendar alone: {shown}")
    check("app-password" not in log and "app-password" not in yuvomi.argv, "  its app password never shown")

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

    for missing in ("nextcloud", "assistant"):
        yuvomi = Yuvomi()
        status, log = run(yuvomi, **{missing: False})
        done = (status, yuvomi.connected, yuvomi.open_sessions, "by hand" in log)
        check(done == (0, None, 0, True), f"without the {missing}, no calendar is connected: {done} {log}")

    for name, yuvomi, options in (
        ("a Nextcloud that is not healthy", Yuvomi(), {"healthy": False}),
        ("a Nextcloud that Yuvomi cannot reach", Yuvomi(), {"routed": False}),
        ("an app password Nextcloud refuses", Yuvomi(), {"app_password": ""}),
        ("an account Yuvomi refuses", Yuvomi(calendars=()), {}),
        ("a Family calendar it does not find", Yuvomi(calendars=("personal/",)), {}),
    ):
        status, log = run(yuvomi, **options)
        check(status == 1 and "by hand" in log, f"{name} fails the hook, which says what to do: {status} {log}")
        left = (yuvomi.open_sessions, any(yuvomi.found.values()))
        check(left == (0, False), f"  and leaves no session open, nor calendar shown: {left}")

    finish()


if __name__ == "__main__":
    main()
