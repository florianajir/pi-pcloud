#!/usr/bin/env python3
"""Who opens what: one account per LLDAP group, against every OIDC client and
every gated host of Authelia's template, and the quota Immich and Nextcloud read.
Then what authelia-ntfy-watch.sh makes of the log lines Authelia writes.

Boots the pinned LLDAP and Authelia on a network with no way out, with the
configuration authelia-pre-start.sh renders and the groups lldap-bootstrap.py
creates. The services need not run: Authelia answers a sign-in with a code or a
refusal, and Traefik's question with a status. Only the sessions and the storage
differ from the stack's, in memory and in SQLite, which the CI boot covers.
Touches nothing of the running stack. Run with `make authelia-check`.
"""

import base64
import contextlib
import hashlib
import http.client
import json
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

from testlib import (
    AUTHELIA_TEMPLATE,
    OPEN_TO_ANY_ACCOUNT,
    ROOT,
    JsonStub,
    authelia_access,
    check,
    container_address,
    container_options,
    create_lldap_account,
    docker,
    ensure_image,
    exit_and_stderr,
    finish,
    healthy,
    load_script,
    outsiders_gib,
    print_logs,
    rendered_compose,
    run_sh,
    serve,
    wait_until,
)

HOST_NAME = "contract.test"
PORTAL = f"https://auth.{HOST_NAME}"
READY_S = 60
ALERT_S = 15

# Of someone who gave their password already, the portal asks for a second factor.
OPEN, REFUSED, SIGN_IN = "opens", "is refused", "asks to sign in"

# Everything not named here belongs to the household.
ADMIN_CLIENTS = {"agentgateway", "beszel", "dockhand", "grafana", "headplane"}
ADMIN_HOSTS = {"backrest", "grafana", "headscale", "lldap", "maigret", "openclaw", "pihole", "traefik", "vault"}
# What someone outside the household can be given, as OIDC clients.
OFFERED = {
    "app-audiobooks": "audiobookshelf",
    "app-chat": "tuwunel",
    "app-immich": "immich",
    "app-kavita": "kavita",
    "app-nextcloud": "nextcloud",
}
# The hosts that open without the VPN, and to whom.
WITHOUT_VPN = {"audiobooks": "app-audiobooks", "kavita": "app-kavita"}
GROUPS = ("admin", "household", *OFFERED)

# What the ISP gives the line, next to the default ALLOW_IP_RANGES.
LAN6, HAIRPIN = "2001:db8:1:2::", "198.51.100.7"
INSIDE = ("192.168.1.20", "100.64.0.9", "172.30.11.1", f"{LAN6}20", HAIRPIN)
OUTSIDE = ("203.0.113.9", "192.168.2.20", "198.51.100.8", "2001:db8:1:3::20")
# What Kavita and Audiobookshelf send with each call to their API.
APP_TOKEN = {"Authorization": "Bearer issued-by-the-service"}


def write_project(project):
    template = project / AUTHELIA_TEMPLATE
    template.parent.mkdir(parents=True)
    shutil.copy(ROOT / AUTHELIA_TEMPLATE, template)
    settings = f"DATA_LOCATION={project}/data\nHOST_LAN_SUBNET6={LAN6}/64\nWAN_HAIRPIN_IP={HAIRPIN}/32\n"
    (project / ".env").write_text(settings)


def without_databases(rendered):
    """The configuration with its sessions in memory and its storage in SQLite."""
    rendered, redis = re.subn(r"^  redis:\n(?:    .*\n)+", "", rendered, flags=re.MULTILINE)
    rendered, postgres = re.subn(
        r"^  postgres:\n(?:    .*\n)+", "  local:\n    path: /tmp/db.sqlite3\n", rendered, flags=re.MULTILINE
    )
    if (redis, postgres) != (1, 1):
        sys.exit("authelia-contract: the template no longer has one redis and one postgres section")
    return rendered


def start(service, name, network, *options):
    values = {key: value for key, value in service["environment"].items() if not key.endswith("_FILE")}
    given = container_options({**service, "environment": values}, LLDAP_LDAP_USER_EMAIL=f"admin@{HOST_NAME}")
    docker("create", "--name", name, "--network", network, *given, *options, service["image"])


