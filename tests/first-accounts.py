#!/usr/bin/env python3
"""The first accounts of a new install, on the running stack: until someone has
signed in to Open WebUI, and registered with Kavita, their hooks skip most of
their work.

Usage: first-accounts.py create   before the hooks: those two accounts, and a
                                  first look at Homepage, whose key files are
                                  still empty
       first-accounts.py check    after them: what they then set up, and that
                                  Authelia signs people in to both services and
                                  to Homepage, asks LLDAP's admin for a second
                                  factor, and refuses Beszel to who is no admin
       first-accounts.py check-nextcloud   after them too: which LLDAP groups
                                  Nextcloud follows. Apart, since a pull request
                                  boots it without the services above

Every page is asked of Traefik, as a browser does. It writes accounts, so it
only runs where tests/ci-tls-store.sh has issued the certificate it trusts.
"""

import json
import socket
import ssl
import sys
import urllib.error
import urllib.request
from html.parser import HTMLParser
from urllib.parse import parse_qsl, quote, urlencode, urlsplit

from testlib import ROOT, SUITE, check, docker, finish, load_script, rendered_compose, shell_value, wait_until

pilib = load_script("pilib.py")

HOST_NAME = pilib.get_env_value("HOST_NAME")
EMAIL, PASSWORD = pilib.get_env_value("EMAIL"), pilib.get_env_value("PASSWORD")
AUTHELIA = f"https://auth.{HOST_NAME}"
BESZEL = f"https://beszel.{HOST_NAME}"
HOMEPAGE = f"https://homepage.{HOST_NAME}"
KAVITA = f"https://kavita.{HOST_NAME}"
LLDAP = f"https://lldap.{HOST_NAME}"
NEXTCLOUD = f"https://nextcloud.{HOST_NAME}"
OPEN_WEBUI = f"https://ai.{HOST_NAME}"
CI_AUTHORITY = pilib.resolve_data_location_path() / "traefik/ci-tls/ca-cert.pem"
TIMEOUT_S = 60
TILE_TIMEOUT_S = 30


def query_of(url):
    return dict(parse_qsl(urlsplit(url).query))


class HiddenForm(HTMLParser):
    """The form a page submits by itself: where to, and its fields."""

    def __init__(self, page):
        super().__init__()
        self.action = ""
        self.fields = {}
        self.feed(page)

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        if tag == "form":
            self.action = attributes.get("action") or ""
        elif tag == "input" and attributes.get("name"):
            self.fields[attributes["name"]] = attributes.get("value") or ""


class Redirects(urllib.request.HTTPRedirectHandler):
    """Keeps every address it is sent to, not only the last."""

    def __init__(self):
        self.seen = []

    def redirect_request(self, *args):
        self.seen.append(args[-1])
        return super().redirect_request(*args)


class Browser:
    """What signing in needs of one: cookies, redirects and that form."""

    def __init__(self, username=EMAIL):
        self.username = username
        https = urllib.request.HTTPSHandler(context=ssl.create_default_context(cafile=str(CI_AUTHORITY)))
        self.redirects = Redirects()
        self.opener = urllib.request.build_opener(https, urllib.request.HTTPCookieProcessor(), self.redirects)

    def open(self, request, data=None):
        """(the address it ends on, the page)."""
        try:
            with self.opener.open(request, data, TIMEOUT_S) as response:
                return response.url, response.read().decode()
        except urllib.error.HTTPError as error:
            # Without the query, where Kavita takes its key.
            address = error.url.partition("?")[0]
            sys.exit(f"{SUITE}: {address} answered {error.code}: {error.read().decode()[:500]}")

    def json(self, url, body=None):
        data = None if body is None else json.dumps(body).encode()
        return json.loads(self.open(urllib.request.Request(url, data, {"Content-Type": "application/json"}))[1])

    def first_factor(self, **flow):
        return self.json(f"{AUTHELIA}/api/firstfactor", {"username": self.username, "password": PASSWORD, **flow})

    def sign_in(self, login_url):
        refusal = self.try_to_sign_in(login_url)
        if refusal:
            sys.exit(f"{SUITE}: {login_url} refused the sign-in: {refusal}")

    def try_to_sign_in(self, login_url):
        """From a service's sign-in link, through Authelia's portal, back to the
        service: the address that carried a refusal, if any."""
        url, _ = self.open(login_url)
        flow = query_of(url)
        if not url.startswith(AUTHELIA) or "flow_id" not in flow:
            sys.exit(f"{SUITE}: {login_url} led to {url}, not to Authelia's portal")
        answer = self.first_factor(flow=flow["flow"], flowID=flow["flow_id"])
        url, page = self.open(answer["data"]["redirect"])

        # Whatever the client's consent_mode, for one that asks for offline_access.
        if url.startswith(f"{AUTHELIA}/consent/"):
            flow_id = query_of(url)["flow_id"]
            asked = self.json(f"{AUTHELIA}/api/oidc/consent?flow_id={flow_id}")["data"]
            consent = {"flow_id": flow_id, "client_id": asked["client_id"], "consent": True, "claims": asked["claims"]}
            answer = self.json(f"{AUTHELIA}/api/oidc/consent", consent)
            url, page = self.open(answer["data"]["redirect_uri"])

        # response_mode=form_post.
        if url.startswith(AUTHELIA):
            form = HiddenForm(page)
            if not form.action:
                sys.exit(f"{SUITE}: signing in to {login_url} stopped at {url}")
            url, _ = self.open(form.action, urlencode(form.fields).encode())
        # Not the last alone: a service may move on to a page that drops the error.
        return next((address for address in (*self.redirects.seen, url) if "error" in query_of(address)), "")


