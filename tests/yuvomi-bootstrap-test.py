#!/usr/bin/env python3
"""What scripts/yuvomi-bootstrap.py asks of Yuvomi and writes to it, from a new
install to its later runs. A stand-in answers the requests as Yuvomi does;
tests/families.py checks the accounts and the links on CI's stack."""

import itertools
import json
import re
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
BOOKS = "https://nextcloud.example.com/remote.php/dav/addressbooks/users/family-assistant/"
REFRESH = "/contacts/cardav/accounts/5/addressbooks/refresh"
# Nextcloud's own, in every account.
GENERATED = ["z-server-generated--system/", "z-app-generated--contactsinteraction--recent/"]
EVERYTHING = (bootstrap.NEXTCLOUD, bootstrap.immich.CONTAINER, bootstrap.paperless.CONTAINER)
# LLDAP's own account, as lldap-bootstrap.py leaves it, and a person's.
ADMIN, BEN = {"id": "admin", "email": "alice@example.com"}, {"id": "ben", "email": "ben@example.com"}
REFUSED = bootstrap.CurlError([], 22, "400")


class Yuvomi:
    """Its accounts and settings, on an install of its own."""

    def __init__(self, languages=("en", "fr"), keeps_email=True, calendars=("personal_shared_by_alice/", "family/")):
        folder = tempfile.TemporaryDirectory()
        self.folder, self.data = folder, Path(folder.name)
        for name in ("yuvomi", "assistant"):
            (self.data / name).mkdir()
        self.token_file = self.data / "yuvomi" / "secrets" / "admin-token"
        self.languages, self.keeps_email, self.calendars = languages, keeps_email, calendars
        # Someone's, shown to the family room, and the family's own.
        self.lists = ["chores_shared_by_ben/", "family-tasks/"]
        # {route: the error it answers}
        self.refused = {}
        self.password = None
        self.accounts = []
        self.tokens = {}
        self.linked = False
        self.open_sessions = 0
        self.caldav, self.dms = [], []
        # The address books Nextcloud shows the account, and those Yuvomi knows.
        self.cardav, self.shared, self.books = [], ["house_shared_by_ben/"], []
        self.screensaver = {"enabled": False}
        self.preferences = {"holiday_country": None, "holiday_show_public": False, "dashboard_widgets_default": None}
        self.quick_links = []
        self.argv, self.writes = [], []

    def add_account(self, username, email=None, role="member", deactivated_at=None, sso_only=True):
        account = {"id": len(self.accounts) + 1, "username": username, "display_name": username}
        account |= {"email": email, "role": role, "deactivated_at": deactivated_at, "sso_only": sso_only}
        account["avatar_data"] = None
        self.accounts.append(account)
        return account

    def roles(self):
        return {account["username"]: account["role"] for account in self.accounts}

    def curl(self, *args, body=None):
        headers = [value for flag, value in itertools.pairwise(args) if flag == "-H"]
        self.argv.extend(arg for arg in args if arg not in headers)
        url = next(arg for arg in args if arg.startswith("http"))
        if url == f"{bootstrap.immich.IMMICH}/albums":
            return {"id": "album-1"} if "x-api-key: immich-key" in headers else {}
        method = args[args.index("-X") + 1] if "-X" in args else "GET" if body is None else "POST"
        route = url.removeprefix(bootstrap.API)
        # Having it look for address books is no write of the hook's.
        if method != "GET" and route != REFRESH:
            self.writes.append((method, route, body))
        if route in self.refused and method != "GET":
            raise self.refused[route]
        return self.answer(method, route, body and json.loads(body), headers)

    def answer(self, method, route, sent, headers):
        if route == "/version":
            return {"setup_required": not self.accounts}
        if route == "/auth/oidc/config":
            return {"password_login_enabled": not self.linked}
        if route == "/auth/setup":
            if sent.get("language", "en") not in self.languages:
                raise REFUSED
            self.password = sent["password"]
            self.add_account(sent["username"], role="admin", sso_only=False)
            self.setup = {key: value for key, value in sent.items() if key != "password"}
            return {}
        if route == "/auth/login":
            if (sent["username"], sent["password"]) != (self.accounts[0]["username"], self.password):
                raise REFUSED
            self.open_sessions += 1
            return (
                "HTTP/1.1 200 OK\r\nset-cookie: yuvomi.sid=s%3A1; Path=/\r\nset-cookie: csrf-token=t1; Path=/\r\n\r\n{}"
            )
        in_session = "Cookie: yuvomi.sid=s%3A1; csrf-token=t1" in headers and "X-CSRF-Token: t1" in headers
        token = next((name for name in self.tokens if f"Authorization: Bearer {name}" in headers), None)
        if not in_session and (token is None or "scopes" in self.tokens[token]):
            raise bootstrap.CurlError([], 22, "401")
        if route == "/auth/logout":
            self.open_sessions -= 1
            return {}
        if route == "/auth/me/profile":
            if self.keeps_email:
                self.accounts[0]["email"] = sent["email"]
            return {"user": self.accounts[0]}
        if route == "/auth/api-tokens":
            if method == "GET":
                return {"data": [*self.tokens.values()]}
            if not in_session:
                raise bootstrap.CurlError([], 22, "403")
            name = f"token-{len(self.tokens) + 1}"
            self.tokens[name] = sent
            return {"token": name}
        if route == "/auth/users":
            if method == "GET":
                return {"data": self.accounts}
            return {"user": self.add_account(sent["username"], sso_only=False) | {"password": len(sent["password"])}}
        if account := re.fullmatch(r"/auth/users/(\d+)", route):
            if sent == {"system_admin": True}:
                sent = {"role": "admin"}
            elif [*sent] != ["avatar_data"]:
                raise REFUSED
            self.accounts[int(account[1]) - 1] |= sent
            return {}
        return self.settings(method, route, sent)

    def settings(self, method, route, sent):
        if route == "/calendar/caldav/accounts":
            if method == "GET":
                return {"data": self.caldav}
            found = [{"url": CALENDARS + name, "enabled": False} for name in self.calendars]
            lists = [{"listUrl": CALENDARS + name, "enabled": False, "targetModule": "tasks"} for name in self.lists]
            self.caldav.append(sent | {"id": 7, "calendars": found, "lists": lists})
            return {"data": {"accountId": 7, "calendars": found}}
        if route == "/calendar/caldav/accounts/7":
            self.caldav = [account for account in self.caldav if account["id"] != 7]
            return {}
        if route == "/calendar/caldav/accounts/7/calendars":
            [account] = [account for account in self.caldav if account["id"] == 7]
            if method == "GET":
                return {"data": account["calendars"]}
            for calendar in account["calendars"]:
                if calendar["url"] == sent["calendarUrl"]:
                    calendar["enabled"] = sent["enabled"]
            return {}
        if route.startswith("/calendar/caldav/accounts/7/reminder-lists"):
            [account] = [account for account in self.caldav if account["id"] == 7]
            for entry in account["lists"]:
                if method == "PATCH" and entry["listUrl"] == sent["listUrl"]:
                    entry |= sent
            return {"data": account["lists"]}
        if route == "/contacts/cardav/accounts":
            if method == "POST":
                self.cardav.append(sent | {"id": 5})
                self.look_for_books()
                return {"data": {"account": {"id": 5}}}
            return {"data": self.cardav}
        if route in (REFRESH, REFRESH.removesuffix("/refresh")):
            if method == "POST":
                self.look_for_books()
            return {"data": self.books}
        if book := re.fullmatch(r"/contacts/cardav/addressbooks/(\d+)", route):
            self.books[int(book[1])] |= sent
            return {}
        if route == "/screensaver/config":
            if method == "PUT":
                self.screensaver = sent | {"enabled": True}
            return {"data": self.screensaver}
        if route == "/documents/dms/accounts":
            if method == "POST":
                self.dms.append(sent)
            return {"data": self.dms}
        if route == "/quick-links":
            if method == "POST":
                self.quick_links.append(sent | {"url": sent["url"].removesuffix("/") + "/"})
            return {"data": self.quick_links}
        if route == "/preferences":
            if method == "PUT":
                self.preferences |= sent
            return {"data": self.preferences}
        raise AssertionError(f"{method} {route}")

    def ask(self, _base, token, method, path):
        try:
            return 200, self.curl("-X", method, "-H", f"Authorization: Bearer {token}", f"{bootstrap.API}{path}")
        except bootstrap.CurlError as exc:
            return int(exc.stderr), {}

    def look_for_books(self):
        known = [book["url"] for book in self.books]
        for url in (BOOKS + name for name in (*GENERATED, *self.shared)):
            if url not in known:
                self.books.append({"id": len(self.books), "url": url, "enabled": True})

    def shown_books(self):
        return [book["url"].removeprefix(BOOKS) for book in self.books if book["enabled"]]

    def shown_calendars(self):
        return [calendar["url"] for account in self.caldav for calendar in account["calendars"] if calendar["enabled"]]

    def shown_lists(self):
        return [entry["listUrl"] for account in self.caldav for entry in account.get("lists", []) if entry["enabled"]]

    def links(self):
        """What is connected, in the order the hook does it."""
        found = (self.shown_calendars(), self.shown_lists(), self.cardav, self.screensaver["enabled"], self.dms)
        found += (self.preferences["holiday_country"], self.preferences["dashboard_widgets_default"])
        return [name for name, link in zip(bootstrap.LINKS, found, strict=True) if link]


