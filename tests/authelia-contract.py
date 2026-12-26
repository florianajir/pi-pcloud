#!/usr/bin/env python3
"""Who opens what: one account per LLDAP group, against every OIDC client and
every gated host of Authelia's template, and the quota Immich and Nextcloud read.

Boots the pinned LLDAP and Authelia on a network with no way out, with the
configuration authelia-pre-start.sh renders and the groups lldap-bootstrap.py
creates. The services need not run: Authelia answers a sign-in with a code or a
refusal, and Traefik's question with a status. Only the sessions and the storage
differ from the stack's, in memory and in SQLite, which the CI boot covers.
Touches nothing of the running stack. Run with `make authelia-check`.
"""

import base64
import hashlib
import http.client
import json
import os
import re
import secrets
import shutil
import sys
import tempfile
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

from testlib import (
    AUTHELIA_TEMPLATE,
    OPEN_TO_ANY_ACCOUNT,
    ROOT,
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
    wait_until,
)

HOST_NAME = "contract.test"
PORTAL = f"https://auth.{HOST_NAME}"
READY_S = 60

OPEN, REFUSED, SECOND_FACTOR = "opens", "is refused", "asks for a second factor"

# Everything not named here belongs to the household.
ADMIN_CLIENTS = {"agentgateway", "beszel", "dockhand", "grafana", "headplane"}
ADMIN_HOSTS = {"backrest", "grafana", "headscale", "lldap", "maigret", "openclaw", "pihole", "traefik", "vault"}
# What someone outside the household can be given, as OIDC clients.
OFFERED = {"app-chat": "tuwunel", "app-immich": "immich", "app-nextcloud": "nextcloud"}
GROUPS = ("admin", "household", *OFFERED)


def write_project(project):
    template = project / AUTHELIA_TEMPLATE
    template.parent.mkdir(parents=True)
    shutil.copy(ROOT / AUTHELIA_TEMPLATE, template)
    (project / ".env").write_text(f"DATA_LOCATION={project}/data\n")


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


class Session:
    """Someone signed in to the portal with their password."""

    def __init__(self, address, username, password):
        self.address, self.cookie = address, ""
        body = {"username": username, "password": password, "keepMeLoggedIn": False}
        status, headers, _ = self.ask("/api/firstfactor", json.dumps(body))
        if status != 200:
            sys.exit(f"authelia-contract: {username} could not sign in to the portal: {status}")
        self.cookie = headers["Set-Cookie"].partition(";")[0]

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
            return SECOND_FACTOR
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

    def open_host(self, host, path):
        asked = {"X-Forwarded-Method": "GET", "X-Forwarded-Host": f"{host}.{HOST_NAME}", "X-Forwarded-URI": path}
        status, headers, _ = self.ask("/api/authz/forward-auth", **asked)
        if (headers["Location"] or "").startswith(f"{PORTAL}/"):
            return SECOND_FACTOR
        return {200: OPEN, 403: REFUSED}.get(status, f"answers {status}")


def expected(group, opens_to):
    if group not in opens_to:
        return REFUSED
    return SECOND_FACTOR if group == "admin" else OPEN


def check_access(session, group, access):
    """What one account gets everywhere, reported by service."""
    for client, spec in access["clients"].items():
        opens_to = {"admin"} if client in ADMIN_CLIENTS else {"household"}
        # The VPN is how they reach what they are offered.
        opens_to |= {offered for offered, service in OFFERED.items() if client in (service, "headscale")}
        found = session.sign_in_to(client, spec["redirect_uri"].replace("__HOST_NAME__", HOST_NAME))
        wanted = expected(group, opens_to)
        check(found == wanted, f"signing in to {client} from {group or 'no group'}: it {found}, expected: it {wanted}")
    for rule in access["rules"]:
        if rule["policy"] == "bypass":
            continue
        for host in sorted(rule["hosts"]):
            found = session.open_host(host, "/admin" if rule["paths"] else "/")
            opens_to = {"admin"} if host in ADMIN_HOSTS else {"household"}
            wanted = OPEN if host in OPEN_TO_ANY_ACCOUNT else expected(group, opens_to)
            check(found == wanted, f"opening {host} from {group or 'no group'}: it {found}, expected: it {wanted}")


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
    finally:
        docker("rm", "--force", "--volumes", directory, portal, check=False)
        docker("network", "rm", network, check=False)


if __name__ == "__main__":
    main()
    finish()
