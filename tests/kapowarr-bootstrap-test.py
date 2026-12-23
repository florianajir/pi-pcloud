#!/usr/bin/env python3
"""What scripts/kapowarr-bootstrap.py writes to Kapowarr, and its exit status when
Kapowarr refuses. Kapowarr's API is a stand-in that records the writes;
tests/kapowarr-contract.py runs the hook against the image."""

from testlib import check, finish, load_script

bootstrap = load_script("kapowarr-bootstrap.py")
wait_for_api_key = bootstrap.wait_for_api_key
bootstrap.wait_for_api_key = lambda _n: "key"

CLIENT = {"id": 3, "title": "qBittorrent", "base_url": bootstrap.QB_BASE_URL, "username": "admin", "password": "qb"}
# Kapowarr adds the trailing slash.
FOLDERS = [{"folder": f"{folder}/"} for folder in bootstrap.ROOT_FOLDERS]
CONFIGURED = {"/rootfolder": FOLDERS, "/settings": bootstrap.DESIRED_SETTINGS, "/externalclients": [CLIENT]}
EMPTY = {"/rootfolder": [], "/settings": {}, "/externalclients": []}


def run(state, refused=(), password="qb"):
    """main() against a Kapowarr in <state> that refuses writes to the <refused>
    paths: its status, the writes it attempted and what it logged."""
    writes, logged = [], []

    def call(method, path, params=None, body=None):
        if method == "GET":
            return 200, {"result": state[path]}
        writes.append((method, path, body))
        if path in refused:
            raise OSError("HTTP Error 400: BAD REQUEST")
        return 200, {"result": {}}

    bootstrap.call, bootstrap.log = call, logged.append
    bootstrap.QB_USER, bootstrap.QB_PASS = "admin", password
    return bootstrap.main(), writes, logged


def requests(writes):
    return [(method, path) for method, path, _ in writes]


def main():
    rc, writes, _ = run(EMPTY)
    every_write = [("POST", "/rootfolder")] * 2 + [("PUT", "/settings"), ("POST", "/externalclients")]
    check(rc == 0 and requests(writes) == every_write, f"a first start configures everything: {writes}")
    added = writes[-1][2]
    check(
        added["base_url"] == bootstrap.QB_BASE_URL and added["password"] == "qb",
        "the added client points at qBittorrent through gluetun, with the generated password",
    )
    check(
        added["download_type"] == bootstrap.TORRENT and added["enabled"] is True,
        f"the added client carries the fields Kapowarr's API requires: {added}",
    )

    rc, writes, logged = run(CONFIGURED)
    check(rc == 0 and writes == [] and logged == [], f"a start leaves a configured Kapowarr alone: {writes} {logged}")

    _, writes, _ = run({**CONFIGURED, "/externalclients": [{**CLIENT, "base_url": "http://localhost:8080"}]})
    check(requests(writes) == [("PUT", "/externalclients/3")], f"a start converges the client's URL: {writes}")

    rc, writes, _ = run(CONFIGURED, password="rotated")
    check(rc == 0, "a Kapowarr that takes the password succeeds")
    check(requests(writes) == [("PUT", "/externalclients/3")], f"a start converges a rotated password: {writes}")
    rewritten = writes[0][2]
    check(rewritten["password"] == "rotated" and rewritten["enabled"] is True, "  with every field the PUT requires")

    rc, writes, _ = run({**CONFIGURED, "/externalclients": []}, password="")
    check(rc == 0 and writes == [], f"without qBittorrent's password, no client is added: {writes}")

    for path, step in (
        ("/rootfolder", "root folder"),
        ("/settings", "settings"),
        ("/externalclients", "external client"),
    ):
        rc, writes, logged = run(EMPTY, refused=[path])
        check(rc == 1, f"a Kapowarr that refuses the {step} fails the hook")
        attempted = {written for _, written, _ in writes}
        check(attempted == set(EMPTY), f"  once every step has run: {writes}")
        errors = [line for line in logged if line.startswith("ERROR: ")]
        check(len(errors) == 1 and f"{step} step" in errors[0], f"  naming the step: {logged}")

    rc, _, _ = run(EMPTY, refused=["/settings"], password="")
    check(rc == 1, "a refused setting fails the hook without qBittorrent too")

    bootstrap.wait_for_api_key = lambda _n: None
    rc, writes, _ = run(EMPTY)
    check(rc == 1 and writes == [], f"so does a Kapowarr that gives no API key: {writes}")

    sleeps = []
    bootstrap.time.sleep = sleeps.append
    check(wait_for_api_key(1) is None and sleeps == [], f"a single attempt never sleeps: {sleeps}")
    check(wait_for_api_key(3) is None and len(sleeps) == 2, f"only between attempts: {sleeps}")

    finish()


if __name__ == "__main__":
    main()