def run(
    yuvomi,
    running=EVERYTHING,
    healthy=EVERYTHING,
    routed=True,
    assistant=True,
    app_password="app-password",
    # Who has signed in to Immich and Paperless.
    signed_in=(),
    administrators=(ADMIN,),
    # {LLDAP's username: their photo there}
    photos=(),
    token_dir=True,
    enabled=("immich-server", "nextcloud"),
    **settings,
):
    yuvomi.argv, yuvomi.writes = [], []
    groups = [{"displayName": "household", "users": [ADMIN, {"id": "zoe", "email": "zoe@example.com"}]}]
    groups += [{"displayName": "admin", "users": list(administrators)}]
    people = [{"id": name, "email": f"{name}@example.com", "avatar": None} for name in ("ann", "ida", "zoe")]
    people += [{"id": "admin", "email": "", "avatar": "admin's"}, BEN | {"avatar": None}]
    people = [person | {"avatar": dict(photos).get(person["id"], person["avatar"])} for person in people]

    def mint_key(_who, email, _name, _permissions, use):
        """As immich_server_lib.py's."""
        if email not in signed_in:
            return None
        try:
            use("immich-key")
        except bootstrap.CurlError:
            return False
        yuvomi.immich_owner = email
        return True

    bootstrap.pilib.container_is_running = lambda name: name in running
    bootstrap.wait_for_health = lambda name, _retries=0: name in (bootstrap.CONTAINER, *healthy)
    bootstrap.immich.mint_key = mint_key
    bootstrap.paperless.account_token = lambda email, _purpose: f"paperless-{email}" if email in signed_in else ""
    bootstrap.wait_until = lambda _what, ready, *_limits: ready()
    bootstrap.docker = lambda *args: subprocess.CompletedProcess(args, 0 if routed else 1, "", "")
    bootstrap.occ = lambda *args: subprocess.CompletedProcess(args, 0 if assistant else 1, "", "")
    bootstrap.mint_app_password = lambda _account, _name: app_password
    selected = {*enabled, *(["openclaw"] if assistant else [])}
    bootstrap.service_enabled = lambda names: not selected.isdisjoint(names.split(","))
    bootstrap.assistant_secret_dir = lambda _plugin: yuvomi.data / "assistant" if token_dir else None
    bootstrap.hand_to_gateway = lambda _path, _what: True
    bootstrap.lldap_sign_in = lambda: "lldap-token"
    bootstrap.lldap_graphql = lambda _token, _query: {"groups": groups, "users": people}
    bootstrap.docker_curl = bootstrap.docker_curl_json = yuvomi.curl
    bootstrap.bearer_api = yuvomi.ask
    values = SETTINGS | {"DATA_LOCATION": str(yuvomi.data)} | settings
    bootstrap.pilib.get_env_value = lambda name: values.get(name, "")
    return exit_and_stderr(bootstrap.main)


