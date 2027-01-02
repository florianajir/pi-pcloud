#!/usr/bin/env python3
"""Two families on the running stack: ann and ben of the household, cleo and dan
of another. In Nextcloud each finds and shares with their own alone, only the
second has a limited space, the household keeps its calendar and its albums, and
nobody finds a stranger in the chat. Forgejo opens to who signs in, never to a
password, Yuvomi shows the household its Family calendar and tasks, Paperless
the documents that are nobody's, and the first reaches the second, and Immich.

They sign in through Authelia, with the browser of tests/first-accounts.py, so it
only runs on CI's stack.
"""

import base64
import datetime
import hashlib
import hmac
import importlib
import json
import sys
import urllib.request
from urllib.parse import quote, unquote, urlencode

from testlib import check, create_lldap_account, docker, exit_and_stderr, finish, load_script, outsiders_gib

first_accounts = importlib.import_module("first-accounts")
assistant = load_script("openclaw-bootstrap.py")
matrix = load_script("openclaw_lib.py")
lldap_bootstrap = load_script("lldap-bootstrap.py")
paperless = load_script("paperless_lib.py")
yuvomi = load_script("yuvomi-bootstrap.py")
pilib = first_accounts.pilib
Browser, PASSWORD = first_accounts.Browser, first_accounts.PASSWORD

HOUSEHOLD, OTHERS = ("ann", "ben"), ("cleo", "dan")
FAMILY = "family-test"
IMMICH = f"https://immich.{first_accounts.HOST_NAME}"
# The hook's provider is the only one, so the first.
NEXTCLOUD_SIGN_IN = f"https://nextcloud.{first_accounts.HOST_NAME}/index.php/apps/user_oidc/login/1"
CHAT = f"chat.{first_accounts.HOST_NAME}"
FORGEJO = f"https://git.{first_accounts.HOST_NAME}"
YUVOMI = first_accounts.YUVOMI
PAPERLESS = f"https://docs.{first_accounts.HOST_NAME}"


def email_of(name):
    return f"{name}@example.com"


def lldap(query, **variables):
    return pilib.lldap_graphql(pilib.lldap_sign_in(), query, **variables)


def create_people():
    lldap(lldap_bootstrap.CREATE_GROUP, name=FAMILY)
    for name in HOUSEHOLD:
        create_lldap_account(pilib, "pi-lldap", name, PASSWORD, "household")
    for name in OTHERS:
        create_lldap_account(pilib, "pi-lldap", name, PASSWORD, FAMILY, "app-nextcloud", "app-immich")


def occ(*args):
    return docker("exec", "pi-nextcloud", "php", "occ", *args).stdout


def nextcloud_account(email):
    return json.loads(occ("user:info", email, "--output=json"))


