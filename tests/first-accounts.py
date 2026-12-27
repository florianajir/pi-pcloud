#!/usr/bin/env python3
"""The first accounts of a new install, on the running stack: until someone has
signed in to Open WebUI, and registered with Kavita, their hooks skip most of
their work.

Usage: first-accounts.py create   before the hooks: those two accounts, an
                                  environment in Dockhand, and a first look at
                                  Homepage, whose key files are still empty
       first-accounts.py check    after them: what they then set up, and that
                                  Authelia signs people in to these services,
                                  asks LLDAP's admin for a second factor, which
                                  opens Dockhand, refuses Beszel and Dockhand
                                  to who is no admin, finds or creates their
                                  account in Navidrome and FreshRSS, tells the
                                  hub who asks, and lets a device join the VPN

Every page is asked of Traefik, as a browser does. It writes accounts, so it
only runs where tests/ci-tls-store.sh has issued the certificate it trusts.
tests/families.py signs in to Nextcloud, Immich, Forgejo and Yuvomi with the same
browser.
"""

import base64
import hmac
import json
import re
import socket
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.request
from html.parser import HTMLParser
from urllib.parse import parse_qsl, quote, urlencode, urlsplit

from testlib import (
    ROOT,
    SUITE,
    check,
    create_lldap_account,
    docker,
    finish,
    load_script,
    rendered_compose,
    shell_value,
    wait_until,
)

pilib = load_script("pilib.py")

HOST_NAME = pilib.get_env_value("HOST_NAME")
EMAIL, PASSWORD = pilib.get_env_value("EMAIL"), pilib.get_env_value("PASSWORD")
AUTHELIA = f"https://auth.{HOST_NAME}"
BESZEL = f"https://beszel.{HOST_NAME}"
DOCKHAND = f"https://dockhand.{HOST_NAME}"
FRESHRSS = f"https://rss.{HOST_NAME}"
HEADSCALE = f"https://headscale.{HOST_NAME}"
HOMEPAGE = f"https://homepage.{HOST_NAME}"
HUB = f"https://hub.{HOST_NAME}"
KAVITA = f"https://kavita.{HOST_NAME}"
LLDAP = f"https://lldap.{HOST_NAME}"
NAVIDROME = f"https://music.{HOST_NAME}"
OPEN_WEBUI = f"https://ai.{HOST_NAME}"
YUVOMI = f"https://family.{HOST_NAME}/api/v1"
CI_AUTHORITY = pilib.resolve_data_location_path() / "traefik/ci-tls/ca-cert.pem"
TIMEOUT_S = 60
# Of the codes given to Authelia so far.
TOTP_PERIODS = set()


def query_of(url):
    return dict(parse_qsl(urlsplit(url).query))


def totp(key, period):
    """What an authenticator app shows for <key>, with the settings Authelia defaults to."""
    digest = hmac.digest(base64.b32decode(key + "=" * (-len(key) % 8)), period.to_bytes(8), "sha1")
    offset = digest[-1] & 15
    return f"{(int.from_bytes(digest[offset : offset + 4]) & 0x7FFFFFFF) % 10**6:06}"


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
                self.page = response.read().decode()
                return response.url, self.page
        except urllib.error.HTTPError as error:
            # Without the query, where Kavita takes its key.
            address = error.url.partition("?")[0]
            sys.exit(f"{SUITE}: {address} answered {error.code}: {error.read().decode()[:500]}")

    def json(self, url, body=None):
        data = None if body is None else json.dumps(body).encode()
        return json.loads(self.open(urllib.request.Request(url, data, {"Content-Type": "application/json"}))[1])

    def first_factor(self, **flow):
        return self.json(f"{AUTHELIA}/api/firstfactor", {"username": self.username, "password": PASSWORD, **flow})

    def second_factor(self, **flow):
        """With a key it gives the account, which Authelia knows by its name and not by its email."""
        command = ("authelia", "storage", "user", "totp", "generate", self.username, "--force")
        made = docker("exec", "pi-authelia", *command, "--config", "/config/configuration.yml").stdout
        key = re.search(r"[?&]secret=([A-Z2-7]+)", made)[1]
        # Authelia takes one code per account and period, even from a new key, and
        # accepts the next period's: a second sign-in need not wait for it.
        now = int(time.time()) // 30
        period = now + 1 if now in TOTP_PERIODS else now
        TOTP_PERIODS.add(period)
        return self.json(f"{AUTHELIA}/api/secondfactor/totp", {"token": totp(key, period), **flow})

    def sign_in(self, login_url):
        refusal = self.try_to_sign_in(login_url)
        if refusal:
            sys.exit(f"{SUITE}: {login_url} refused the sign-in: {refusal}")

    def try_to_sign_in(self, login_url):
        """From a service's sign-in link, through Authelia's portal, back to the
        service: the address that carried a refusal, if any."""
        url, _ = self.open(login_url)
        asked = query_of(url)
        if not url.startswith(AUTHELIA) or "flow_id" not in asked:
            sys.exit(f"{SUITE}: {login_url} led to {url}, not to Authelia's portal")
        flow = {"flow": asked["flow"], "flowID": asked["flow_id"]}
        answer = self.first_factor(**flow)
        # Nowhere to go yet: the client's policy wants a second factor.
        if "data" not in answer:
            answer = self.second_factor(**flow)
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
        return self.refusal(url)

    def refusal(self, url=""):
        """The address that carried one, if any, <url> being where it ended. Not
        the last alone: a service may move on to a page that drops the error."""
        return next((address for address in (*self.redirects.seen, url) if "error" in query_of(address)), "")