def check_new_install():
    yuvomi = Yuvomi()
    status, log = run(yuvomi)
    wanted = {"username": "admin", "display_name": "admin", "timezone": "Europe/Paris", "language": "fr"}
    check((status, yuvomi.setup) == (0, wanted), f"a first start creates the administrator: {yuvomi.setup} {log}")
    check(yuvomi.accounts[0]["email"] == "alice@example.com", "  with EMAIL's address, which its first sign-in has")
    check(yuvomi.open_sessions == 0, f"  leaving no session open: {yuvomi.open_sessions}")
    check("until one of its administrators has signed in" in log, f"  and says that someone has to sign in: {log}")
    sent = json.dumps(yuvomi.writes)
    check(len(yuvomi.password) > 30 and "admin-password" not in sent, "  with a password of its own, not PASSWORD")

    kept = (yuvomi.token_file.read_text(encoding="utf-8"), yuvomi.tokens["token-1"])
    check(kept == ("token-1", {"name": "Pi Pcloud"}), f"it keeps a token with every right for its later runs: {kept}")
    modes = [oct(path.stat().st_mode & 0o777) for path in (yuvomi.token_file.parent, yuvomi.token_file)]
    check(modes == ["0o700", "0o600"], f"  in a file nobody else reads: {modes}")

    token_file = yuvomi.data / "assistant" / "family"
    handed = (token_file.read_text(encoding="utf-8"), oct(token_file.stat().st_mode & 0o777))
    check(handed == ("token-2", "0o600"), f"it hands the assistant a token: {handed}")
    wanted = {"name": "Family assistant", "subject_user_id": 2}
    wanted["scopes"] = ["meals:write", "pantry:read", "shopping:write", "tasks:write", "waste:read"]
    check(yuvomi.tokens["token-2"] == wanted, f"  for what its tools do: {yuvomi.tokens['token-2']}")
    check(yuvomi.roles() == {"admin": "admin", "assistant": "member"}, f"  of a member: {yuvomi.roles()}")

    [account] = yuvomi.caldav
    seen = (account["caldavUrl"], account["username"], account["password"])
    wanted = ("https://nextcloud.example.com/remote.php/dav", "family-assistant", "app-password")
    check(seen == wanted, f"it connects Nextcloud with the assistant's account: {seen}")
    check(yuvomi.shown_calendars() == [f"{CALENDARS}family/"], f"  and shows the Family calendar alone: {account}")
    check(yuvomi.shown_lists() == [f"{CALENDARS}family-tasks/"], f"  and the family's tasks alone: {account}")
    seen = (yuvomi.preferences["holiday_country"], yuvomi.preferences["holiday_show_public"])
    check(seen == ("FR", True), f"  and the country's holidays: {seen}")
    [account] = yuvomi.cardav
    seen = (account["cardavUrl"], account["username"], account["password"])
    wanted = ("https://nextcloud.example.com/remote.php/dav", "family-assistant", "app-password")
    check(seen == wanted, f"  and its contacts, with the same account: {seen}")
    shown = yuvomi.shown_books()
    check(shown == ["house_shared_by_ben/"], f"  those people share, not the ones Nextcloud generates: {shown}")
    links = yuvomi.links()
    wanted = ["calendar", "tasks", "contacts", "holidays", "quick links"]
    check(links == wanted, f"  the others once someone has an account: {links}")
    for secret in (yuvomi.password, "app-password", "token-1", "token-2"):
        check(secret not in log and secret not in yuvomi.argv, "  no secret shown")
    return yuvomi


