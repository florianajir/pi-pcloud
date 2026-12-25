#!/usr/bin/env python3
"""paperless-bootstrap.py starts Django only for the people whose stored token
is missing, refused, or someone else's, and deletes the token of whoever the
assistant no longer answers."""

import tempfile
from pathlib import Path

from testlib import check, exit_and_stderr, finish, load_script

hook = load_script("paperless-bootstrap.py")
pilib = hook.pilib

ALICE, BOB = "a" * 40, "b" * 40
NEW = "c" * 40


def run(stored, accepted, accounts):
    """One run: `stored` tokens on disk, `accepted` {token: username} by the API,
    `accounts` {username: token} in Paperless. Returns the usernames Django was
    asked for, None when it did not start, and the files left."""
    asked = []

    def ui_settings(*args):
        username = accepted.get(args[1].removeprefix("Authorization: Token "))
        if username is None:
            raise pilib.CurlError(["curl"], 22, "401")
        return {"user": {"username": username}}

    def account_tokens(people):
        asked.append([person["id"] for person in people])
        return {person["id"]: accounts[person["id"]] for person in people if person["id"] in accounts}

    pilib.docker_curl_json = ui_settings
    hook.account_tokens = account_tokens
    with tempfile.TemporaryDirectory() as directory:
        token_dir = Path(directory)
        hook.assistant_secret_dir = lambda _plugin: token_dir
        for agent, token in stored.items():
            (token_dir / agent).write_text(token, encoding="utf-8")
        status, messages = exit_and_stderr(hook.main)
        check(status == 0, f"the hook ends well: {status} {messages}")
        files = {f.name: f.read_text(encoding="utf-8") for f in token_dir.iterdir()}
    check(len(asked) < 2, f"one Django start for everyone: {asked}")
    return (asked[0] if asked else None), files


def main():
    # Whatever is not stubbed must not reach a stack running on this host.
    pilib.docker = None
    pilib.container_is_running = lambda _name: True
    pilib.wait_for_health = lambda *_args: True
    hook.ensure_stats_token = lambda: None
    hook.service_enabled = lambda _service: True
    hook.hand_to_gateway = lambda *_args: None
    hook.assistant_people = lambda: [{"id": "alice", "agent": "alice"}, {"id": "bob", "agent": "bob"}]

    both = {"alice": ALICE, "bob": BOB}
    api = {ALICE: "alice", BOB: "bob"}
    check(run(both, api, both) == (None, both), "Django does not start when every token answers")
    check(run({"alice": ALICE}, api, both) == (["bob"], both), "a missing token is asked for, alone")
    renewed = {"alice": NEW, "bob": BOB}
    check(run(both, {BOB: "bob"}, renewed) == (["alice"], renewed), "a refused token is replaced")
    swapped = {"alice": BOB, "bob": BOB}
    check(run(swapped, api, both) == (["alice"], both), "a token that opens someone else's account is replaced")
    check(run({"alice": ALICE}, api, {"alice": ALICE}) == (["bob"], {"alice": ALICE}), "no account, no file")
    three = {**both, "carol": NEW}
    check(run(three, api, three) == (None, both), "someone who left loses their token, and nobody else does")
    hook.assistant_people = list
    check(run(three, api, three) == (None, three), "an empty list deletes nothing")
    finish()


if __name__ == "__main__":
    main()