def sign_in_to_open_webui(username=EMAIL, email=EMAIL, role="admin"):
    browser = Browser(username)
    browser.sign_in(f"{OPEN_WEBUI}/oauth/oidc/login")
    account = browser.json(f"{OPEN_WEBUI}/api/v1/auths/")
    seen = (account["email"], account["role"])
    check(seen == (email, role), f"Open WebUI's account is the one signed in with, of role {role}: {seen}")
    return browser


def sign_in_to_yuvomi(username=EMAIL):
    """(a browser that may write there, the account Yuvomi gives it)."""
    browser = Browser(username)
    browser.sign_in(f"{YUVOMI}/auth/oidc/start")
    session = browser.json(f"{YUVOMI}/auth/me")
    browser.opener.addheaders.append(("X-CSRF-Token", session["csrfToken"]))
    return browser, session["user"]


def sign_in_to_homepage():
    browser = Browser()
    # Traefik wants a session on the portal before it shows any page of Homepage,
    # whose own script then posts this form.
    browser.first_factor()
    form = {"csrfToken": browser.json(f"{HOMEPAGE}/api/auth/csrf")["csrfToken"], "callbackUrl": HOMEPAGE}
    browser.open(f"{HOMEPAGE}/api/auth/signin/homepage-oidc", urlencode(form).encode())
    if not browser.json(f"{HOMEPAGE}/api/auth/session"):
        error = query_of(browser.refusal()).get("error")
        sys.exit(f"{SUITE}: Homepage opened no session after the sign-in through Authelia: {error}")
    return browser


def headscale_tile(browser):
    """The name of the node Homepage's page gets for its Headscale tile, or the
    HTTP status refusing it. Not the rest of the answer: the node's keys are in it."""
    tile = urlencode({"group": "Network", "service": "Headscale", "index": -1, "endpoint": "node"})
    try:
        with browser.opener.open(f"{HOMEPAGE}/api/services/proxy?{tile}", timeout=TIMEOUT_S) as response:
            return json.load(response)["node"]["name"]
    except urllib.error.HTTPError as error:
        return error.code


def create():
    sign_in_to_open_webui()
    # Not the LLDAP admin's address: signing in then has an account to provision.
    owner = {"username": "owner", "email": "owner@example.com", "password": PASSWORD}
    Browser().json(f"{KAVITA}/api/Account/register", owner)
    # Without a session, which Dockhand asks for once its hook has run.
    Browser().json(f"{DOCKHAND}/api/environments", {"name": "local", "connectionType": "socket"})
    # So that Homepage has read the key files before the hooks fill them, which
    # do not restart it. 401 is Headscale's: Homepage found the tile and asked.
    seen = headscale_tile(sign_in_to_homepage())
    check(seen == 401, f"Headscale refuses Homepage's tile until the hooks have run: {seen}")