def check_later_runs(yuvomi):
    """The same install, once people have signed in to it."""
    yuvomi.linked = True
    status, log = run(yuvomi)
    check((status, yuvomi.writes, log) == (0, [], ""), f"the next run has nothing to do: {yuvomi.writes} {log}")

    yuvomi.add_account("ben", "Ben@example.com")
    yuvomi.add_account("zoe", "zoe@example.com")
    # Someone else, who gave their account an administrator's address.
    yuvomi.add_account("eve", "ben@example.com")
    yuvomi.add_account("dan", "dan@example.com", deactivated_at="2026-01-01")
    yuvomi.add_account("fay")
    # A guest of a shared expense, whom any member may invite under these.
    yuvomi.add_account("ida", "ida@example.com", sso_only=False)
    yuvomi.add_account("gus", "someone@example.com")
    administrators = [ADMIN, BEN, {"id": "dan", "email": "dan@example.com"}, {"id": "fay", "email": ""}]
    administrators += [{"id": name, "email": f"{name}@example.com"} for name in ("gus", "ida")]
    everyone = [person["email"] for person in administrators]
    status, log = run(yuvomi, administrators=administrators, signed_in=everyone)
    promoted = [name for name, role in yuvomi.roles().items() if role == "admin"]
    check((status, promoted) == (0, ["admin", "ben"]), f"LLDAP's administrators become Yuvomi's: {promoted} {log}")
    doubtful = [name for name in yuvomi.roles() if f"{name} has the username or the address" in log]
    check(doubtful == ["eve", "gus"], f"  and it names who may be one, under another name or address: {doubtful}")
    [account] = yuvomi.dms
    wanted = {"provider": "paperless", "name": "Paperless", "base_url": "https://docs.example.com"}
    wanted["api_token"] = "paperless-ben@example.com"
    check(account == wanted, f"Paperless is connected with the account of one of them, not `admin`'s: {account}")
    wanted = {"url": "https://immich.example.com", "apiKey": "immich-key", "albumId": "album-1", "enabled": True}
    seen = (yuvomi.screensaver, yuvomi.immich_owner)
    check(seen == (wanted, "ben@example.com"), f"  and so is an album of Immich: {seen}")
    for secret in (account["api_token"], "immich-key"):
        check(secret not in log and secret not in yuvomi.argv, "  no secret shown")

    yuvomi.dms.clear()
    status, _ = run(yuvomi, administrators=administrators, signed_in=everyone)
    done = (status, yuvomi.writes, yuvomi.dms)
    check(done == (0, [], []), f"a link someone removed does not come back: {done}")

    yuvomi.token_file.write_text("revoked\n", encoding="utf-8")
    status, log = run(yuvomi)
    check(status == 1 and "TROUBLESHOOTING.md" in log, f"a token Yuvomi refuses fails the hook: {status} {log}")
    yuvomi.token_file.unlink()
    status, log = run(yuvomi)
    done = (status, yuvomi.writes, "TROUBLESHOOTING.md" in log)
    check(done == (0, [], True), f"without one, it says how to give it one: {done} {log}")
    yuvomi.token_file.write_text("token-1\n", encoding="utf-8")
    status, log = run(yuvomi)
    check((status, log) == (0, ""), f"  and takes the one it is given: {status} {log}")