def sign_in_to_open_webui():
    browser = Browser()
    browser.sign_in(f"{OPEN_WEBUI}/oauth/oidc/login")
    account = browser.json(f"{OPEN_WEBUI}/api/v1/auths/")
    seen = (account["email"], account["role"])
    check(seen == (EMAIL, "admin"), f"Open WebUI's first account is the one signed in with, an admin: {seen}")
    return browser


def sign_in_to_homepage():
    browser = Browser()
    # Traefik wants a session on the portal before it shows any page of Homepage,
    # whose own script then posts this form.
    browser.first_factor()
    form = {"csrfToken": browser.json(f"{HOMEPAGE}/api/auth/csrf")["csrfToken"], "callbackUrl": HOMEPAGE}
    browser.open(f"{HOMEPAGE}/api/auth/signin/homepage-oidc", urlencode(form).encode())
    if not browser.json(f"{HOMEPAGE}/api/auth/session"):
        errors = [query_of(address)["error"] for address in browser.redirects.seen if "error" in query_of(address)]
        sys.exit(f"{SUITE}: Homepage opened no session after the sign-in through Authelia: {errors}")
    return browser


def headscale_tile(browser):
    """(the HTTP status, the node's name) Homepage's page gets for its Headscale
    tile. Not the rest of the answer: the node's keys are in it."""
    tile = urlencode({"group": "Network", "service": "Headscale", "index": -1, "endpoint": "node"})
    try:
        with browser.opener.open(f"{HOMEPAGE}/api/services/proxy?{tile}", timeout=TIMEOUT_S) as response:
            return response.status, json.load(response).get("node", {}).get("name")
    except urllib.error.HTTPError as error:
        return error.code, None


def create():
    sign_in_to_open_webui()
    # Not the LLDAP admin's address: signing in then has an account to provision.
    owner = {"username": "owner", "email": "owner@example.com", "password": PASSWORD}
    Browser().json(f"{KAVITA}/api/Account/register", owner)
    # So that Homepage has read the key files before the hooks fill them, which
    # do not restart it. 401 is Headscale's: Homepage found the tile and asked.
    seen = headscale_tile(sign_in_to_homepage())
    check(seen == (401, None), f"Headscale refuses Homepage's tile until the hooks have run: {seen}")


def check_open_webui():
    browser = sign_in_to_open_webui()
    tool = "server:" + shell_value("open-webui-bootstrap.sh", "TOOLS_ID")
    tools = [entry["id"] for entry in browser.json(f"{OPEN_WEBUI}/api/v1/tools/")]
    check(tool in tools, f"Open WebUI offers the system-status tool: {tools}")

    # By compose's names too: one that a release renames shows up as None.
    declared = rendered_compose("open-webui")["services"]["open-webui"]["environment"]
    settings = browser.json(f"{OPEN_WEBUI}/api/v1/system_model/config")
    switches = {name: settings.get(name) for name in (*declared, *settings) if name.endswith("_GENERATION")}
    left_on = {name: value for name, value in switches.items() if value is not False}
    check(not left_on, f"Open WebUI generates nothing behind an answer: {left_on}")

    # "Local" is what someone picks to keep a conversation at home.
    connections = browser.json(f"{OPEN_WEBUI}/openai/config")
    configs = connections["OPENAI_API_CONFIGS"]
    types = {
        url: configs.get(str(index), {}).get("connection_type", "external")
        for index, url in enumerate(connections["OPENAI_API_BASE_URLS"])
    }
    check("local" not in types.values(), f"Open WebUI marks no connection as local: {types}")