def open_webui_settings(browser):
    """What Admin Settings shows, by the variable that sets it on a fresh install."""
    api = f"{OPEN_WEBUI}/api/v1"
    audio = browser.json(f"{api}/audio/config")
    return {
        **browser.json(f"{api}/system_model/config"),
        **browser.json(f"{api}/retrieval/config")["web"],
        **browser.json(f"{api}/configs/models/defaults"),
        **browser.json(f"{api}/configs/connectors"),
        **browser.json(f"{api}/auths/admin/config"),
        **browser.json(f"{OPEN_WEBUI}/ollama/config"),
        **{f"AUDIO_{way.upper()}_{name}": value for way in ("stt", "tts") for name, value in audio[way].items()},
        "DEFAULT_LOCALE": browser.json(f"{OPEN_WEBUI}/api/config")["default_locale"],
    }


def follows(setting, variable):
    """Whether <setting> has all that <variable> gives, which the API completes with defaults."""
    if isinstance(variable, dict):
        return isinstance(setting, dict) and all(follows(setting.get(key), value) for key, value in variable.items())
    if isinstance(variable, list):
        return isinstance(setting, list) and len(setting) == len(variable) and all(map(follows, setting, variable))
    return setting == variable


def parsed(text):
    try:
        return json.loads(text)
    except ValueError:
        return text


# What no settings route shows, and the connection compose.test.yaml turns off.
OPEN_WEBUI_UNREAD = (
    "CORS_", "DATABASE_URL", "ENABLE_OAUTH_", "ENABLE_OPENAI_API", "ENABLE_VERSION_", "OAUTH_", "OPENAI_API_",
    "OPENID_", "WEBUI_",
)  # fmt: skip


def check_open_webui_settings(browser):
    # By compose's names: one that a release renames is missing from the settings.
    declared = rendered_compose("open-webui")["services"]["open-webui"]["environment"]
    settings = open_webui_settings(browser)
    lost = [
        name
        for name, value in declared.items()
        if not name.startswith(OPEN_WEBUI_UNREAD) and not follows(settings.get(name), parsed(value))
    ]
    # Their names alone: a lost audio key shows the gateway's in its place.
    check(not lost, f"Open WebUI has the settings compose gives it: not {lost}")

    # From its code, as no route lists them: a category that a release adds is on
    # until compose turns it off, and its schemas then go with every message.
    code = docker("exec", "pi-open-webui", "cat", "open_webui/utils/tools.py").stdout
    calls = re.findall(r"(?<!def )is_builtin_tool_enabled\(([^)]*)\)", code)
    chosen = (settings["DEFAULT_MODEL_METADATA"] or {}).get("builtinTools", {})
    left_on = set()
    for category, _, default in (call.partition(",") for call in calls):
        name = category.strip(" \n'\"")
        if chosen.get(name, "False" not in default):
            left_on.add(name)
    check(left_on == {"web_search"}, f"Open WebUI gives a model no built-in tool but web search: {sorted(left_on)}")

    switches = {name: value for name, value in settings.items() if name.endswith("_GENERATION")}
    left_on = {name: value for name, value in switches.items() if value is not False}
    check(not left_on, f"Open WebUI generates nothing behind an answer: {left_on}")


def check_open_webui_visitor(browser):
    tool, model = (shell_value("open-webui-bootstrap.sh", name) for name in ("TOOLS_ID", "LLAMA_MODEL"))
    tools = [entry["id"] for entry in browser.json(f"{OPEN_WEBUI}/api/v1/tools/")]
    check(f"server:{tool}" in tools, f"Open WebUI offers the system-status tool to who is no admin: {tools}")
    # Refused without the hook's grant.
    meta = browser.json(f"{OPEN_WEBUI}/api/v1/models/model?id={model}")["meta"]
    check(f"server:{tool}" in meta.get("toolIds", []), f"and the local model, with that tool attached: {meta}")
    check(meta.get("suggestion_prompts"), "and with its suggestions")