class NextcloudAccount:
    """What someone does in Nextcloud, by the calls its pages make."""

    def __init__(self, name):
        self.uid = email_of(name)
        credentials = f"{self.uid}:{assistant.mint_app_password(self.uid, 'CI')}"
        self.headers = [
            f"Authorization: Basic {base64.b64encode(credentials.encode()).decode()}",
            "OCS-APIRequest: true",
            "Depth: 1",
        ]

    def ask(self, method, path, body=None, content="application/json"):
        headers = [*self.headers, f"Content-Type: {content}"]
        return pilib.docker_curl_status(method, f"http://nextcloud{path}", headers, body)

    def answer(self, method, path, body=None):
        status, answer = self.ask(method, path, body)
        if status not in (200, 207):
            sys.exit(f"families: Nextcloud answered {status} to {self.uid}'s {method} {path}: {answer[:500]}")
        return answer

    def people_seen(self):
        """{where Nextcloud lists people: the accounts it shows}"""
        search = "/ocs/v2.php/apps/files_sharing/api/v1/sharees?search=example.com&itemType=file&perPage=50&format=json"
        found = json.loads(self.answer("GET", search))["ocs"]["data"]
        menu = json.loads(self.answer("POST", "/index.php/contactsmenu/contacts", '{"filter": ""}'))
        book = f"/remote.php/dav/addressbooks/users/{self.uid}/z-server-generated--system/"
        # Each card is <backend>:<account>.vcf.
        cards = unquote(self.answer("PROPFIND", book)).split(".vcf<")[:-1]
        return {
            "the share dialog": {user["value"]["shareWith"] for user in found["users"] + found["exact"]["users"]},
            "the contacts menu": {contact["uid"] for contact in menu["contacts"]},
            "the address book": {card.rpartition(":")[2] for card in cards},
        }

    def share_a_file_with(self, name):
        """Nextcloud's status."""
        path = "/ocs/v2.php/apps/files_sharing/api/v1/shares?format=json"
        return self.ask("POST", path, json.dumps({"path": "/list.txt", "shareType": 0, "shareWith": email_of(name)}))[0]

    def share_a_contact(self, name):
        """In an address book of its own, shared with the family assistant."""
        book = f"/remote.php/dav/addressbooks/users/{self.uid}/ci/"
        card = ("BEGIN:VCARD", "VERSION:3.0", "UID:ci", f"FN:{name}", f"N:{name};;;;", "END:VCARD", "")
        create = (
            '<d:mkcol xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:carddav"><d:set><d:prop><d:resourcetype>'
            "<d:collection/><c:addressbook/></d:resourcetype></d:prop></d:set></d:mkcol>"
        )
        share = (
            '<o:share xmlns:d="DAV:" xmlns:o="http://owncloud.org/ns"><o:set>'
            f"<d:href>principal:principals/users/{assistant.FAMILY_NEXTCLOUD_ACCOUNT}</d:href></o:set></o:share>"
        )
        calls = [
            self.ask("MKCOL", book, create, "application/xml"),
            self.ask("PUT", f"{book}ci.vcf", "\r\n".join(card), "text/vcard"),
            self.ask("POST", book, share, "application/xml"),
        ]
        if [status for status, _ in calls] != [201, 201, 200]:
            sys.exit(f"families: Nextcloud answered {calls} to {self.uid} sharing a contact")


def check_nextcloud_groups():
    """LLDAP's admin has an account that occ made: until the sign-in, its one group
    is what nextcloud-groups-bootstrap.py copied."""
    seen = nextcloud_account(first_accounts.EMAIL)["groups"]
    check(seen == ["household"], f"Nextcloud's hook copies LLDAP's household: {seen}")
    Browser().sign_in(NEXTCLOUD_SIGN_IN)
    seen = sorted(nextcloud_account(first_accounts.EMAIL)["groups"])
    check(seen == ["admin", "household"], f"and a sign-in brings both of LLDAP's groups: {seen}")


def check_nextcloud():
    for name in (*HOUSEHOLD, *OTHERS):
        Browser(name).sign_in(NEXTCLOUD_SIGN_IN)
    # Nextcloud fills it from its own background jobs otherwise.
    occ("dav:sync-system-addressbook")

    for (name, mate), strangers in ((HOUSEHOLD, OTHERS), (OTHERS, HOUSEHOLD)):
        account = NextcloudAccount(name)
        for place, seen in account.people_seen().items():
            check(email_of(mate) in seen, f"{place} shows {name} their own family: {sorted(seen)}")
            check(seen.isdisjoint(map(email_of, strangers)), f"{place} shows {name} the other family: {sorted(seen)}")

        status, _ = account.ask("PUT", f"/remote.php/dav/files/{account.uid}/list.txt", "bread")
        check(status == 201, f"{name} writes a file: {status}")
        status = account.share_a_file_with(strangers[0])
        check(status == 403, f"Nextcloud refuses {name} to share it with the other family: {status}")
        status = account.share_a_file_with(mate)
        check(status == 200, f"and lets them share it with their own: {status}")

    for name, wanted in ((HOUSEHOLD[0], "none"), (OTHERS[0], f"{outsiders_gib()} GB")):
        seen = nextcloud_account(email_of(name))["quota"]
        check(seen == wanted, f"Nextcloud gives {name} a quota of {wanted}: {seen}")


def check_family_collections():
    """As openclaw-bootstrap.py shares them, with someone who has just joined."""
    secret = assistant.mint_app_password(assistant.FAMILY_NEXTCLOUD_ACCOUNT, "CI")
    ann = email_of("ann")
    [body] = assistant.share_requests([ann], [])
    for collection in (assistant.FAMILY_CALENDAR, assistant.FAMILY_TASKS):
        status, _ = assistant.family_dav(collection, secret, "POST", body)
        _, shares = assistant.read_family_shares(collection, secret)
        seen = (status, shares.get(ann))
        check(seen == (200, True), f"'{collection.name}' is shared with ann: {seen} {shares}")


