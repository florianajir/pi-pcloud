#!/usr/bin/env python3
"""Who scripts/immich-server-bootstrap.py mints an Immich key for: one person
left without a key fails the hook, and does not keep the next from theirs."""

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
    to the key of each account: 0 for no answer."""

    def __init__(self, answers):
        self.answers, self.keys = answers, {}

    def postgres_sql(self, _database, sql, **values):
        key_id = ""
        if "DELETE" in sql:
            del self.keys[values["key_id"]]
        elif values["email"] in self.answers:
            key_id = values["key_hash"]
            self.keys[key_id] = values["email"]
        return subprocess.CompletedProcess([], 0, key_id, "")

    def request(self, _method, _url, headers, _body):
        secret = headers[0].removeprefix("x-api-key: ")
        return self.answers[self.keys[hashlib.sha256(secret.encode()).hexdigest()]], ""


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
    immich_server_lib.docker_curl_status = immich.request
    bootstrap.service_enabled = lambda _service: True
    with tempfile.TemporaryDirectory() as work:
        key_dir = Path(work)
        bootstrap.assistant_secret_dir = lambda _plugin: key_dir

        bootstrap.assistant_people = lambda: [refused, silent, newcomer, unwritable, alice]
        status, messages = exit_and_stderr(bootstrap.main)
        check(
            status == 1 and "an Immich key for bob, carol, missing/erin\n" in messages,
            f"whoever has an account and gets no key fails the hook, which names them: {status} {messages}",
        )
        check(
            [file.name for file in key_dir.iterdir()] == ["alice"] and list(immich.keys.values()) == [alice["email"]],
            f"the next person still gets theirs, and the unused keys are dropped: {immich.keys.values()}",
        )

        bootstrap.assistant_people = lambda: [alice]
        pilib.wait_for_health = lambda _name: False
        status, messages = exit_and_stderr(bootstrap.main)
        check((status, messages) == (0, ""), f"nothing is left to do once everyone has theirs: {status} {messages}")
    finish()


if __name__ == "__main__":
    main()