def check_new_install_variants():
    yuvomi = Yuvomi(languages=("en",))
    status, _ = run(yuvomi)
    check(status == 0 and "language" not in yuvomi.setup, f"a language Yuvomi lacks is left out: {status}")
    status, log = run(Yuvomi(keeps_email=False))
    check(status == 1 and "address" in log, f"an address Yuvomi does not keep fails the hook: {status} {log}")

    yuvomi = Yuvomi()
    status, log = run(yuvomi, signed_in=[ADMIN["email"]])
    check((status, yuvomi.links()) == (0, [*bootstrap.LINKS]), f"alone, `admin` lends its accounts: {yuvomi.links()}")
    for name, options, left in (
        ("without Nextcloud", {"running": EVERYTHING[1:]}, ["immich", "paperless", "holidays", "quick links"]),
        ("without the assistant", {"assistant": False}, ["immich", "paperless", "holidays", "quick links"]),
        ("with nothing else", {"running": ()}, ["holidays", "quick links"]),
    ):
        yuvomi = Yuvomi()
        status, log = run(yuvomi, signed_in=[ADMIN["email"]], **options)
        check((status, yuvomi.links()) == (0, left), f"{name}, it connects the rest: {yuvomi.links()} {log}")
        run(yuvomi, signed_in=[ADMIN["email"]])
        check(yuvomi.links() == [*bootstrap.LINKS], f"  and that too once it runs: {yuvomi.links()}")
    for language in ("fr", "zh-Hant", ""):
        yuvomi = Yuvomi()
        status, _ = run(yuvomi, DEFAULT_LANGUAGE=language)
        done = (status, yuvomi.links())
        wanted = (0, ["calendar", "tasks", "contacts", "quick links"])
        check(done == wanted, f"'{language}' names no country to show the holidays of: {done}")

    yuvomi = Yuvomi()
    run(yuvomi, running=(), DEFAULT_LANGUAGE="")
    by_hand = {"id": 1, "username": "zoe@example.com", "calendars": []}
    yuvomi.caldav, yuvomi.dms, yuvomi.cardav = [by_hand], [{"name": "Mine"}], [{"id": 1, "username": "zoe"}]
    arranged = [{"id": "notes", "visible": True}]
    yuvomi.screensaver = {"enabled": True}
    yuvomi.preferences = {"holiday_country": "BE", "dashboard_widgets_default": arranged}
    status, _ = run(yuvomi, signed_in=[ADMIN["email"]])
    written = {route for _, route, _ in yuvomi.writes}
    check(
        {route for route in written if "contacts" not in route}
        == {f"/calendar/caldav/accounts{part}" for part in ("", "/7/calendars", "/7/reminder-lists")},
        f"a link made by hand is left alone: {written}",
    )
    check(
        yuvomi.caldav[0] == by_hand and yuvomi.shown_calendars() and yuvomi.shown_books(),
        "  and someone's calendar or contacts do not stand for the family's",
    )


