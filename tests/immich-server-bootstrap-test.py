#!/usr/bin/env python3
"""Who scripts/immich-server-bootstrap.py mints an Immich key for: one person
left without a key fails the hook, and does not keep the next from theirs; the
dashboards get a new key only once Immich refuses theirs."""

import hashlib
import subprocess
import sys
import tempfile
from pathlib import Path

from testlib import check, exit_and_stderr, finish, load_script

bootstrap = load_script("immich-server-bootstrap.py")
immich_server_lib = sys.modules[bootstrap.mint_key.__module__]
pilib = bootstrap.pilib


def person(agent):
    return {"agent": agent, "email": f"{agent}@example.com"}


class FakeImmich:
    """Its api_key table, as {secret's hash: email}, and the status it answers
    to the key of each account: 0 for no answer, 401 to a key it does not have."""

    def __init__(self, answers, admin=""):
        self.answers, self.admin, self.keys = answers, admin, {}

    def postgres_sql(self, _database, sql, **values):
        key_id = ""
        if sql == bootstrap.FIRST_ADMIN_SQL:
            key_id = self.admin
        elif "DELETE" in sql:
            del self.keys[values["key_id"]]
        elif values["email"] in self.answers:
            key_id = values["key_hash"]
            self.keys[key_id] = values["email"]
        return subprocess.CompletedProcess([], 0, key_id, "")

    def request(self, _method, _url, headers, _body=None):
        secret = headers[0].removeprefix("x-api-key: ")
        return self.answers.get(self.keys.get(hashlib.sha256(secret.encode()).hexdigest()), 401), ""


def dashboards(stored, answer=200, admin="admin@example.com"):
    """One run with `stored` in the widget's file and an Immich answering
    `answer` to its administrator's keys. Returns the hook's exit status, what
    the file holds after it, and Immich's keys."""
    immich = FakeImmich({admin: answer}, admin)
    if stored == "working":
        immich.keys[hashlib.sha256(stored.encode()).hexdigest()] = admin
    pilib.postgres_sql = immich.postgres_sql
    bootstrap.docker_curl_status = immich_server_lib.docker_curl_status = immich.request
    file = pilib.widget_secret_file("immich_api_key")
    file.write_text(stored, encoding="utf-8")
    inode = file.stat().st_ino
    status, _ = exit_and_stderr(bootstrap.main)
    check(file.stat().st_ino == inode, "the key is written in place, for Grafana's bind mount")
    return status, file.read_text(encoding="utf-8"), immich.keys


def check_dashboards():
    bootstrap.service_enabled = lambda _service: False
    for stored in ("", "refused"):
        status, key, keys = dashboards(stored)
        check(
            status == 0 and list(keys) == [hashlib.sha256(key.encode()).hexdigest()],
            f"a key {stored or 'missing'} is replaced, with the assistant off: {status} {keys}",
        )
    check(dashboards("working")[:2] == (0, "working"), "a key that works is kept")
    check(dashboards("working", answer=0)[:2] == (1, "working"), "without an answer the key is left alone")
    check(dashboards("", admin="") == (0, "", {}), "no key before Immich has an administrator")
    check(dashboards("", answer=403) == (1, "", {}), "a refused new key is dropped, and fails the hook")


def main():
    alice, refused, silent, newcomer = map(person, ("alice", "bob", "carol", "dave"))
    # Its directory does not exist, so the key cannot be written.
    unwritable = person("missing/erin")
    immich = FakeImmich({alice["email"]: 200, refused["email"]: 401, silent["email"]: 0, unwritable["email"]: 200})
    # Whatever is not stubbed must not reach a stack running on this host.
    pilib.docker = None
    pilib.container_is_running = pilib.wait_for_health = lambda _name: True
    pilib.postgres_sql = immich.postgres_sql
    bootstrap.hand_to_gateway = lambda *_args: True
    bootstrap.docker_curl_status = immich_server_lib.docker_curl_status = immich.request
    bootstrap.service_enabled = lambda _service: True
    with tempfile.TemporaryDirectory() as work:
        pilib.PROJECT_DIR = Path(work) / "project"
        widget_keys = pilib.PROJECT_DIR / "config" / "homepage" / "secrets"
        widget_keys.mkdir(parents=True)
        (widget_keys / "immich_api_key").touch()
        key_dir = Path(work) / "keys"
        key_dir.mkdir()
        bootstrap.assistant_secret_dir = lambda _plugin: key_dir

        bootstrap.assistant_people = lambda: [refused, silent, newcomer, unwritable, alice]
        status, messages = exit_and_stderr(bootstrap.main)
        check(
            status == 1 and "Immich key for bob, carol, missing/erin\n" in messages,
            f"whoever has an account and gets no key fails the hook, which names them: {status} {messages}",
        )
        check(
            [file.name for file in key_dir.iterdir()] == ["alice"] and list(immich.keys.values()) == [alice["email"]],
            f"the next person still gets theirs, and the unused keys are dropped: {immich.keys.values()}",
        )

        bootstrap.assistant_people = lambda: [alice]
        status, messages = exit_and_stderr(bootstrap.main)
        check(
            (status, messages, len(immich.keys)) == (0, "", 1),
            f"nothing is left to do once everyone has theirs: {status} {messages}",
        )
        check_dashboards()
    finish()


if __name__ == "__main__":
    main()