def check_open_webui():
    browser = sign_in_to_open_webui()
    check_open_webui_settings(browser)

    # "Local" is what someone picks to keep a conversation at home.
    connections = browser.json(f"{OPEN_WEBUI}/openai/config")
    configs = connections["OPENAI_API_CONFIGS"]
    types = {
        url: configs.get(str(index), {}).get("connection_type", "external")
        for index, url in enumerate(connections["OPENAI_API_BASE_URLS"])
    }
    check("local" not in types.values(), f"Open WebUI marks no connection as local: {types}")
    wanted = {shell_value("open-webui-bootstrap.sh", name) for name in ("GATEWAY_URL", "OPENROUTER_URL")}
    check(wanted <= types.keys(), f"Open WebUI has both connections to the gateway: {sorted(types)}")

    # An admin is offered every tool and model, whatever their access rights.
    create_account("visitor")
    check_open_webui_visitor(sign_in_to_open_webui("visitor", "visitor@example.com", "user"))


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


def navidrome_account(username):
    """(name, whether an admin) of the account Navidrome opens for <username>."""
    browser = Browser(username)
    browser.sign_in(f"{NAVIDROME}/auth/plugin/oidc-login/authelia/login")
    # A refusal ends on the same page, without the session.
    settings = json.loads(json.loads(re.search(r'__APP_CONFIG__ = (".+")', browser.page)[1]))
    session = settings.get("session") or {}
    return session.get("username"), session.get("isAdmin")


def check_navidrome():
    seen = navidrome_account(pilib.LLDAP_ADMIN)
    wanted = (pilib.get_env_value("ADMIN_USER"), True)
    check(seen == wanted, f"Navidrome opens the account that has the name of who signs in: {seen}")
    seen = navidrome_account("visitor")
    check(seen == ("visitor", False), f"and creates one for who has none, no admin: {seen}")


def check_freshrss():
    browser = Browser("visitor")
    # mod_auth_openidc redirects only who takes HTML; anyone else gets a 401.
    browser.sign_in(urllib.request.Request(f"{FRESHRSS}/i/", headers={"Accept": "text/html"}))
    seen = re.findall(r'<span class="signout">\((.+?)\)</span>', browser.page)
    check(seen == ["visitor"], f"FreshRSS creates the account that has the name of who signs in: {seen}")


def check_lldap():
    browser = Browser(pilib.LLDAP_ADMIN)
    browser.first_factor()
    # Outside `admin`, the page would answer 403; and 401 to who takes no HTML.
    url, _ = browser.open(urllib.request.Request(LLDAP, headers={"Accept": "text/html"}))
    check(url.startswith(AUTHELIA), f"LLDAP's page asks its admin for a second factor: {url}")


def create_account(name):
    """Someone of the household who is no administrator."""
    create_lldap_account(pilib, "pi-lldap", name, PASSWORD, "household")


def dockhand_login_url(browser):
    [provider] = browser.json(f"{DOCKHAND}/api/auth/providers")["providers"]
    return DOCKHAND + provider["initiateUrl"]


def check_admins_only():
    create_account("outsider")
    [beszel] = Browser().json(f"{BESZEL}/api/collections/users/auth-methods")["oauth2"]["providers"]
    login_urls = {
        "Beszel": beszel["authURL"] + quote(f"{BESZEL}/api/oauth2-redirect", safe=""),
        "Dockhand": dockhand_login_url(Browser()),
    }
    for service, login_url in login_urls.items():
        refusal = Browser("outsider").try_to_sign_in(login_url)
        denied = query_of(refusal).get("error") == "access_denied"
        check(denied, f"Authelia refuses {service} to an account outside `admin`: {refusal or 'let in'}")


def check_dockhand():
    browser = Browser(pilib.LLDAP_ADMIN)
    seen = browser.json(f"{DOCKHAND}/api/auth/session")
    check(seen == {"authenticated": False, "authEnabled": True}, f"Dockhand asks for a sign-in: {seen}")
    browser.sign_in(dockhand_login_url(browser))
    account = browser.json(f"{DOCKHAND}/api/auth/session")["user"]
    admin = pilib.get_env_value("ADMIN_USER")
    seen = (account["username"], account["isAdmin"])
    check(seen == (admin, True), f"and signs an admin in: {seen}")
    [environment] = browser.json(f"{DOCKHAND}/api/environments")
    [channel] = browser.json(f"{DOCKHAND}/api/environments/{environment['id']}/notifications")
    seen = channel["eventTypes"]
    check(seen == ["container_oom"], f"Dockhand's environment tells ntfy of OOM kills alone: {seen}")

    # What `make rotate-password-full` runs. Last: it ends the session above.
    hook = [sys.executable, str(ROOT / "scripts/dockhand-oidc-bootstrap.py"), "rotate-password"]
    rotation = subprocess.run(hook, capture_output=True, text=True)
    seen = (rotation.returncode, rotation.stdout.strip())
    check(seen == (0, admin), f"Dockhand's local administrator takes a new password: {seen} {rotation.stderr}")


