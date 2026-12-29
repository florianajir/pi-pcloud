#!/usr/bin/env python3
"""What the hub shows, to whom, and what it never serves.

Its page is a template of the pinned Caddy, filled in from the headers Traefik
hands over and from the internet's side of the VPN: a bump that changes a
template function, the escaping or what the file server hides would leave a
page that still answers 200. Starts it with the settings compose.yaml gives it,
on a network with no way out. Touches nothing of the running stack.
Run with `make hub-check`.
"""

import functools
import http.client
import json
import os
import secrets
import sys
import tempfile
from collections import Counter
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlsplit

from testlib import (
    ROOT,
    SUITE,
    check,
    container_address,
    container_options,
    docker,
    ensure_image,
    finish,
    healthy,
    print_logs,
    rendered_compose,
    wait_until,
)

HOST_NAME = "contract.test"
READY_S = 30
SERVICES = json.loads((ROOT / "config/hub/services.json").read_text(encoding="utf-8"))
HOSTS = [entry["host"] for entry in SERVICES]
TOPICS = json.loads((ROOT / "config/hub/topics.json").read_text(encoding="utf-8"))

IPHONE = "Mozilla/5.0 (iPhone; CPU iPhone OS 26_0 like Mac OS X) AppleWebKit/605.1.15 Mobile/15E148"
ANDROID = "Mozilla/5.0 (Linux; Android 16; Pixel 9) AppleWebKit/537.36 Chrome/142.0.0.0 Mobile"
COMPUTER = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/142.0.0.0"
APP_STORE, GOOGLE_PLAY, ELEMENT = "apps.apple.com", "play.google.com", "mobile.element.io"
F_DROID = "f-droid.org"

ABOUT = "/about.html"
NO_SERVICE = {"en": "Your account has no service yet", "fr": "Votre compte n'a encore aucun service"}


address = functools.cache(container_address)


class Page(HTMLParser):
    """What the checks read of it."""

    def __init__(self, text):
        super().__init__()
        self.lang, self.title, self.text = "", "", ""
        self.services, self.links, self.loaded, self.inline = [], [], [], []
        self.open_tags, self.tags = [], Counter()
        self.feed(text)

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        if tag == "html":
            self.lang = attributes["lang"]
        elif tag == "a":
            self.links.append(attributes["href"])
            if "h3" in self.open_tags:
                self.services.append(attributes["href"])
        elif tag in ("img", "link", "script"):
            self.loaded.append(attributes.get("src") or attributes.get("href") or "")
        self.inline += [name for name in attributes if name == "style" or name.startswith("on")]
        self.open_tags.append(tag)
        self.tags[tag] += 1

    def handle_endtag(self, tag):
        while self.open_tags.pop() != tag:
            pass

    def handle_data(self, data):
        self.text += data
        if "h1" in self.open_tags:
            self.title += data


def start(service, name, network, profiles, *options):
    """The hub as compose starts it, plus <options>."""
    options = [*options, *container_options(service, HOST_NAME=HOST_NAME, COMPOSE_PROFILES=profiles)]
    options += [f"--user={service['user']}", f"--memory={service['mem_limit']}"]
    options += ["--read-only"] if service["read_only"] else []
    options += [f"--cap-drop={capability}" for capability in service["cap_drop"]]
    options += [f"--tmpfs={mount}" for mount in service["tmpfs"]]
    options += [f"--volume={volume['source']}:{volume['target']}:ro" for volume in service["volumes"]]
    docker("run", "-d", "--name", name, "--network", network, *options, service["image"])
    if not wait_until(lambda: answers(name), READY_S):
        print_logs(name)
        sys.exit(f"{SUITE}: {name} did not answer within {READY_S} s")


def get(name, path="/", groups="household", **headers):
    """(status, headers, body) of one request, the path sent as it is."""
    sent = {"Remote-Groups": groups, "Remote-Name": "Camille", "User-Agent": COMPUTER}
    sent.update({key.replace("_", "-"): value for key, value in headers.items()})
    connection = http.client.HTTPConnection(address(name), 8080, timeout=10)
    try:
        connection.request("GET", path, headers={key: value for key, value in sent.items() if value is not None})
        response = connection.getresponse()
        return response.status, response.headers, response.read().decode(errors="replace")
    finally:
        connection.close()


