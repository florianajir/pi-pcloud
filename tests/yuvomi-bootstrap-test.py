#!/usr/bin/env python3
"""What scripts/yuvomi-bootstrap.py asks of Yuvomi and writes to it. A stand-in
answers the requests as Yuvomi does; tests/first-accounts.py checks on CI's
stack that the account it makes is then linked to Authelia."""

import json
import subprocess
import tempfile
from pathlib import Path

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
TOKENS = tempfile.TemporaryDirectory()
TOKEN_FILE = Path(TOKENS.name) / "family"
# Written even when nothing else runs.
ALWAYS = ["/auth/api-tokens", "/preferences"]
EVERYTHING = (bootstrap.NEXTCLOUD, bootstrap.immich.CONTAINER, bootstrap.paperless.CONTAINER)


class Yuvomi:
    """Its first account, and what the hook asked of it."""

    def __init__(
        self,
        languages=("en", "fr"),
        keeps_email=True,
        calendars=("personal_shared_by_alice/", "family/"),
        refused=(),
        refusal=None,
    ):
        self.account = None
        self.refused = refused
        self.refusal = refusal or bootstrap.CurlError([], 22, "400")
        # {address: whether it is shown}, as Yuvomi lists those of a new account.
        self.found = {CALENDARS + calendar: False for calendar in calendars}
        self.connected = None
        # {route: what the hook sent there}
        self.settings = {}
        self.member = None
        self.linked = False
        self.languages = languages
        self.keeps_email = keeps_email
        self.open_sessions = 0
        self.argv = []
        self.bodies = []

    def curl(self, *args, body=None):
        self.argv.extend(args)
        route = next(arg for arg in args if arg.startswith("http")).removeprefix(bootstrap.API)
        if route == f"{bootstrap.immich.IMMICH}/albums":
            return json.dumps({"id": "album-1"} if "x-api-key: immich-key" in args else {})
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
        if route in self.refused:
            raise self.refusal
        if route == "/auth/users":
            self.member = sent
            return json.dumps({"user": {"id": 2}})
        if route == "/auth/api-tokens":
            self.settings[route] = sent
            return json.dumps({"data": {"id": 1}, "token": "yuvomi-token"})
        if route in ("/screensaver/config", "/documents/dms/accounts", "/preferences"):
            self.settings[route] = sent
            return "{}"
        if self.keeps_email:
            self.account.update(sent)
        return json.dumps({"user": {"email": self.account.get("email")}})


def mint_immich_key(_who, email, _name, _permissions, use):
    """As immich_server_lib.py's, for an account that has signed in."""
    try:
        use("immich-key")
    except bootstrap.CurlError:
        return False
    return email == SETTINGS["EMAIL"]