def kavita_libraries(browser):
    return sorted(library["name"] for library in browser.json(f"{KAVITA}/api/Library/libraries"))


def check_kavita():
    wanted = sorted(
        library["name"] for library in json.loads(shell_value("kavita-library-bootstrap.sh", "DESIRED_LIBRARIES"))
    )

    owner = Browser()
    key = pilib.read_stripped(ROOT / "config/homepage/secrets/kavita_api_key")
    query = urlencode({"apiKey": key, "pluginName": SUITE})
    token = owner.json(f"{KAVITA}/api/Plugin/authenticate?{query}", {})["token"]
    owner.opener.addheaders.append(("Authorization", f"Bearer {token}"))
    seen = kavita_libraries(owner)
    check(seen == wanted, f"Homepage's key opens Kavita, which has its libraries: {seen}")

    person = Browser()
    person.sign_in(f"{KAVITA}/oidc/login")
    email = person.json(f"{KAVITA}/api/Account")["email"]
    check(email == EMAIL, f"Kavita creates an account for who signs in through Authelia: {email}")
    seen = kavita_libraries(person)
    check(seen == wanted, f"and shows it every library: {seen}")


def check_lldap():
    browser = Browser(pilib.LLDAP_ADMIN)
    browser.first_factor()
    # Outside `admin`, the page would answer 403; and 401 to who takes no HTML.
    url, _ = browser.open(urllib.request.Request(LLDAP, headers={"Accept": "text/html"}))
    check(url.startswith(AUTHELIA), f"LLDAP's page asks its admin for a second factor: {url}")


def create_account(name):
    """An LLDAP account in no group, which signs in with PASSWORD."""
    token = pilib.lldap_sign_in()
    account = {"id": name, "email": f"{name}@example.com"}
    pilib.lldap_graphql(token, "mutation($user: CreateUserInput!) { createUser(user: $user) { id } }", user=account)
    docker(
        "exec", "-e", f"LLDAP_USER_PASSWORD={PASSWORD}", "pi-lldap", "/app/lldap_set_password",
        "--base-url", "http://localhost:17170", "--token", token, "--username", name,
    )  # fmt: skip


def check_beszel():
    create_account("outsider")
    browser = Browser("outsider")
    [provider] = browser.json(f"{BESZEL}/api/collections/users/auth-methods")["oauth2"]["providers"]
    refusal = browser.try_to_sign_in(provider["authURL"] + quote(f"{BESZEL}/api/oauth2-redirect", safe=""))
    denied = query_of(refusal).get("error") == "access_denied"
    check(denied, f"Authelia refuses Beszel to an account outside `admin`: {refusal or 'let in'}")


def check_homepage():
    browser, wanted = sign_in_to_homepage(), (200, "tailscale")
    shown = wait_until(lambda: headscale_tile(browser) == wanted, TILE_TIMEOUT_S)
    check(shown, f"Homepage's Headscale tile shows the Pi's node: {headscale_tile(browser)}")


def check_nextcloud():
    # Mounted by compose.test.yaml. Nextcloud trusts the authorities of its own list only.
    docker("exec", "pi-nextcloud", "php", "occ", "security:certificates:import", "/ci-tls/ca-cert.pem")

    # LLDAP's admin, in `household` too. The hook's provider is the only one, so the first.
    Browser().sign_in(f"{NEXTCLOUD}/index.php/apps/user_oidc/login/1")
    account = json.loads(docker("exec", "pi-nextcloud", "php", "occ", "user:info", EMAIL, "--output=json").stdout)
    check(account["groups"] == ["admin"], f"Nextcloud follows LLDAP's `admin` group alone: {account['groups']}")


def main():
    commands = {
        "create": (create,),
        "check": (check_open_webui, check_kavita, check_lldap, check_beszel, check_homepage),
        "check-nextcloud": (check_nextcloud,),
    }
    if len(sys.argv) != 2 or sys.argv[1] not in commands:
        sys.exit(f"usage: {SUITE}.py <{'|'.join(commands)}>")
    if not CI_AUTHORITY.exists():
        sys.exit(f"{SUITE}: no {CI_AUTHORITY}: this is not CI's stack")

    # Every name leads to Traefik.
    traefik, resolve = pilib.docker_dns_address("traefik"), socket.getaddrinfo
    socket.getaddrinfo = lambda _host, *args: resolve(traefik, *args)

    for step in commands[sys.argv[1]]:
        step()
    finish()


if __name__ == "__main__":
    main()