def answers(name):
    try:
        return get(name, "/inside")[0] == 204
    except OSError:
        return False


def page(name, **asked):
    return Page(get(name, **asked)[2])


def shown(name, **asked):
    return [urlsplit(link).netloc.removesuffix(f".{HOST_NAME}") for link in page(name, **asked).services]


def check_accounts(name):
    accounts = {
        "household": HOSTS,
        "admin,household": HOSTS,
        "app-immich": ["immich"],
        "admin,app-immich": ["immich"],
        "app-chat,app-nextcloud": ["nextcloud", "chat"],
        "app-audiobooks,app-kavita": ["kavita", "audiobooks"],
        "": [],
        "admin": [],
        "households": [],
        "app-immichx": [],
        "app-immic": [],
        "my-app-immich": [],
        "app-.*": [],
    }
    for groups, hosts in accounts.items():
        seen = shown(name, groups=groups)
        check(seen == hosts, f"an account in '{groups}' is shown {hosts}: {seen}")
    # As a client nobody signed in: Traefik never lets one through.
    check(shown(name, groups=None) == [], "and no service without the header")

    for language, message in NO_SERVICE.items():
        alone = page(name, groups="", Accept_Language=language)
        check(message in alone.text, f"an account with no service is told so in '{language}'")
        check(alone.links == [ABOUT] and "headscale" not in alone.text, "and is not sent to install the VPN")


def check_without_vpn(name):
    """What the page says of the VPN, to who can do without it and to who cannot."""
    told = {"en": "it also opens without the VPN", "fr": "il s'ouvre aussi sans le VPN"}
    accounts = {
        # (the steps to join, the services said to open without it, the app to install)
        "app-audiobooks,app-kavita": (False, 0, False),
        "app-audiobooks,app-immich": (True, 1, True),
        "household": (True, 0, True),
    }
    for groups, wanted in accounts.items():
        for language, words in told.items():
            text = page(name, groups=groups, Accept_Language=language).text
            seen = ("headscale" in text, text.count(words), "Audiobookshelf" in text)
            check(seen == wanted, f"'{groups}' reads of the VPN what concerns them, in '{language}': {seen}")


def check_names(name):
    for given in ("Zoé", "<script>alert(1)</script>", "\"><img src=x onerror=alert(1)> & '", '{{env "HOST_NAME"}}'):
        seen = page(name, Remote_Name=given.encode())
        check(seen.title == f"Hello {given}", f"the name is shown as it is: {given!r}, not {seen.title!r}")
    check(page(name, Remote_Name=None).title == "Hello", "without a name, the page greets nobody")


def check_languages(name):
    asked = {
        "fr-FR,fr;q=0.9,en;q=0.8": "fr",
        "en-GB,en;q=0.9,fr;q=0.8": "en",
        "de-DE,de;q=0.9,fr;q=0.8,en;q=0.7": "fr",
        "FR": "fr",
        "es,frr": "en",
        None: "en",
    }
    for header, language in asked.items():
        seen = page(name, Accept_Language=header).lang
        check(seen == language, f"'{header}' reads the page in '{language}': '{seen}'")
    for entry in SERVICES:
        apps, device = entry.get("apps", []), entry.get("device")
        texts = [entry["name"], entry["about"]]
        for app in apps:
            steps = [app, app["prepare"]] if "prepare" in app else [app]
            texts += [text for step in steps for text in step.values() if isinstance(text, dict) and "url" not in text]
        texts += [device["name"], device["steps"]] if device else []
        told = all(text.keys() == {"en", "fr"} and all(text.values()) for text in texts)
        check(told, f"{entry['host']} is described in both languages")