def wait_healthy(service, name):
    ready = wait_until(lambda: healthy(service, name), READY_S)
    if not ready:
        print_logs(name)
    check(ready, f"{name} is healthy within {READY_S} s")
    return ready


class Visitor:
    """Someone in front of the portal."""

    def __init__(self, address):
        self.address, self.cookie = address, ""

    def sign_in(self, username, password, **headers):
        body = {"username": username, "password": password, "keepMeLoggedIn": False}
        status, answered, _ = self.ask("/api/firstfactor", json.dumps(body), **headers)
        if status == 200:
            self.cookie = answered["Set-Cookie"].partition(";")[0]
        return status

    def ask(self, path, body=None, **headers):
        """(status, headers, body) of one call, redirects not followed. Traefik's headers, as it is not there."""
        sent = {
            "X-Forwarded-Proto": "https",
            "X-Forwarded-Host": urlsplit(PORTAL).netloc,
            "Accept": "text/html",
            "Content-Type": "application/json",
            "Cookie": self.cookie,
            **headers,
        }
        connection = http.client.HTTPConnection(self.address, 9091, timeout=10)
        try:
            connection.request("GET" if body is None else "POST", path, body, sent)
            response = connection.getresponse()
            return response.status, response.headers, response.read()
        finally:
            connection.close()

    def open_host(self, host, path="/", source=OUTSIDE[0], **headers):
        asked = {
            "X-Forwarded-Method": "GET",
            "X-Forwarded-Host": f"{host}.{HOST_NAME}",
            "X-Forwarded-URI": path,
            "X-Forwarded-For": source,
            **headers,
        }
        status, answered, _ = self.ask("/api/authz/forward-auth", **asked)
        if (answered["Location"] or "").startswith(f"{PORTAL}/"):
            return SIGN_IN
        return {200: OPEN, 403: REFUSED}.get(status, f"answers {status}")


class Session(Visitor):
    """Someone signed in to the portal with their password."""

    def __init__(self, address, username, password):
        super().__init__(address)
        status = self.sign_in(username, password)
        if status != 200:
            sys.exit(f"authelia-contract: {username} could not sign in to the portal: {status}")

    def authorize(self, client_id, redirect_uri, verifier, **asked):
        """(status, the address it sends the browser to)."""
        challenge = hashlib.sha256(verifier.encode()).digest()
        query = {
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": "openid",
            "state": secrets.token_hex(8),
            "nonce": secrets.token_hex(8),
            "code_challenge_method": "S256",
            "code_challenge": base64.urlsafe_b64encode(challenge).rstrip(b"=").decode(),
            **asked,
        }
        status, headers, _ = self.ask(f"/api/oidc/authorization?{urlencode(query)}")
        return status, headers["Location"] or ""

    def sign_in_to(self, client_id, redirect_uri):
        status, location = self.authorize(client_id, redirect_uri, secrets.token_urlsafe(32))
        if location.startswith(f"{PORTAL}/"):
            return SIGN_IN
        answer = parse_qs(urlsplit(location).query)
        if not location.startswith(redirect_uri):
            return f"answers {status}"
        if "code" in answer:
            return OPEN
        [error] = answer["error"]
        return REFUSED if error == "access_denied" else error

    def claims_for(self, client_id, redirect_uri, client_secret, **asked):
        """What the client reads after a sign-in: the claims of the ID token, and UserInfo's."""
        verifier = secrets.token_urlsafe(32)
        _, location = self.authorize(client_id, redirect_uri, verifier, **asked)
        exchange = {
            "grant_type": "authorization_code",
            "code": parse_qs(urlsplit(location).query)["code"][0],
            "redirect_uri": redirect_uri,
            "code_verifier": verifier,
            "client_id": client_id,
            "client_secret": client_secret,
        }
        form = {"Content-Type": "application/x-www-form-urlencoded"}
        tokens = json.loads(self.ask("/api/oidc/token", urlencode(exchange), **form)[2])
        bearer = {"Authorization": f"Bearer {tokens['access_token']}"}
        payload = tokens["id_token"].split(".")[1]
        id_token = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        return id_token, json.loads(self.ask("/api/oidc/userinfo", **bearer)[2])


def expected(group, opens_to):
    if group not in opens_to:
        return REFUSED
    return SIGN_IN if group == "admin" else OPEN