def sign_in_to_immich(name):
    """As its web page does."""
    browser = Browser(name)
    asked = {"redirectUri": f"{IMMICH}/auth/login"}
    browser.sign_in(browser.json(f"{IMMICH}/api/oauth/authorize", asked)["url"])
    returned = next(url for url in reversed(browser.redirects.seen) if url.startswith(asked["redirectUri"]))
    browser.json(f"{IMMICH}/api/oauth/callback", {"url": returned})
    return browser


def check_immich():
    browsers = {name: sign_in_to_immich(name) for name in ("ann", "ben", "cleo")}
    accounts = {name: browser.json(f"{IMMICH}/api/users/me") for name, browser in browsers.items()}
    for name, wanted in (("ann", None), ("cleo", outsiders_gib() * 1024**3)):
        seen = accounts[name]["quotaSizeInBytes"]
        check(seen == wanted, f"Immich gives {name} a quota of {wanted}: {seen}")

    shared_with = [{"userId": accounts["ben"]["id"], "role": "editor"}]
    album = browsers["ann"].json(f"{IMMICH}/api/albums", {"albumName": "Garden", "albumUsers": shared_with})
    seen = [entry["id"] for entry in browsers["ben"].json(f"{IMMICH}/api/albums")]
    check(seen == [album["id"]], f"ben sees the album ann shares with him: {seen}")


def matrix_token(name):
    """A new account's: a first sign-in through Authelia would need Tuwunel to
    trust CI's certificate, so by the endpoint the assistant's bot is created with."""
    register = f"{matrix.TUWUNEL}/_synapse/admin/v1/register"
    key = pilib.read_stripped(pilib.resolve_data_location_path() / "tuwunel-secrets/registration_shared_secret")
    nonce = pilib.docker_curl_json(register)["nonce"]
    signed = "\0".join((nonce, name, PASSWORD, "notadmin"))
    mac = hmac.new(key.encode(), signed.encode(), hashlib.sha1).hexdigest()
    account = {"nonce": nonce, "username": name, "password": PASSWORD, "admin": False, "mac": mac}
    pilib.docker_curl_json("-H", "Content-Type: application/json", register, body=json.dumps(account))
    return matrix.matrix_login(f"@{name}:{CHAT}", PASSWORD, "families")


def check_chat():
    tokens = {name: matrix_token(name) for name in ("ann", "ben", "cleo")}

    def people_found(name, searched):
        body = {"search_term": searched, "limit": 10}
        status, found = matrix.matrix_api(tokens[name], "POST", "/_matrix/client/v3/user_directory/search", body)
        return status, [user["user_id"] for user in found.get("results", [])]

    for name, stranger in (("ann", "cleo"), ("cleo", "ann")):
        seen = people_found(name, stranger)
        check(seen == (200, []), f"{name}'s search for {stranger} finds nobody in the chat: {seen}")

    ben = f"@ben:{CHAT}"
    room = {"preset": "private_chat", "invite": [ben]}
    _, created = matrix.matrix_api(tokens["ann"], "POST", "/_matrix/client/v3/createRoom", room)
    joined = f"/_matrix/client/v3/join/{quote(created['room_id'], safe='')}"
    status, _ = matrix.matrix_api(tokens["ben"], "POST", joined, {})
    seen = people_found("ann", "ben")
    check((status, seen) == (200, (200, [ben])), f"and ann's finds ben, once they share a room: {status} {seen}")


