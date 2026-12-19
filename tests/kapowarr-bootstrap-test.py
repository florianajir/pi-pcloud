#!/usr/bin/env python3
"""What scripts/kapowarr-bootstrap.py writes to Kapowarr's qBittorrent client:
on a start, and when rotate-password.sh sets KAPOWARR_UPDATE_CLIENT. Kapowarr's
API is a stand-in that records the writes."""

from testlib import check, finish, load_script

bootstrap = load_script("kapowarr-bootstrap.py")
bootstrap.log = lambda _msg: None
wait_for_api_key = bootstrap.wait_for_api_key
attempts = []
bootstrap.wait_for_api_key = lambda n: attempts.append(n) or "key"
bootstrap.configure_root_folders = bootstrap.configure_settings = lambda _key: None

CURRENT = {"id": 3, "title": "qBittorrent", "base_url": bootstrap.QB_BASE_URL, "username": "admin", "password": "old"}


def run(clients, update=False, fail=False, user="admin"):
    """main() against a stand-in for `call`: its status, and the writes it made."""
    writes = []

    def call(method, path, params=None, body=None):
        if fail:
            raise OSError("connection refused")
        if method == "GET" and path == "/externalclients":
            return 200, {"result": clients}
        writes.append((method, path, body))
        return 200, {"result": {}}

    bootstrap.call = call
    bootstrap.USER, bootstrap.PASS = user, "new"
    bootstrap.UPDATE_CLIENT = update
    return bootstrap.main(), writes


def requests(writes):
    return [(method, path) for method, path, _ in writes]


def main():
    _, writes = run([])
    check(requests(writes) == [("POST", "/externalclients")], f"a start adds a missing client: {writes}")
    check(
        writes[0][2]["base_url"] == bootstrap.QB_BASE_URL and writes[0][2]["password"] == "new",
        "the added client points at qBittorrent through gluetun, with PASSWORD",
    )

    _, writes = run([CURRENT])
    check(writes == [], f"a start leaves a current client alone: {writes}")

    _, writes = run([{**CURRENT, "base_url": "http://localhost:8080"}])
    check(requests(writes) == [("PUT", "/externalclients/3")], f"a start converges the client's URL: {writes}")

    rc, writes = run([CURRENT], update=True)
    check(requests(writes) == [("PUT", "/externalclients/3")], f"an update rewrites the client: {writes}")
    check(rc == 0 and writes[0][2]["password"] == "new", "an update stores the new password")

    rc, writes = run([], update=True)
    check(rc == bootstrap.NO_CLIENT and writes == [], f"an update with no client skips, adding none: {writes}")

    rc, _ = run([CURRENT], fail=True)
    check(rc == 0, "a start Kapowarr refuses only warns")

    rc, _ = run([CURRENT], update=True, fail=True)
    check(rc == 1, "an update Kapowarr refuses fails")

    rc, writes = run([CURRENT], update=True, user=None)
    check(rc == 1 and writes == [], "an update without credentials fails")

    attempts.clear()
    run([CURRENT])
    run([CURRENT], update=True)
    check(attempts == [60, 1], f"a start waits for the API, an update tries it once: {attempts}")

    sleeps = []
    bootstrap.time.sleep = sleeps.append
    run([], fail=True)
    check(wait_for_api_key(1) is None and sleeps == [], f"a single attempt never sleeps: {sleeps}")
    check(wait_for_api_key(3) is None and len(sleeps) == 2, f"only between attempts: {sleeps}")

    finish()


if __name__ == "__main__":
    main()