def check_access(session, group, access):
    """What one account gets everywhere, reported by service."""
    for client, spec in access["clients"].items():
        opens_to = {"admin"} if client in ADMIN_CLIENTS else {"household"}
        opens_to |= {offered for offered, service in OFFERED.items() if client == service}
        if client == "headscale":
            # How they reach the rest of what they are offered.
            opens_to |= OFFERED.keys() - WITHOUT_VPN.values()
        found = session.sign_in_to(client, spec["redirect_uri"].replace("__HOST_NAME__", HOST_NAME))
        wanted = expected(group, opens_to)
        if client == "headscale" and wanted == OPEN:
            # A password alone adds no device to the VPN.
            wanted = SIGN_IN
        check(found == wanted, f"signing in to {client} from {group or 'no group'}: it {found}, expected: it {wanted}")
    for rule in access["rules"]:
        if rule["policy"] == "bypass":
            continue
        for host in sorted(rule["hosts"]):
            found = session.open_host(host, "/admin" if rule["paths"] else "/")
            opens_to = {"admin"} if host in ADMIN_HOSTS else {WITHOUT_VPN.get(host, "household")}
            wanted = OPEN if host in OPEN_TO_ANY_ACCOUNT else expected(group, opens_to)
            check(found == wanted, f"opening {host} from {group or 'no group'}: it {found}, expected: it {wanted}")
    for host, offered in WITHOUT_VPN.items():
        if group == offered:
            found = session.open_host(host, "/api", **APP_TOKEN)
            check(found == OPEN, f"{host}'s pages get through with its own token beside the session: it {found}")


def check_inside(visitor, access):
    """Someone signed out: let through from the addresses `lan` admits, to the
    hosts that open without the VPN alone, and sent to the portal from any other."""
    for rule in access["rules"]:
        for host in sorted(rule["hosts"] - {"auth"}):
            path = "/admin" if rule["paths"] else "/"
            for source in (*INSIDE, *OUTSIDE):
                found = visitor.open_host(host, path, source)
                wanted = OPEN if host in WITHOUT_VPN and source in INSIDE else SIGN_IN
                check(found == wanted, f"opening {host} from {source}, signed out: it {found}, expected: it {wanted}")
    for host in WITHOUT_VPN:
        found = visitor.open_host(host, "/api", INSIDE[0], **APP_TOKEN)
        check(found == OPEN, f"an app with {host}'s own token gets through from inside: it {found}")
        found = visitor.open_host(host, "/api", **APP_TOKEN)
        check(found != OPEN, f"and not from outside: it {found}")


def check_kobo(visitor):
    """A Kobo, which has no session: let through from outside to the paths of
    Kavita that carry a key, and to nothing else."""
    key, guid = "AbCd1234", "0f8fad5b-d9cb-469f-a165-70867728950e"
    for path in (f"/kobo/{key}/v1/initialization", f"/Kobo/{key}/v1/library/sync?Filter=ALL", f"/kobo/{guid}/v1/x"):
        for method in ("GET", "PUT", "POST", "DELETE"):
            found = visitor.open_host("kavita", path, **{"X-Forwarded-Method": method})
            check(found == OPEN, f"a Kobo's {method} of {path} reaches Kavita from outside: it {found}")
    others = ("/", "/kobo", "/kobo/", f"/kobo/{key}", "/kobo/short/v1/x", f"/kobo/{key}%2F../api", f"/x/kobo/{key}/",
              f"/api/opds/{key}", f"/api/reader/pdf?apiKey={key}", f"/api/book?next=/kobo/{key}/")  # fmt: skip
    for path in others:
        found = visitor.open_host("kavita", path)
        check(found == SIGN_IN, f"but not {path}: it {found}")
    found = visitor.open_host("audiobooks", f"/kobo/{key}/v1/initialization")
    check(found == SIGN_IN, f"nor the same path of another host: it {found}")