def check_forgejo():
    _, page = Browser().open(f"{FORGEJO}/user/login")
    offered = ("/user/oauth2/authelia" in page, 'type="password"' in page)
    check(offered == (True, False), f"Forgejo's page offers Authelia, and no password: {offered}")

    # Of `admin`, as Forgejo's first account has to be (codeberg.org/forgejo/forgejo/issues/15068).
    # Not LLDAP's own `admin`: Forgejo reserves the name.
    create_lldap_account(pilib, "pi-lldap", "ada", PASSWORD, "household", "admin")
    ada = Browser("ada")
    ada.sign_in(f"{FORGEJO}/user/oauth2/authelia")
    # Who has no session is sent back to the sign-in page.
    url, _ = ada.open(f"{FORGEJO}/user/settings")
    check(url == f"{FORGEJO}/user/settings", f"and opens an account for ada through Authelia: {url}")

    forgejo = ("exec", "-u", "git", "pi-forgejo", "forgejo", "admin", "user")
    docker(*forgejo, "change-password", "--username", "ada", "--password", PASSWORD, "--must-change-password=false")
    made = docker(*forgejo, "generate-access-token", "--username", "ada", "--scopes", "read:user", "--raw").stdout
    seen = []
    for secret in (PASSWORD, made.strip()):
        basic = base64.b64encode(f"ada:{secret}".encode()).decode()
        headers = [f"Authorization: Basic {basic}"]
        seen.append(pilib.docker_curl_status("GET", "http://forgejo:3000/api/v1/user", headers)[0])
    check(seen == [401, 200], f"a password set on it opens nothing, and a token does: {seen}")


def add_to_family_calendar(title):
    secret = assistant.mint_app_password(assistant.FAMILY_NEXTCLOUD_ACCOUNT, "CI")
    credentials = base64.b64encode(f"{assistant.FAMILY_NEXTCLOUD_ACCOUNT}:{secret}".encode()).decode()
    day = datetime.date.today()
    event = [
        "BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//CI//families//EN", "BEGIN:VEVENT", "UID:families",
        f"DTSTAMP:{day:%Y%m%d}T000000Z", f"DTSTART;VALUE=DATE:{day:%Y%m%d}", f"SUMMARY:{title}",
        "END:VEVENT", "END:VCALENDAR", "",
    ]  # fmt: skip
    headers = [f"Authorization: Basic {credentials}", "Content-Type: text/calendar"]
    url = f"{assistant.FAMILY_CALENDAR.url}families.ics"
    status, answer = pilib.docker_curl_status("PUT", url, headers, "\r\n".join(event))
    if status != 201:
        sys.exit(f"families: Nextcloud answered {status} to an event in the Family calendar: {answer[:500]}")


def check_family_tasks(admin, ann):
    """Both ways between Yuvomi and ann's own Nextcloud, which a phone reads.
    The chore is the one the assistant added and ticked off in
    tests/openclaw-yuvomi-contract.mjs, run before this."""
    nextcloud = NextcloudAccount("ann")
    tasks = f"/remote.php/dav/calendars/{nextcloud.uid}/{assistant.FAMILY_TASKS.uri}_shared_by_family-assistant/"
    task = [
        "BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//CI//families//EN", "BEGIN:VTODO", "UID:families-task",
        f"DTSTAMP:{datetime.date.today():%Y%m%d}T000000Z", "SUMMARY:CI bins", "END:VTODO", "END:VCALENDAR", "",
    ]  # fmt: skip
    status, answer = nextcloud.ask("PUT", f"{tasks}families-task.ics", "\r\n".join(task), "text/calendar")
    check(status == 201, f"ann adds a task to the family's, in Nextcloud: {status} {answer[:200]}")
    admin.json(f"{YUVOMI}/calendar/caldav/reminders/sync", {})
    titles = [task["title"] for task in ann.json(f"{YUVOMI}/tasks")["data"]]
    check("CI bins" in titles, f"and finds it in Yuvomi: {titles}")
    listed = nextcloud.answer("GET", f"{tasks}?export").split("BEGIN:VTODO")
    done = ["STATUS:COMPLETED" in entry for entry in listed if "SUMMARY:Contract chore" in entry]
    check(done == [True], f"and in Nextcloud the assistant's chore, done: {done} of {len(listed) - 1}")


