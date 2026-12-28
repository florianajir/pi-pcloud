#!/usr/bin/env python3
"""What scripts/lidarr-bootstrap.py writes to Lidarr's qBittorrent client and
naming settings. Lidarr's API is a stand-in that records the writes."""

from testlib import check, exit_and_stderr, finish, load_script

bootstrap = load_script("lidarr-bootstrap.py")
bootstrap.lidarr_api_key = lambda: "key"
bootstrap.wait_for_health = lambda _container: True
bootstrap.service_enabled = lambda service: service == "qbittorrent"
bootstrap.ensure_root_folder = lambda _key: None
ensure_track_renaming, bootstrap.ensure_track_renaming = bootstrap.ensure_track_renaming, lambda _key: None
bootstrap.pilib.get_env_value = lambda _key: "admin"
bootstrap.pilib.read_env_value_from_file = lambda _path, _key: "rotated"

SCHEMA = {
    "implementation": "QBittorrent",
    "enable": False,
    "fields": [
        {"name": "host", "value": "localhost"},
        {"name": "port", "value": 8080},
        {"name": "username"},
        {"name": "password"},
        {"name": "musicCategory", "value": "lidarr"},
    ],
}


def run(clients, refuse=False, running=True):
    """main() against a stand-in for `api`: its status, its messages, and the writes it made."""
    writes = []

    def api(_base, _key, method, path, body=None):
        if method == "GET":
            return [SCHEMA] if path == "downloadclient/schema" else clients
        writes.append((method, path, body))
        if refuse:
            raise bootstrap.pilib.CurlError(["curl"], 22, "HTTP 400")
        return {}

    bootstrap.api = api
    bootstrap.container_is_running = lambda _container: running
    messages = []
    bootstrap.log = messages.append
    status, _ = exit_and_stderr(bootstrap.main)
    return status, messages, writes


def renaming_writes(naming):
    writes = []

    def api(_base, _key, method, path, body=None):
        if method == "GET":
            return naming
        writes.append((method, path, body))

    bootstrap.api = api
    bootstrap.log = lambda _message: None
    ensure_track_renaming("key")
    return writes


def requests(writes):
    return [(method, path) for method, path, _ in writes]


def main():
    _, _, writes = run([])
    check(requests(writes) == [("POST", "downloadclient")], f"a start adds a missing client: {writes}")
    added = writes[0][2]
    values = bootstrap.field_values(added)
    check(
        (values["host"], values["username"], values["password"]) == ("gluetun", "admin", "rotated"),
        f"the added client points at qBittorrent through gluetun, with the stack's login: {values}",
    )
    check(added["name"] == "qBittorrent" and added["enable"] is True, f"the added client is enabled: {added}")

    stored = bootstrap.with_fields({**added, "id": 3}, {"password": "********"})
    put = [("PUT", "downloadclient/3?forceSave=true")]

    status, messages, writes = run([stored])
    check(status == 0 and requests(writes) == put, f"a stored client is written again, untested: {writes}")
    check(
        writes[0][2] == bootstrap.with_fields(stored, {"password": "rotated"}),
        f"  with the generated password, the rest left as it was: {writes[0][2]}",
    )
    check(messages == [], f"  and nothing reported: {messages}")

    _, messages, writes = run([bootstrap.with_fields(stored, {"host": "localhost"})])
    check(bootstrap.field_values(writes[0][2])["host"] == "gluetun", f"a client that drifted converges: {writes}")
    check(messages == ["Updated Lidarr's qBittorrent download client"], f"  and is reported: {messages}")

    bootstrap.pilib.get_env_value = lambda _key: "ab"
    own_login = bootstrap.with_fields(stored, {"username": "own"})
    status, messages, writes = run([own_login])
    bootstrap.pilib.get_env_value = lambda _key: "admin"
    check(
        status == 0 and writes[0][2] == own_login and messages == [],
        f"with an ADMIN_USER qBittorrent refuses, a stored login is left alone: {writes} {messages}",
    )

    status, _, _ = run([stored], refuse=True)
    check(status == 1, "a refused update fails the hook, which rotate-secret.sh reports")

    def refused_root_folder(_key):
        raise bootstrap.pilib.CurlError(["curl"], 22, "HTTP 400")

    accepted, bootstrap.ensure_root_folder = bootstrap.ensure_root_folder, refused_root_folder
    status, _, writes = run([stored])
    bootstrap.ensure_root_folder = accepted
    check(
        status == 1 and requests(writes) == put,
        f"a refused root folder fails the hook, the password still written: {status} {writes}",
    )

    status, _, writes = run([stored], running=False)
    check(status == 0 and writes == [], f"a stopped Lidarr is left for its next start: {status} {writes}")

    naming = {"id": 1, "renameTracks": False, "multiDiscTrackFormat": "own"}
    writes = renaming_writes(naming)
    check(
        writes == [("PUT", "config/naming/1", {**naming, "renameTracks": True})],
        f"track renaming is turned on, the formats left as they were: {writes}",
    )
    writes = renaming_writes({**naming, "renameTracks": True})
    check(writes == [], f"  and not written again once on: {writes}")

    finish()


if __name__ == "__main__":
    main()
