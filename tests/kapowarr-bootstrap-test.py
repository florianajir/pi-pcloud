#!/usr/bin/env python3
"""What scripts/kapowarr-bootstrap.py writes to Kapowarr's qBittorrent client:
on a start, and when rotate-password.sh sets KAPOWARR_UPDATE_CLIENT. Kapowarr's
API is a stand-in that records the writes."""

import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("kapowarr_bootstrap", ROOT / "scripts" / "kapowarr-bootstrap.py")
bootstrap = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bootstrap)
bootstrap.log = lambda _msg: None

CURRENT = {"id": 3, "title": "qBittorrent", "base_url": bootstrap.QB_BASE_URL, "username": "admin", "password": "old"}
results = []


def kapowarr(clients, fail=False):
    """A stand-in for `call`, and the writes it received."""
    writes = []

    def call(method, path, params=None, body=None):
        if fail:
            raise OSError("connection refused")
        if method == "GET" and path == "/externalclients":
            return 200, {"result": clients}
        writes.append((method, path, body))
        return 200, {"result": {}}

    return call, writes


def check(name, condition):
    results.append(condition)
    print(f"  {'ok' if condition else 'FAIL'}  {name}")


def run(clients, update=False, fail=False):
    bootstrap.call, writes = kapowarr(clients, fail)
    bootstrap.USER, bootstrap.PASS = "admin", "new"
    if update:
        return bootstrap.update_client("key"), writes
    bootstrap.configure_qbittorrent("key")
    return 0, writes


def main():
    _, writes = run([])
    check("a start adds a missing client", [(m, p) for m, p, _ in writes] == [("POST", "/externalclients")])
    check(
        "the added client points at qBittorrent through gluetun, with PASSWORD",
        writes[0][2]["base_url"] == bootstrap.QB_BASE_URL and writes[0][2]["password"] == "new",
    )

    _, writes = run([CURRENT])
    check("a start leaves an existing client alone", writes == [])

    rc, writes = run([CURRENT], update=True)
    check("an update rewrites the existing client", [(m, p) for m, p, _ in writes] == [("PUT", "/externalclients/3")])
    check("an update stores the new password", rc == 0 and writes[0][2]["password"] == "new")

    rc, writes = run([], update=True)
    check("an update adds a missing client", rc == 0 and [m for m, _, _ in writes] == ["POST"])

    rc, _ = run([CURRENT], update=True, fail=True)
    check("an update Kapowarr refuses fails", rc == 1)

    bootstrap.USER = None
    check("an update without credentials fails", bootstrap.update_client("key") == 1)

    if not all(results):
        print(f"kapowarr-bootstrap-test: {results.count(False)} failed")
        raise SystemExit(1)
    print(f"kapowarr-bootstrap-test: {len(results)} passed")


if __name__ == "__main__":
    main()