def check_yuvomi():
    """It links the account its hook creates to EMAIL's first sign-in, by the
    address, and everyone there sees the one calendar the hook connected."""
    admin, administrator = first_accounts.sign_in_to_yuvomi()
    ann, member = first_accounts.sign_in_to_yuvomi("ann")
    for account, name, role in ((administrator, pilib.LLDAP_ADMIN, "admin"), (member, "ann", "member")):
        seen = (account["username"], account["role"])
        check(seen == (name, role), f"Yuvomi signs {name} in as {role}: {seen}")
    offered = admin.json(f"{YUVOMI}/auth/oidc/config")["password_login_enabled"]
    check(offered is False, f"and takes no password once its administrator is linked: {offered}")

    calendars = [
        calendar
        for account in admin.json(f"{YUVOMI}/calendar/caldav/accounts")["data"]
        for calendar in admin.json(f"{YUVOMI}/calendar/caldav/accounts/{account['id']}/calendars")["data"]
    ]
    connected = [calendar["calendarName"] for calendar in calendars if calendar["enabled"]]
    check(connected == [assistant.FAMILY_CALENDAR.name], f"Its hook connected the Family calendar alone: {connected}")
    books = address_books(admin)
    check(len(books) > 0 and not any(books.values()), f"and its contacts, none of Nextcloud's own lists: {books}")
    # Yuvomi knows them by their address: another one turns the calendar off and
    # adds every contact again.
    found = [calendar["calendarUrl"] for calendar in calendars] + list(books)
    check(all(url.startswith("https://") for url in found), f"and both by Nextcloud's https:// address: {found}")
    services = pilib.read_json(yuvomi.HUB_SERVICES, [])
    enabled = [entry["host"] for entry in services if pilib.service_enabled(",".join(entry["profiles"]))]
    linked = [link["url"] for link in ann.json(f"{YUVOMI}/quick-links")["data"]]
    wanted = [f"https://{host}.{first_accounts.HOST_NAME}/" for host in enabled if host != "family"]
    check(linked == wanted, f"and gave ann a quick link to each of the hub's other services: {linked}")
    shown = [widget["id"] for widget in ann.json(f"{YUVOMI}/preferences")["data"]["dashboard_widgets"]]
    check(shown == ["quicklinks"], f"which ann's home shows, unlike Yuvomi's by default: {shown}")
    add_to_family_calendar("CI picnic")
    admin.json(f"{YUVOMI}/calendar/caldav/sync", {})
    titles = [event["title"] for event in ann.json(f"{YUVOMI}/calendar")["data"]]
    check("CI picnic" in titles, f"and ann finds there an event added in Nextcloud: {titles}")
    check_family_tasks(admin, ann)
    return admin


def address_books(admin):
    """{the address of one Yuvomi knows: whether it shows its contacts}"""
    accounts = admin.json(f"{YUVOMI}/contacts/cardav/accounts")["data"]
    return {
        book["url"]: bool(book["enabled"])
        for account in accounts
        for book in admin.json(f"{YUVOMI}/contacts/cardav/accounts/{account['id']}/addressbooks")["data"]
    }


def check_yuvomi_later(admin):
    """What its hook does at a later run, as every morning: ben has signed in
    since the first one, joined LLDAP's administrators and put a photo there,
    and ann shared a contact. With a language, which CI leaves empty, and so a
    country's holidays."""
    Browser("ben").sign_in(f"{YUVOMI}/auth/oidc/start")
    ids = {group["displayName"]: group["id"] for group in lldap(lldap_bootstrap.READ_GROUPS)["groups"]}
    lldap(lldap_bootstrap.ADD_MEMBER, user="ben", group=ids[pilib.ADMIN_GROUP])
    draw = "ob_start(); imagejpeg(imagecreatetruecolor(1, 1)); echo base64_encode(ob_get_clean());"
    photo = docker("exec", "pi-nextcloud", "php", "-r", draw).stdout
    lldap("mutation($user: UpdateUserInput!) { updateUser(user: $user) { ok } }", user={"id": "ben", "avatar": photo})
    NextcloudAccount("ann").share_a_contact("CI plumber")
    setting = pilib.get_env_value
    yuvomi.pilib.get_env_value = lambda key: "en-US" if key == "DEFAULT_LANGUAGE" else setting(key)
    status, messages = exit_and_stderr(yuvomi.main)
    accounts = {account["username"]: account for account in admin.json(f"{YUVOMI}/auth/users")["data"]}
    seen = (status, [name for name in accounts if f"{name} is an administrator in LLDAP" in messages])
    check(seen == (0, ["ben"]), f"Yuvomi's hook names ben, whom an administrator has yet to appoint: {seen} {messages}")
    seen = [name for name, account in accounts.items() if account["avatar_data"]]
    check(seen == ["ben"], f"and gives ben the photo they have in LLDAP: {seen}")
    [account] = admin.json(f"{YUVOMI}/contacts/cardav/accounts")["data"]
    admin.json(f"{YUVOMI}/contacts/cardav/accounts/{account['id']}/sync", {})
    names = [contact["name"] for contact in admin.json(f"{YUVOMI}/contacts")["data"]]
    seen = (sum(address_books(admin).values()), "CI plumber" in names)
    check(seen == (1, True), f"and shows the contact ann shared, from that address book alone: {seen} {names}")
    shown = admin.json(f"{YUVOMI}/preferences")["data"]
    seen = (shown["holiday_country"], shown["holiday_show_public"])
    check(seen == ("US", True), f"and shows the public holidays of the stack's language: {seen}")