def check_address_books():
    yuvomi = Yuvomi()
    yuvomi.refused = {REFRESH: REFUSED}
    status, _ = run(yuvomi)
    done = (status, yuvomi.shown_books())
    check(done == (0, ["house_shared_by_ben/"]), f"it turns Nextcloud's own off without asking it again: {done}")

    yuvomi = Yuvomi()
    yuvomi.linked = True
    yuvomi.refused = {"/contacts/cardav/addressbooks/0": REFUSED}
    status, _ = run(yuvomi)
    check(status == 1 and yuvomi.cardav, f"address books Yuvomi does not turn off fail the hook: {status}")
    yuvomi.refused = {}
    status, log = run(yuvomi)
    done = (status, yuvomi.shown_books(), len(yuvomi.cardav))
    check(done == (0, ["house_shared_by_ben/"], 1), f"  and the next run does it, on the same account: {done} {log}")

    yuvomi.books[2]["enabled"] = False
    yuvomi.shared.append("school_shared_by_zoe/")
    status, _ = run(yuvomi)
    done = (status, yuvomi.shown_books())
    check(done == (0, ["school_shared_by_zoe/"]), f"it finds one shared since, and leaves one turned off: {done}")
    yuvomi.refused = {REFRESH: REFUSED}
    status, log = run(yuvomi, running=())
    check((status, log) == (0, ""), f"without Nextcloud, it looks for none: {status} {log}")
    status, _ = run(yuvomi)
    check(status == 1, f"  and a look that fails fails the hook: {status}")
    yuvomi.refused = {}
    yuvomi.cardav.clear()
    status, _ = run(yuvomi)
    check((status, yuvomi.writes) == (0, []), f"contacts someone disconnected do not come back: {yuvomi.writes}")


def check_photos():
    yuvomi = Yuvomi()
    run(yuvomi)
    ben, zoe, ann = (yuvomi.add_account(name, f"{name}@Example.com") for name in ("ben", "zoe", "ann"))
    # Someone else at zoe's address, and a guest whom any member may invite as ida.
    others = [yuvomi.add_account("eve", "zoe@example.com")]
    others += [yuvomi.add_account("ida", "ida@example.com", sso_only=False)]
    ann["avatar_data"] = "chosen"
    photos = {name: f"{name}s" for name in ("ben", "ann", "ida")}
    status, log = run(yuvomi, photos=photos | {"zoe": "x" * bootstrap.PHOTO_LIMIT})
    check((status, ben["avatar_data"]) == (0, "data:image/jpeg;base64,bens"), f"it gives LLDAP's photo: {ben} {log}")
    check(ann["avatar_data"] == "chosen", f"  not over the one someone chose: {ann}")
    check(not any(other["avatar_data"] for other in others), f"  nor to anyone else: {others}")
    check(zoe["avatar_data"] is None and "zoe's photo" in log, f"  and says which one is too large: {log}")
    ben["avatar_data"] = None
    status, _ = run(yuvomi, photos=photos | {"zoe": "zoes"})
    seen = (status, ben["avatar_data"], zoe["avatar_data"])
    check(seen == (0, None, "data:image/jpeg;base64,zoes"), f"one removed does not come back, zoe's comes: {seen}")
    yuvomi.refused = {f"/auth/users/{ben['id']}": REFUSED}
    (yuvomi.data / "yuvomi" / "connected.json").unlink()
    status, _ = run(yuvomi, photos=photos, signed_in=[ADMIN["email"]])
    done = (status, yuvomi.links())
    check(done == (1, [*bootstrap.LINKS]), f"a photo Yuvomi refuses fails the hook, not the links: {done}")