def run(
    yuvomi,
    running=EVERYTHING,
    healthy=EVERYTHING,
    routed=True,
    assistant=True,
    app_password="app-password",
    signed_in=True,
    token_dir=TOKEN_FILE.parent,
    **settings,
):
    yuvomi.argv, yuvomi.bodies = [], []
    bootstrap.pilib.container_is_running = lambda name: name in running
    bootstrap.wait_for_health = lambda name, _retries=0: name in (bootstrap.CONTAINER, *healthy)
    bootstrap.immich.mint_key = mint_immich_key if signed_in else lambda *_args: None
    bootstrap.paperless.account_token = lambda _email, _purpose: "paperless-token" if signed_in else ""
    bootstrap.wait_until = lambda _what, ready, *_limits: ready()
    bootstrap.docker = lambda *args: subprocess.CompletedProcess(args, 0 if routed else 1, "", "")
    bootstrap.occ = lambda *args: subprocess.CompletedProcess(args, 0 if assistant else 1, "", "")
    bootstrap.mint_app_password = lambda _account, _name: app_password
    bootstrap.service_enabled = lambda _name: assistant
    bootstrap.assistant_secret_dir = lambda _plugin: token_dir
    bootstrap.hand_to_gateway = lambda _path, _what: True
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
    wanted = {
        "/screensaver/config": {
            "url": "https://immich.example.com",
            "apiKey": "immich-key",
            "albumId": "album-1",
        },
        "/documents/dms/accounts": {
            "provider": "paperless",
            "name": "Paperless",
            "base_url": "https://docs.example.com",
            "api_token": "paperless-token",
        },
        "/auth/api-tokens": {
            "name": "Family assistant",
            "scopes": ["meals:write", "shopping:write", "tasks:write"],
            "subject_user_id": 2,
        },
        "/preferences": {"holiday_country": "FR", "holiday_show_public": True},
    }
    check(yuvomi.settings == wanted, f"  Immich, Paperless and the country's holidays too: {yuvomi.settings}")
    mode = oct(TOKEN_FILE.stat().st_mode & 0o777)
    handed = (TOKEN_FILE.read_text(encoding="utf-8"), mode)
    check(handed == ("yuvomi-token", "0o600"), f"  and hands the assistant its token: {handed}")
    password = yuvomi.member.pop("password")
    check(yuvomi.member == {"username": "assistant", "display_name": "Assistant"}, f"  of a member: {yuvomi.member}")
    check(len(password) > 30 and password not in log, "  whose password nobody has either")
    for secret in ("app-password", "immich-key", "paperless-token", "yuvomi-token"):
        # Headers go to curl on its standard input.
        argv = [arg for arg in yuvomi.argv if not arg.startswith("x-api-key: ")]
        check(secret not in log and secret not in argv, f"  its {secret} never shown")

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

    for without, options in (("Nextcloud", {"running": EVERYTHING[1:]}), ("the assistant", {"assistant": False})):
        yuvomi = Yuvomi()
        status, log = run(yuvomi, **options)
        done = (status, yuvomi.connected, yuvomi.open_sessions, "by hand" in log)
        check(done == (0, None, 0, True), f"without {without}, no calendar is connected: {done} {log}")
    check(yuvomi.member is None, f"  nor is there an account for the assistant: {yuvomi.member}")

    yuvomi = Yuvomi()
    status, log = run(yuvomi, running=EVERYTHING[:1])
    check((status, [*yuvomi.settings]) == (0, ALWAYS), f"what does not run is left out: {status} {log}")
    yuvomi = Yuvomi()
    status, log = run(yuvomi, signed_in=False)
    done = (status, [*yuvomi.settings], log.count("has yet to sign in to"))
    check(done == (0, ALWAYS, 2), f"so is what EMAIL's account has never opened: {done} {log}")
    for language in ("fr", "zh-Hant", ""):
        yuvomi = Yuvomi()
        status, _ = run(yuvomi, DEFAULT_LANGUAGE=language)
        done = (status, "/preferences" in yuvomi.settings)
        check(done == (0, False), f"'{language}' names no country to show the holidays of: {done}")

    for name, yuvomi, options in (
        ("a Nextcloud that is not healthy", Yuvomi(), {"healthy": EVERYTHING[1:]}),
        ("a Nextcloud that Yuvomi cannot reach", Yuvomi(), {"routed": False}),
        ("an app password Nextcloud refuses", Yuvomi(), {"app_password": ""}),
        ("an account Yuvomi refuses", Yuvomi(calendars=()), {}),
        ("a Family calendar it does not find", Yuvomi(calendars=("personal/",)), {}),
    ):
        status, log = run(yuvomi, **options)
        check(status == 1 and "by hand" in log, f"{name} fails the hook, which says what to do: {status} {log}")
        left = (yuvomi.open_sessions, any(yuvomi.found.values()))
        check(left == (0, False), f"  and leaves no session open, nor calendar shown: {left}")

    for name, yuvomi, options in (
        ("an Immich that is not healthy", Yuvomi(), {"healthy": EVERYTHING[::2]}),
        ("a Paperless that is not healthy", Yuvomi(), {"healthy": EVERYTHING[:2]}),
        ("a screensaver Yuvomi refuses", Yuvomi(refused=("/screensaver/config",)), {}),
        ("a Paperless Yuvomi refuses", Yuvomi(refused=("/documents/dms/accounts",)), {}),
        ("a country Yuvomi refuses", Yuvomi(refused=("/preferences",)), {}),
        ("a member Yuvomi refuses", Yuvomi(refused=("/auth/users",)), {}),
        ("a token Yuvomi refuses", Yuvomi(refused=("/auth/api-tokens",)), {}),
        ("a token directory this user cannot read", Yuvomi(), {"token_dir": None}),
    ):
        status, log = run(yuvomi, **options)
        done = (status, len(yuvomi.settings), yuvomi.open_sessions, any(yuvomi.found.values()))
        check(done == (1, 3, 0, True), f"{name} fails the hook, not the other links: {done} {log}")

    timeout = subprocess.TimeoutExpired(["curl", "paperless-token"], 30)
    yuvomi = Yuvomi(refused=("/documents/dms/accounts",), refusal=timeout)
    status, log = run(yuvomi)
    done = (status, len(yuvomi.settings), yuvomi.open_sessions, "TimeoutExpired" in log, "paperless-token" in log)
    check(done == (1, 3, 0, True, False), f"nor does an error the hook did not expect, shown by its type: {done}")

    finish()


if __name__ == "__main__":
    main()