def check_yuvomi_links(admin):
    """What its hook connected at its first run: CI gives EMAIL its accounts in
    Immich and Paperless before the hooks."""
    settings = admin.json(f"{YUVOMI}/screensaver/config")["data"]
    seen = (admin.json(f"{YUVOMI}/screensaver/test", {})["data"]["photoCount"], bool(settings["albumId"]))
    check(seen == (0, True), f"Yuvomi shows the photos of its own album, which is empty: {seen}")
    [account] = admin.json(f"{YUVOMI}/documents/dms/accounts")["data"]
    documents = admin.json(f"{YUVOMI}/documents/dms/search?account_id={account['id']}")["data"]
    found = [document["title"] for document in documents]
    check("CI ann's" in found, f"and its administrator finds Paperless's documents there: {found}")


def sign_in_to_paperless(name):
    """Its sign-in page posts a form by itself, which Django takes from its own
    address only."""
    browser, page_url = Browser(name), f"{PAPERLESS}/accounts/oidc/authelia/login/"
    form = first_accounts.HiddenForm(browser.open(page_url)[1])
    browser.sign_in(urllib.request.Request(page_url, urlencode(form.fields).encode(), {"Referer": page_url}))
    return browser


def add_document(title, owner=None):
    code = f"""
from django.contrib.auth.models import User
from documents.models import Document
owner = User.objects.filter(username={owner!r}).first()
document = {{"title": {title!r}, "checksum": {title!r}, "content": "CI", "mime_type": "text/plain"}}
print(Document.objects.create(owner=owner, **document).pk)
"""
    return paperless.django_shell(code, title)


def check_paperless():
    """ann has no permission of her own there: only the household group's."""
    ann = sign_in_to_paperless("ann")
    add_document("CI nobody's")
    add_document("CI ann's", "ann")
    add_document("CI another's", pilib.get_env_value("ADMIN_USER"))
    account = ann.json(f"{PAPERLESS}/api/ui_settings/")["user"]
    seen = (account["username"], account["is_superuser"])
    check(seen == ("ann", False), f"Paperless signs ann in, and not as an admin: {seen}")
    seen = sorted(found["title"] for found in ann.json(f"{PAPERLESS}/api/documents/?title__istartswith=CI")["results"])
    check(seen == ["CI ann's", "CI nobody's"], f"and shows them their own documents and nobody's, no other: {seen}")


def check_move():
    """dan joins the household in LLDAP, and does not sign in again. Last: the
    checks above have him in the other family."""
    ids = {group["displayName"]: group["id"] for group in lldap(lldap_bootstrap.READ_GROUPS)["groups"]}
    leave = "mutation($user: String!, $group: Int!) { removeUserFromGroup(userId: $user, groupId: $group) { ok } }"
    lldap(leave, user="dan", group=ids[FAMILY])
    lldap(lldap_bootstrap.ADD_MEMBER, user="dan", group=ids["household"])
    status, messages = exit_and_stderr(load_script("nextcloud-groups-bootstrap.py").main)
    seen = nextcloud_account(email_of("dan"))["groups"]
    check((status, seen) == (0, ["household"]), f"Nextcloud's hook moves dan to the household: {seen} {messages}")


def main():
    first_accounts.browse_through_traefik()
    # Mounted by compose.test.yaml. Nextcloud trusts the authorities of its own list only.
    occ("security:certificates:import", "/ci-tls/ca-cert.pem")
    create_people()
    check_nextcloud_groups()
    check_nextcloud()
    check_family_collections()
    check_immich()
    check_chat()
    check_forgejo()
    planner = check_yuvomi()
    check_paperless()
    check_yuvomi_links(planner)
    check_yuvomi_later(planner)
    check_move()
    finish()


if __name__ == "__main__":
    main()
