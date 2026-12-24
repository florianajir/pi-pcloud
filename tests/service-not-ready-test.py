#!/usr/bin/env python3
"""The post-start hooks that hand over a key, a token or a credential: they fail
when their service runs without getting healthy, and leave a stopped one alone.
And Immich's, when a key can be given to one person and not to the next."""

import hashlib
import subprocess
import sys
import tempfile
from pathlib import Path

from testlib import check, exit_and_stderr, finish, load_script

HOOKS = ("immich-server-bootstrap.py", "paperless-bootstrap.py", "n8n-bootstrap.py")
ALICE = {"id": "alice", "agent": "alice", "email": "alice@example.com"}


def load(name, key_dir, people=(ALICE,)):
    """The hook, with an assistant that serves <people> and reads <key_dir>."""
    hook = load_script(name)
    hook.service_enabled = lambda _service: True
    hook.assistant_people = lambda: list(people)
    hook.assistant_secret_dir = lambda _plugin: key_dir
    return hook


def check_not_ready(key_dir):
    for name in HOOKS:
        hook = load(name, key_dir)
        pilib.container_is_running = lambda _name: True
        status, messages = exit_and_stderr(hook.main)
        check(
            status == 1 and f"ERROR: {hook.CONTAINER} is not healthy" in messages,
            f"{name} fails, naming the container that is not healthy: {status} {messages}",
        )
        pilib.container_is_running = lambda _name: False
        status, messages = exit_and_stderr(hook.main)
        check((status, messages) == (0, ""), f"{name} leaves a stopped container alone: {status} {messages}")


class FakeImmich:
    """Its api_key table, as {email: secret's hash}, and what it answers to the
    key of each person: 200, 401, or 0 for no answer."""

    def __init__(self, answers):
        self.answers, self.keys = answers, {}

    def postgres_sql(self, _database, sql, **values):
        output = ""
        if "DELETE" in sql:
            del self.keys[values["key_id"]]
        elif values["email"] in self.answers:
            self.keys[values["email"]] = values["key_hash"]
            output = values["email"]
        return subprocess.CompletedProcess([], 0, output, "")

    def request(self, _method, _url, headers, _body):
        secret = headers[0].removeprefix("x-api-key: ")
        owners = {key_hash: email for email, key_hash in self.keys.items()}
        return self.answers[owners[hashlib.sha256(secret.encode()).hexdigest()]], ""


def check_immich_keys(key_dir):
    refused, silent, newcomer, unwritable = (
        {"id": name, "agent": agent, "email": f"{name}@example.com"}
        for name, agent in (("bob", "bob"), ("carol", "carol"), ("dave", "dave"), ("erin", "missing/erin"))
    )
    immich = FakeImmich({refused["email"]: 401, silent["email"]: 0, unwritable["email"]: 200, ALICE["email"]: 200})
    hook = load("immich-server-bootstrap.py", key_dir, (refused, silent, newcomer, unwritable, ALICE))
    hook.docker_curl_status = immich.request
    pilib.postgres_sql = immich.postgres_sql
    pilib.hand_to_gateway = lambda *_args: True
    pilib.container_is_running = pilib.wait_for_health = lambda _name: True

    status, messages = exit_and_stderr(hook.main)
    check(
        status == 1 and "an Immich key for bob, carol, missing/erin\n" in messages,
        f"whoever has an account and no key fails the hook, which names them: {status} {messages}",
    )
    check(
        [file.name for file in key_dir.iterdir()] == ["alice"] and list(immich.keys) == [ALICE["email"]],
        f"the next person still gets theirs, and the other keys are dropped: {immich.keys}",
    )

    hook.assistant_people = lambda: [ALICE]
    pilib.wait_for_health = lambda _name: False
    status, messages = exit_and_stderr(hook.main)
    check((status, messages) == (0, ""), f"nothing is left to do once everyone has theirs: {status} {messages}")


def main():
    # Whatever is not stubbed must not reach a stack running on this host.
    pilib.docker = None
    pilib.wait_for_health = lambda *_args: False
    pilib.container_env_value = lambda *_args: "set"
    with tempfile.TemporaryDirectory() as key_dir:
        check_not_ready(Path(key_dir))
        check_immich_keys(Path(key_dir))
    finish()


load_script(HOOKS[0])
pilib = sys.modules["pilib"]

if __name__ == "__main__":
    main()
