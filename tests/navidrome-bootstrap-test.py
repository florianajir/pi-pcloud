#!/usr/bin/env python3
"""When scripts/navidrome-bootstrap.py installs, configures and leaves alone the
plugin that signs people in: a stand-in answers for Navidrome's command line,
its restart and the release it is downloaded from."""

import hashlib
import io
import json
import urllib.error
from pathlib import Path
from subprocess import CompletedProcess

from testlib import check, exit_and_stderr, finish, load_script

bootstrap = load_script("navidrome-bootstrap.py")
bootstrap.wait_for_health = lambda _container: True
bootstrap.wait_until = lambda _what, ready, _retries, _interval: ready()
bootstrap.pilib.get_env_value = {"HOST_NAME": "pi.test", "ADMIN_USER": "op", "PASSWORD": "pw"}.get

PACKAGE = b"the pinned release"
bootstrap.PLUGIN_SHA256 = hashlib.sha256(PACKAGE).hexdigest()


class Navidrome:
    """The plugin files and the settings in its database, and what the hook did
    to them. What its command line changes is served after a restart."""

    def __init__(self, loads=True):
        self.loads = loads
        self.file, self.row, self.served = None, None, None
        self.calls, self.argv = [], []

    def docker(self, *args, input=None, **_options):
        self.argv.extend(args)
        if args[0] == "cp":
            self.calls.append("cp")
            self.file = Path(args[1]).read_bytes()
        elif args[0] == "restart":
            self.calls.append("restart")
            self.served = self.row if self.loads else None
        else:
            _, command, *options = args[args.index("plugin") :]
            if command != "list":
                self.calls.append(command)
            return CompletedProcess(args, 0, getattr(self, f"plugin_{command}")(options, input) or "", "")
        return CompletedProcess(args, 0, "", "")

    def plugin_list(self, _options, _input):
        return json.dumps([self.row] if self.row else None)

    def plugin_rescan(self, _options, _input):
        """A changed file keeps its settings, and is turned off."""
        found = {"id": "oidc-login", "sha256": hashlib.sha256(self.file).hexdigest(), "enabled": False}
        self.row = (self.row or {}) | found

    def plugin_edit(self, options, config):
        flags = {"--all-users": "allUsers", "--link-by-username": "linkByUsername", "--create-users": "createUsers"}
        self.row |= {field: True for flag, field in flags.items() if flag in options} | {"config": config}

    def plugin_enable(self, _options, _input):
        self.row["enabled"] = True

    def page(self, _url):
        return "oidc-login" if self.served and self.served["enabled"] else "no button"


def run(navidrome, client_secret="s1", package=PACKAGE, admin_signs_in="200"):
    def download(_url, timeout):
        if package is None:
            raise urllib.error.URLError("no route")
        return io.BytesIO(package)

    navidrome.calls, navidrome.argv = [], []
    bootstrap.pilib.docker = navidrome.docker
    bootstrap.docker_curl = navidrome.page
    bootstrap.post_status = lambda path, _credentials: "403" if path == "/auth/createAdmin" else admin_signs_in
    bootstrap.pilib.get_oidc_secret = lambda _client: client_secret
    bootstrap.urllib.request.urlopen = download
    return exit_and_stderr(bootstrap.main)


INSTALL = ["cp", "rescan", "edit", "enable", "restart"]
CONFIGURE = ["edit", "enable", "restart"]

music = Navidrome()
status, messages = run(music)
check((status, music.calls) == (0, INSTALL), f"a fresh Navidrome gets the plugin, then its settings: {music.calls}")
[provider] = json.loads(music.row["config"])["idps"]
check(provider["issuer"] == "https://auth.pi.test", f"which name this stack's Authelia: {provider['issuer']}")
check("s1" not in " ".join(music.argv) + messages, "and the client secret is on no command line and in no message")

status, messages = run(music)
check((status, music.calls) == (0, []), f"a second start changes nothing and does not restart it: {music.calls}")

run(music, client_secret="s2")
check(music.calls == CONFIGURE, f"a rotated client secret is handed over, without a download: {music.calls}")

music.row["enabled"] = False
run(music, client_secret="s2")
check(music.calls == CONFIGURE, f"a plugin turned off is turned on again: {music.calls}")

music.served = None
run(music, client_secret="s2")
check(music.calls == CONFIGURE, f"a start cut short before the restart is finished by the next one: {music.calls}")

music.row["sha256"] = "an older release"
run(music, client_secret="s2")
check(music.calls == INSTALL, f"and one of another release is replaced: {music.calls}")

for what, package in (("is not the pinned one", b"tampered"), ("cannot be downloaded", None)):
    music = Navidrome()
    status, messages = run(music, package=package)
    check((status, music.calls) == (1, []), f"a file that {what} is not installed, and the hook fails: {messages}")

music = Navidrome()
status, messages = run(music, admin_signs_in="401")
seen = (status, music.calls)
check(seen == (1, INSTALL), f"an admin with another password fails the hook, after the rest: {messages}")

music = Navidrome(loads=False)
status, messages = run(music)
check(status == 1 and "did not load" in messages, f"a plugin Navidrome cannot load fails the hook: {messages}")

finish()