def check_homepage():
    seen = headscale_tile(sign_in_to_homepage())
    check(seen == "tailscale", f"Homepage's Headscale tile shows the Pi's node: {seen}")


def check_hub():
    """The page Caddy fills in from what Authelia says of who asks."""
    browser = Browser("visitor")
    url, _ = browser.open(urllib.request.Request(HUB, headers={"Accept": "text/html"}))
    check(url.startswith(AUTHELIA), f"The hub sends who is not signed in to the portal: {url}")
    browser.first_factor()
    _, page = browser.open(HUB)
    check(f'href="{KAVITA}"' in page, "and shows its services to someone of the household")

    create_lldap_account(pilib, "pi-lldap", "guest", PASSWORD, displayName="Zoé")
    guest = Browser("guest")
    guest.first_factor()
    # Forged, they would open the page to anyone: Traefik drops them.
    guest.opener.addheaders += [("Remote-Groups", "household"), ("Remote-Name", "Forged")]
    _, page = guest.open(HUB)
    check("Your account has no service yet" in page, "and tells someone in no group whom to ask, whatever they claim")
    check("<h1>Hello Zoé</h1>" in page, "by the name LLDAP has")


def check_vpn():
    """A device LLDAP's admin joins from: Headscale has to name the account as
    LLDAP does, since that is how the policy names the household."""
    device = f"{SUITE}-device"

    def status():
        return json.loads(docker("exec", device, "tailscale", "status", "--json", check=False).stdout or "{}")

    docker(
        "run", "--detach", "--name", device, "--network", "frontend",
        "--add-host", f"headscale.{HOST_NAME}:{pilib.docker_dns_address('traefik')}",
        "--volume", f"{CI_AUTHORITY}:/ca.pem:ro", "--env", "SSL_CERT_FILE=/ca.pem", "--entrypoint", "tailscaled",
        rendered_compose("all")["services"]["tailscale"]["image"],
        "--tun=userspace-networking", "--state=mem:", "--no-logs-no-support",
    )  # fmt: skip
    try:
        wait_until(lambda: "BackendState" in status(), TIMEOUT_S)
        docker("exec", "--detach", device, "tailscale", "up", f"--login-server={HEADSCALE}", "--accept-dns=false")
        wait_until(lambda: status().get("AuthURL"), TIMEOUT_S)
        browser = Browser(pilib.LLDAP_ADMIN)
        browser.sign_in(status()["AuthURL"])
        # Headscale then asks which device it is about to register.
        confirm = HiddenForm(browser.open(browser.redirects.seen[-1])[1])
        browser.open(confirm.action, urlencode(confirm.fields).encode())
        joined = wait_until(lambda: status().get("BackendState") == "Running", TIMEOUT_S)
        seen = sorted(peer["HostName"] for peer in (status().get("Peer") or {}).values())
        check(joined and "tailscale" in seen, f"a device of LLDAP's admin joins the VPN, and sees the Pi: {seen}")
    finally:
        docker("rm", "--force", "--volumes", device, check=False)


def browse_through_traefik():
    """Every name leads to Traefik, on CI's stack alone."""
    if not CI_AUTHORITY.exists():
        sys.exit(f"{SUITE}: no {CI_AUTHORITY}: this is not CI's stack")
    traefik, resolve = pilib.docker_dns_address("traefik"), socket.getaddrinfo
    socket.getaddrinfo = lambda _host, *args: resolve(traefik, *args)


def main():
    commands = {
        "create": (create,),
        "check": (
            check_open_webui,
            check_kavita,
            check_navidrome,
            check_freshrss,
            check_lldap,
            check_admins_only,
            check_dockhand,
            check_homepage,
            check_hub,
            check_vpn,
        ),
    }
    if len(sys.argv) != 2 or sys.argv[1] not in commands:
        sys.exit(f"usage: {SUITE}.py <{'|'.join(commands)}>")
    browse_through_traefik()
    for step in commands[sys.argv[1]]:
        step()
    finish()


if __name__ == "__main__":
    main()