def check_quick_links():
    yuvomi = Yuvomi()
    status, log = run(yuvomi)
    seen = {link["url"]: link["name"] for link in yuvomi.quick_links}
    wanted = {"https://immich.example.com/": "Photos", "https://nextcloud.example.com/": "Fichiers et agenda"}
    # Started by the assistant's profile as well as by their own.
    wanted |= {"https://chat.example.com/": "Messages", "https://search.example.com/": "Recherche web"}
    check((status, seen) == (0, wanted), f"a quick link to each of the hub's services that is enabled: {seen} {log}")
    [layout] = yuvomi.preferences["dashboard_widgets_default"]
    check((layout["id"], layout["visible"]) == ("quicklinks", True), f"  on everyone's home: {layout}")

    yuvomi.quick_links = yuvomi.quick_links[1:]
    yuvomi.preferences["dashboard_widgets_default"] = None
    status, _ = run(yuvomi, enabled=("immich-server", "nextcloud", "navidrome", "yuvomi"))
    seen = [link["url"] for link in yuvomi.quick_links[3:]]
    check((status, seen) == (0, ["https://music.example.com/"]), f"one enabled since gets its own: {seen}")
    check(len(yuvomi.quick_links) == 4, f"  one removed does not come back: {yuvomi.quick_links}")
    check(yuvomi.preferences["dashboard_widgets_default"] is None, "  nor do they all, once hidden from the home")

    # Without Immich, whose link is gone, and Navidrome, whose link stays.
    run(yuvomi, enabled=("nextcloud",))
    status, _ = run(yuvomi, enabled=("immich-server", "nextcloud", "navidrome"))
    seen = sorted(link["name"] for link in yuvomi.quick_links)
    wanted = ["Fichiers et agenda", "Messages", "Musique", "Photos", "Recherche web"]
    check((status, seen) == (0, wanted), f"a service enabled again has its link, once: {seen}")

    # Every one of them, in a language the hub lacks.
    everything = {
        profile for service in bootstrap.read_json(bootstrap.HUB_SERVICES, []) for profile in service["profiles"]
    }
    yuvomi = Yuvomi()
    yuvomi.refused = {"/quick-links": REFUSED}
    status, _ = run(yuvomi, enabled=everything, DEFAULT_LANGUAGE="de-DE")
    done = (status, yuvomi.links())
    check(
        done == (1, ["calendar", "tasks", "contacts", "holidays", "quick links"]),
        f"one refused fails the hook alone: {done}",
    )
    yuvomi.refused = {}
    yuvomi.quick_links = [{"name": "Mine", "url": "https://immich.example.com/"}]
    status, _ = run(yuvomi, enabled=everything, DEFAULT_LANGUAGE="de-DE")
    names = [link["name"] for link in yuvomi.quick_links]
    check(names[:2] == ["Mine", "Files and calendar"], f"  and the next run adds them, but one made by hand: {names}")
    unknown = [link for link in yuvomi.quick_links[1:] if not re.fullmatch("[a-z0-9]+(-[a-z0-9]+)*", link["icon_name"])]
    check(status == 0 and not unknown, f"  each with an icon: {status} {unknown}")