def quota_claims(session, client, access, pilib):
    """What <client> reads at a sign-in, asking as it does: Immich for the scopes
    of its configuration, then UserInfo; Nextcloud's user_oidc for those of its
    hook, and by name for the claims it wants in the ID token."""
    redirect_uri = access["clients"][client]["redirect_uri"].replace("__HOST_NAME__", HOST_NAME)
    client_secret = pilib.get_oidc_secret(client)
    if client == "immich":
        settings = (ROOT / "config/immich-server/oauth-config.yaml.template").read_text()
        scope = re.search(r"^  scope: '(.+)'$", settings, re.MULTILINE)[1]
        return session.claims_for(client, redirect_uri, client_secret, scope=scope)[1]
    scope = re.search(r'--scope="(.+)"', (ROOT / "scripts/nextcloud-oidc-bootstrap.sh").read_text())[1]
    wanted = json.dumps({"id_token": dict.fromkeys(("email", "name", "quota", "groups"))})
    return session.claims_for(client, redirect_uri, client_secret, scope=scope, claims=wanted)[0]


def check_quotas(session, group, access, pilib):
    """The space each service gives, in the unit it reads: a limit, but for the household."""
    limit = outsiders_gib()
    quotas = {"immich": ("immich_quota", limit, -1), "nextcloud": ("quota", f"{limit} GB", "none")}
    for client, (claim, outsiders, household) in quotas.items():
        if group == "household" or OFFERED.get(group) == client:
            found = quota_claims(session, client, access, pilib).get(claim)
            wanted = household if group == "household" else outsiders
            check(found == wanted, f"{client} reads a quota of {found!r} for {group}, expected: {wanted!r}")


@contextlib.contextmanager
def login_alerts(portal, credentials):
    """What authelia-ntfy-watch.sh publishes from <portal>'s log: a list of (title, message)."""
    published = []

    class Ntfy(JsonStub):
        def do_POST(self):
            published.append((self.headers["Title"], self.body()))
            self.answer(200, {})

    credentials.write_text("NTFY_AUTHELIA_PASSWORD=contract\n")
    settings = {"AUTHELIA_CONTAINER": portal, "NTFY_ENV_FILE": str(credentials), "NTFY_URL": serve(Ntfy)}
    # In a group of its own: `docker logs -f` would outlive the shell that runs it.
    watcher = subprocess.Popen(
        ["sh", str(ROOT / "scripts/authelia-ntfy-watch.sh")],
        env={**os.environ, **settings}, stderr=subprocess.DEVNULL, start_new_session=True,
    )  # fmt: skip
    try:
        yield published
    finally:
        os.killpg(watcher.pid, signal.SIGTERM)
        watcher.wait()


def check_alerts(portal, password, credentials, pilib):
    """One alert for each kind of line the script reads, as this image words it."""
    visitor = Visitor(container_address(portal))
    dead_grant = {
        "grant_type": "refresh_token",
        "refresh_token": "dead",
        "client_id": "nextcloud",
        "client_secret": pilib.get_oidc_secret("nextcloud"),
    }
    form = {"Content-Type": "application/x-www-form-urlencoded", "X-Forwarded-For": "203.0.113.3"}
    unknown = {"X-Forwarded-For": "203.0.113.1"}
    with login_alerts(portal, credentials) as published:
        # The script reads new lines only, and makes one alert of all these.
        if wait_until(lambda: visitor.sign_in("nobody", password, **unknown) and published, ALERT_S):
            # The template bans at the third failure.
            for _ in range(4):
                visitor.sign_in("household", "wrong", **{"X-Forwarded-For": "203.0.113.2"})
            visitor.ask("/api/oidc/token", urlencode(dead_grant), **form)
            wait_until(lambda: "OIDC" in published[-1][0], ALERT_S)

    sign_in, at = "Endpoint: /api/firstfactor", r"Time: \S+"
    wanted = {
        "unknown user login attempt": ["User: nobody", r"IP: 203\.0\.113\.1", sign_in, at],
        "failed login": ["User: household", r"IP: 203\.0\.113\.2", "Method: 1FA", sign_in, at],
        "user banned": ["User: household", r"IP: 203\.0\.113\.2", "Method: 1FA", sign_in, at, r"Banned until: \d.+"],
        # Without the sentence that opens every invalid_grant.
        "OIDC grant rejected": [
            r"IP: 203\.0\.113\.3", "Endpoint: /api/oidc/token", at, "Reason: (?!<unparsed>|The provided auth).+",
        ],
    }  # fmt: skip
    for event, lines in wanted.items():
        found = [message for title, message in published if title == f"Authelia: {event}"]
        complete = len(found) == 1 and re.fullmatch("\n".join(lines), found[0])
        check(complete, f"authelia-ntfy-watch.sh makes one alert of '{event}', with every field: {found}")


