#!/usr/bin/env python3
"""What scripts/kapowarr-bootstrap.py writes to Kapowarr's qBittorrent client.
Kapowarr's API is a stand-in that records the writes; tests/kapowarr-contract.py
runs the hook against the image."""

from testlib import check, finish, load_script

bootstrap = load_script("kapowarr-bootstrap.py")
bootstrap.log = lambda _msg: None
wait_for_api_key = bootstrap.wait_for_api_key
bootstrap.wait_for_api_key = lambda _n: "key"
steps = []
bootstrap.configure_root_folders = lambda _key: steps.append("root folders")
bootstrap.configure_settings = lambda _key: steps.append("settings")

CURRENT = {"id": 3, "title": "qBittorrent", "base_url": bootstrap.QB_BASE_URL, "username": "admin", "password": "qb"}


def run(clients, fail=False, password="qb"):
    """main() against a stand-in for `call`: its status, and the writes it made."""
    steps.clear()
    writes = []

    def call(method, path, params=None, body=None):
        if fail:
            raise OSError("connection refused")
        if method == "GET" and path == "/externalclients":
            return 200, {"result": clients}
        writes.append((method, path, body))
        return 200, {"result": {}}

    bootstrap.call = call
    bootstrap.QB_USER, bootstrap.QB_PASS = "admin", password
    return bootstrap.main(), writes


def requests(writes):
    return [(method, path) for method, path, _ in writes]


def main():
    _, writes = run([])
    check(requests(writes) == [("POST", "/externalclients")], f"a start adds a missing client: {writes}")
    added = writes[0][2]
    check(
        added["base_url"] == bootstrap.QB_BASE_URL and added["password"] == "qb",
        "the added client points at qBittorrent through gluetun, with the generated password",
    )
    check(
        added["download_type"] == bootstrap.TORRENT and added["enabled"] is True,
        f"the added client carries the fields Kapowarr's API requires: {added}",
    )

    _, writes = run([CURRENT])
    check(writes == [], f"a start leaves a current client alone: {writes}")

    _, writes = run([{**CURRENT, "base_url": "http://localhost:8080"}])
    check(requests(writes) == [("PUT", "/externalclients/3")], f"a start converges the client's URL: {writes}")

    rc, writes = run([CURRENT], password="rotated")
    check(rc == 0, "a Kapowarr that takes the password succeeds")
    check(requests(writes) == [("PUT", "/externalclients/3")], f"a start converges a rotated password: {writes}")
    rewritten = writes[0][2]
    check(rewritten["password"] == "rotated" and rewritten["enabled"] is True, "  with every field the PUT requires")

    rc, writes = run([], password="")
    check(rc == 0 and writes == [], f"without qBittorrent's password, no client is added: {writes}")

    rc, _ = run([CURRENT], fail=True)
    check(rc == 1, "a Kapowarr that refuses the client fails the hook, which rotate-secret.sh reports")
    check(steps == ["root folders", "settings"], f"  once its other steps have run: {steps}")

    bootstrap.wait_for_api_key = lambda _n: None
    rc, writes = run([CURRENT], password="rotated")
    check(rc == 1 and writes == [], f"so does a Kapowarr that gives no API key: {writes}")

    sleeps = []
    bootstrap.time.sleep = sleeps.append
    check(wait_for_api_key(1) is None and sleeps == [], f"a single attempt never sleeps: {sleeps}")
    check(wait_for_api_key(3) is None and len(sleeps) == 2, f"only between attempts: {sleeps}")

    finish()


if __name__ == "__main__":
    main()