def check_failures():
    """Each fails the run but not the other links, and the next one makes it."""
    timeout = subprocess.TimeoutExpired(["curl", "paperless-token"], 30)
    for name, lost, broken, options in (
        ("a Nextcloud that is not healthy", "calendar tasks contacts", {}, {"healthy": EVERYTHING[1:]}),
        ("an app password Nextcloud refuses", "calendar tasks contacts", {}, {"app_password": ""}),
        ("a Nextcloud account Yuvomi refuses", "calendar tasks", {"/calendar/caldav/accounts": REFUSED}, {}),
        ("a calendar Yuvomi refuses", "calendar tasks", {"/calendar/caldav/accounts/7/calendars": REFUSED}, {}),
        ("a list Yuvomi refuses", "tasks", {"/calendar/caldav/accounts/7/reminder-lists": REFUSED}, {}),
        ("a Nextcloud whose contacts Yuvomi refuses", "contacts", {"/contacts/cardav/accounts": REFUSED}, {}),
        ("an Immich that is not healthy", "immich", {}, {"healthy": EVERYTHING[::2]}),
        ("a screensaver Yuvomi refuses", "immich", {"/screensaver/config": REFUSED}, {}),
        ("a Paperless that is not healthy", "paperless", {}, {"healthy": EVERYTHING[:2]}),
        ("a Paperless Yuvomi refuses", "paperless", {"/documents/dms/accounts": REFUSED}, {}),
        ("an error the hook did not expect", "paperless", {"/documents/dms/accounts": timeout}, {}),
        ("preferences Yuvomi refuses", "holidays quick links", {"/preferences": REFUSED}, {}),
    ):
        yuvomi = Yuvomi()
        yuvomi.refused = broken
        status, log = run(yuvomi, signed_in=[ADMIN["email"]], **options)
        done = (status, yuvomi.links(), "paperless-token" in log)
        wanted = (1, [link for link in bootstrap.LINKS if link not in lost], False)
        check(done == wanted, f"{name} fails the hook, not the other links: {done} {log}")
        yuvomi.refused = {}
        status, log = run(yuvomi, signed_in=[ADMIN["email"]])
        done = (status, yuvomi.links())
        check(done == (0, [*bootstrap.LINKS]), f"  and the next run makes it: {done} {log}")

    yuvomi = Yuvomi(calendars=("personal/",))
    status, log = run(yuvomi)
    check((status, yuvomi.shown_calendars()) == (1, []), f"a Nextcloud without the Family calendar fails: {log}")
    yuvomi = Yuvomi()
    yuvomi.lists = ["chores_shared_by_ben/"]
    status, log = run(yuvomi)
    check((status, yuvomi.shown_lists()) == (1, []), f"  and so does one without the family's tasks: {log}")
    yuvomi = Yuvomi()
    status, log = run(yuvomi, routed=False, signed_in=[ADMIN["email"]])
    check(
        (status, yuvomi.links()) == (1, ["holidays", "quick links"]),
        f"nor is what Yuvomi cannot reach: {yuvomi.links()} {log}",
    )

    yuvomi = Yuvomi()
    yuvomi.refused = {"/auth/api-tokens": REFUSED}
    status, log = run(yuvomi)
    done = (status, yuvomi.open_sessions, "docs/AI.md" in log, "start over" in log)
    check(
        done == (1, 0, True, True), f"no token at all fails, for the assistant too, and says what to do: {done} {log}"
    )
    yuvomi.refused = {}
    status, log = run(yuvomi)
    check(status == 1 and "start over" in log, f"  at each run until an administrator signs in: {status} {log}")

    yuvomi = Yuvomi()
    run(yuvomi)
    yuvomi.add_account("ben", "ben@example.com")
    yuvomi.refused = {"/auth/users/3": REFUSED}
    status, log = run(yuvomi, administrators=(ADMIN, BEN), signed_in=[BEN["email"]])
    done = (status, yuvomi.links())
    check(done == (1, [*bootstrap.LINKS]), f"a promotion Yuvomi refuses does not cost the links: {done} {log}")

    for name, broken, options in (
        ("a member Yuvomi refuses", {"/auth/users": REFUSED}, {}),
        ("a token directory this user cannot read", {}, {"token_dir": False}),
    ):
        yuvomi = Yuvomi()
        yuvomi.refused = broken
        status, log = run(yuvomi, **options)
        done = (status, yuvomi.open_sessions, yuvomi.links(), "docs/AI.md" in log)
        wanted = (1, 0, ["calendar", "tasks", "contacts", "holidays", "quick links"], True)
        check(done == wanted, f"{name} costs the assistant's token alone: {done} {log}")


if __name__ == "__main__":
    check_later_runs(check_new_install())
    check_new_install_variants()
    check_address_books()
    check_photos()
    check_quick_links()
    check_failures()
    finish()