def load_bootstrap(project, network, lldap):
    """lldap-bootstrap.py, aimed at the contract's LLDAP by name and by address:
    looking for it by name would find the stack's on this host."""
    os.environ.update(PROJECT_DIR=str(project), ENV_FILE=str(project / ".env"), DOCKER_CURL_NETWORK=network)
    bootstrap = load_script("lldap-bootstrap.py")
    pilib = sys.modules["pilib"]
    pilib._dns_addresses["lldap"] = container_address(lldap)
    bootstrap.wait_for_health = lambda _name: True
    return bootstrap, pilib


def members(bootstrap, pilib):
    groups = pilib.lldap_graphql(pilib.lldap_sign_in(), bootstrap.READ_GROUPS)["groups"]
    return {group["displayName"]: sorted(user["id"] for user in group["users"]) for group in groups}


def check_groups(bootstrap, pilib):
    """The hook, twice: the groups and their first member, then nothing more.
    Whether every group is there to put an account in."""
    status, messages = exit_and_stderr(bootstrap.main)
    check(status == 0, f"lldap-bootstrap.py creates the groups: {messages}")
    first = members(bootstrap, pilib)
    seen = {name: users for name, users in first.items() if not name.startswith("lldap_")}
    wanted = {name: ["admin"] if name in ("admin", "household") else [] for name in GROUPS}
    check(seen == wanted, f"every group the template names is there, LLDAP's admin in two of them: {seen}")
    exit_and_stderr(bootstrap.main)
    check(members(bootstrap, pilib) == first, "and a second start changes nothing")
    return seen == wanted


def main():
    services = rendered_compose("all")["services"]
    lldap, authelia = services["lldap"], services["authelia"]
    authelia["image"] = os.environ.get("AUTHELIA_CONTRACT_IMAGE") or authelia["image"]
    for service in (lldap, authelia):
        ensure_image(service["image"])
    print(f"authelia-contract: {authelia['image']}, {lldap['image'].partition('@')[0]}")

    network = f"authelia-contract-{secrets.token_hex(4)}"
    directory, portal = f"{network}-lldap", f"{network}-authelia"
    password = secrets.token_urlsafe(16)
    access = authelia_access(ROOT)
    try:
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp)
            write_project(project)
            settings = {"HOST_NAME": HOST_NAME, "PASSWORD": password}
            hook = run_sh(project, str(ROOT / "scripts/authelia-pre-start.sh"), **settings)
            check(hook.returncode == 0, f"authelia-pre-start.sh renders the configuration\n{hook.stderr}")
            config = project / "data/authelia-config"
            rendered = config / "configuration.yml"
            rendered.write_text(without_databases(rendered.read_text()))

            docker("network", "create", "--internal", network)
            start(
                lldap, directory, network, "--network-alias", "lldap", "--tmpfs", "/data",
                "--env", f"LLDAP_LDAP_USER_PASS={password}", "--env", f"LLDAP_JWT_SECRET={secrets.token_hex(16)}",
            )  # fmt: skip
            start(authelia, portal, network)
            docker("cp", f"{config}/.", f"{portal}:/config/")
            docker("start", directory)
            if not wait_healthy(lldap, directory):
                return
            docker("start", portal)

            bootstrap, pilib = load_bootstrap(project, network, directory)
            if not check_groups(bootstrap, pilib):
                return
            accounts = {group: group or "stranger" for group in (*GROUPS, None)}
            # `admin` is the name of LLDAP's own account, in both groups.
            accounts["admin"] = "manager"
            for group, name in accounts.items():
                create_lldap_account(pilib, directory, name, password, *filter(None, [group]))

            if not wait_healthy(authelia, portal):
                return
            for group, name in accounts.items():
                session = Session(container_address(portal), name, password)
                check_access(session, group, access)
                check_quotas(session, group, access, pilib)
            check_inside(Visitor(container_address(portal)), access)
            check_kobo(Visitor(container_address(portal)))
            # Last: it gets an account banned.
            check_alerts(portal, password, project / "ntfy.env", pilib)
    finally:
        docker("rm", "--force", "--volumes", directory, portal, check=False)
        docker("network", "rm", network, check=False)


if __name__ == "__main__":
    main()
    finish()