def check_phones(name):
    listed = [app for entry in SERVICES for app in entry.get("apps", [])]
    android = {GOOGLE_PLAY, F_DROID}
    for agent, stores in ((IPHONE, {APP_STORE}), (ANDROID, android), (COMPUTER, {APP_STORE, *android})):
        french, english = (page(name, User_Agent=agent, Accept_Language=language) for language in ("fr", "en"))
        check(french.links == english.links, f"both languages lead to the same places: {agent}")
        check(ABOUT in french.links, "and to what people should know")
        outside = {urlsplit(link).netloc for link in french.links} - {"", *(f"{host}.{HOST_NAME}" for host in HOSTS)}
        # Element's link opens the app: on a computer, a page that says to install it.
        wanted = stores if agent == COMPUTER else {*stores, ELEMENT}
        check(outside == wanted, f"and out of the stack, to {wanted} alone: {outside}")
        pasted = (f"https://headscale.{HOST_NAME}", f"https://immich.{HOST_NAME}", f"chat.{HOST_NAME}")
        check(all(server in french.text for server in pasted), "with the addresses to paste")
        check("<HOST_NAME>" not in french.text + "".join(french.links), "and no placeholder left")
        systems = {IPHONE: ("ios",), ANDROID: ("android",), COMPUTER: ("ios", "android")}[agent]
        for app in listed:
            offered = any(system in app for system in systems)
            seen = f"L'application {app['name']}\n" in french.text
            check(seen == offered, f"and the steps of {app['name']} if this phone has it: {seen}")
            if offered and "then" in app:
                check(app["then"]["fr"] in french.text, f"and its last one, for {app['name']}")
            if offered and app.get("server"):
                server = app["server"].replace("<HOST_NAME>", HOST_NAME)
                check(server in french.text, f"and the address {app['name']} asks for")
            if offered and "prepare" in app:
                url = app["prepare"]["url"].replace("<HOST_NAME>", HOST_NAME)
                check(url in french.links, f"and the page {app['name']} needs first")
        browsers = [browser for browser in ("Safari", "Chrome") if browser in french.text]
        wanted = {IPHONE: ["Safari"], ANDROID: ["Chrome"], COMPUTER: ["Safari", "Chrome"]}[agent]
        check(browsers == wanted, f"and the steps of its own home screen: {browsers}")


def check_devices(name):
    """The steps for a device, to whoever is shown its service: it needs no VPN."""
    listed = [entry for entry in SERVICES if "device" in entry]
    check(listed, "a service has steps for a device")
    for entry in listed:
        steps = entry["device"]["steps"]
        check(len(steps["en"]) == len(steps["fr"]), f"{entry['host']} has as many steps in both languages")
        for language in ("en", "fr"):
            texts = [entry["device"]["name"][language], *steps[language]]
            told = {f"app-{entry['host']}": len(texts), "household": len(texts), "app-immich": 0}
            for groups, wanted in told.items():
                seen = page(name, groups=groups, Accept_Language=language).text
                found = sum(text in seen for text in texts)
                check(found == wanted, f"'{groups}' reads {wanted} lines on it, in '{language}': {found}")


def check_alerts(name):
    ntfy = f"ntfy.{HOST_NAME}"
    for groups in ("household", "", "administrators", "app-admin", "admins,household"):
        check(ntfy not in page(name, groups=groups).text, f"an account in '{groups}' is shown no server alert")
    for groups in ("admin", "admin,household"):
        for agent, stores in ((IPHONE, {APP_STORE}), (ANDROID, {GOOGLE_PLAY}), (COMPUTER, {APP_STORE, GOOGLE_PLAY})):
            for language in ("en", "fr"):
                seen = page(name, groups=groups, User_Agent=agent, Accept_Language=language)
                told = [text for topic in TOPICS for text in (topic["name"], topic["about"][language])]
                check(all(text in seen.text for text in (f"https://{ntfy}", *told)),
                      f"'{groups}' reads every topic in '{language}'")  # fmt: skip
                links = [link for link in seen.links if link.startswith("ntfy:")]
                wanted = [f"ntfy://{ntfy}/{topic['name']}" for topic in TOPICS] if agent == ANDROID else []
                check(links == wanted, f"with the links the app opens, on Android alone: {links}")
                found = {urlsplit(link).netloc for link in seen.links} & {APP_STORE, GOOGLE_PLAY}
                check(found == stores, f"and the store of the phone: {found}")


def check_about(name):
    french, english = (page(name, path=ABOUT, Accept_Language=language) for language in ("fr", "en"))
    check(french.tags == english.tags, f"both languages say as much: {french.tags} {english.tags}")
    check((french.title, english.title) == ("Bon à savoir", "Good to know"), "each in its own words")
    check(english.links == ["/"], f"and the page leads back to the hub alone: {english.links}")


def check_served(name):
    loaded = [icon["src"] for icon in json.loads(get(name, "/manifest.webmanifest")[2])["icons"]]
    for path in ("/", ABOUT):
        status, _, body = get(name, path)
        check(status == 200 and "{{" not in body, f"{path} is filled in: {status}")
        # Cut from the template itself, a range would end in the middle of its source.
        partial = get(name, path, Range="bytes=0-200")
        check((partial[0], partial[2]) == (200, body), f"and served whole to who asks for a part: {partial[0]}")
        found = Page(body)
        check(not found.inline, f"nothing the policy refuses is written inline: {found.inline}")
        loaded += found.loaded
    for path in dict.fromkeys(loaded):
        ours = path.startswith("/") and not path.startswith("//")
        check(ours and get(name, path)[0] == 200, f"what the pages load is served here: {path}")

    status, _, body = get(name, "/inside")
    check((status, body) == (204, ""), f"/inside answers nothing but its status: {status}")
    status, _, body = get(name, "/index.html")
    check(status == 200 and "{{" not in body, f"and filled in under its own name too: {status}")
    hidden = ("services.json", "topics.json", "Caddyfile", "site/", "site/index.html", "../services.json",
              "%2e%2e/services.json", "icons/", "icons/../../etc/caddy/services.json",
              "icons/%2e%2e/%2e%2e/etc/caddy/Caddyfile")  # fmt: skip
    for path in hidden:
        status, _, body = get(name, f"/{path}")
        check(status in (400, 404) and not body, f"/{path} is not served: {status}")

    for path in ("/", "/hub.js", "/inside", "/services.json"):
        headers = get(name, path)[1]
        policy = headers["Content-Security-Policy"] or ""
        strict = policy.startswith("default-src 'none';") and "unsafe" not in policy and "http" not in policy
        check(strict, f"{path} carries the strict policy: {policy}")
        check(headers["Cache-Control"] == "no-store", f"{path} is kept by no cache: {headers['Cache-Control']}")


def main():
    service = rendered_compose("all")["services"]["hub"]
    service["image"] = os.environ.get("HUB_CONTRACT_IMAGE") or service["image"]
    ensure_image(service["image"])
    print(f"hub-contract: {service['image']}")

    network = f"hub-contract-{secrets.token_hex(4)}"
    everything, some, *broken = (f"{network}-{part}" for part in ("all", "some", "broken-0", "broken-1"))
    try:
        docker("network", "create", "--internal", network)
        start(service, everything, network, "all")
        check(healthy(service, everything), "its health check passes")
        check_accounts(everything)
        check_without_vpn(everything)
        check_names(everything)
        check_languages(everything)
        check_phones(everything)
        check_devices(everything)
        check_alerts(everything)
        check_about(everything)
        check_served(everything)

        # openclaw starts the chat and the search engine too.
        start(service, some, network, "kavita, openclaw,forgejo")
        seen = shown(some)
        check(seen == ["chat", "kavita", "search"], f"only the services that run are shown: {seen}")

        with tempfile.TemporaryDirectory() as tmp:
            unreadable = Path(tmp, "list.json")
            unreadable.write_text("[{")
            for number, given in enumerate(("services.json", "topics.json")):
                start(service, broken[number], network, "all", f"--volume={unreadable}:/etc/caddy/{given}:ro")
                check(not healthy(service, broken[number]), f"a {given} it cannot read fails its health check")
    finally:
        docker("rm", "--force", "--volumes", everything, some, *broken, check=False)
        docker("network", "rm", network, check=False)


if __name__ == "__main__":
    main()
    finish()
