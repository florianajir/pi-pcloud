#!/usr/bin/env python3
"""Post-start for digarr, through its API as the service account its first start
creates: closes the setup page, connects Lidarr and the gateway's `auto` model,
makes ADMIN_USER an admin, and gives every account a Lidarr target.

A connection already saved keeps its settings, so an admin can choose another
model; only the key of one that still points at the stack is sent again.
An account exists from its owner's first SSO sign-in: whoever signs in later is
handled at the next start, or by re-running `make enable` on digarr.
"""

import json
from typing import Any

import pilib
from pilib import (
    LIDARR,
    CurlError,
    die,
    docker_curl_json,
    gateway_key,
    lidarr_api_key,
    log,
    log_debug,
    resolve_data_location_path,
    service_enabled,
    service_selected,
    wait_for_health,
)

DIGARR_CONTAINER = "pi-digarr"
DIGARR = "http://pi-digarr:3000"
GATEWAY_URL = "http://agentgateway:4000/v1"
# `none`, or Lidarr also fetches every later release of the artist whose one
# album was approved.
TARGET = {"useServerConnection": True, "monitorNewItems": "none"}


def sign_in() -> str:
    env_file = resolve_data_location_path() / "digarr" / "digarr.env"
    password = pilib.read_env_value_from_file(env_file, "DIGARR_INITIAL_PASSWORD")
    if not password:
        die(f"no DIGARR_INITIAL_PASSWORD in {env_file}; digarr-pre-start.sh writes it")
    username = pilib.container_env_value(DIGARR_CONTAINER, "DIGARR_INITIAL_USERNAME")
    credentials = json.dumps({"username": username, "password": password})
    try:
        login = docker_curl_json(
            "-H", "Content-Type: application/json", f"{DIGARR}/api/v1/auth/login", body=credentials
        )  # fmt: skip
    except CurlError as exc:
        die(f"{username} cannot sign in to digarr with the password in {env_file}: {exc}")
    return login.get("token") or die("digarr's sign-in returned no token; its API changed")


def api(token: str, method: str, path: str, body=None) -> Any:
    status, answer = pilib.bearer_api(DIGARR, token, method, f"/api/v1{path}", body)
    if not 200 <= status < 300:
        die(f"digarr answered HTTP {status} to {method} {path}")
    return answer


def finish_setup(token: str) -> None:
    if api(token, "GET", "/setup/status").get("setupComplete"):
        log_debug("digarr's setup is already complete")
        return
    api(token, "POST", "/setup/complete", {})
    log("Completed digarr's setup")


def ensure_admin(token: str, users: list[dict]) -> None:
    # LLDAP lowercases every username, whatever ADMIN_USER's case.
    name = pilib.get_env_value("ADMIN_USER").lower()
    for user in users:
        if user["username"].lower() == name and not user["isAdmin"]:
            api(token, "PATCH", f"/users/{user['id']}", {"isAdmin": True})
            log(f"Made {user['username']} an admin of digarr")


def lidarr_targets(token: str) -> dict[int, dict]:
    return {
        target["userId"]: target["config"] for target in api(token, "GET", "/targets") if target["type"] == "lidarr"
    }


def ensure_lidarr_targets(token: str, users: list[dict]) -> None:
    """Without a target, digarr marks an approval done and sends it nowhere. The
    service account gets one too: digarr creates a target of its own, which
    monitors every later release, when it starts connected to Lidarr with none."""
    existing = lidarr_targets(token)
    missing = [user for user in users if user["id"] not in existing]
    if not missing:
        log_debug("every digarr account already has a Lidarr target")
        return
    for user in missing:
        api(token, "POST", "/targets", {"type": "lidarr", "name": "Lidarr", "config": TARGET, "userId": user["id"]})
    saved = lidarr_targets(token)
    if any(saved.get(user["id"]) != TARGET for user in missing):
        die("digarr did not keep a Lidarr target as sent: an approval could fetch more than its album")
    log(f"Gave a Lidarr target to {', '.join(user['username'] for user in missing)}")


def connect(token: str, settings: dict, what: str, endpoint: dict, defaults: dict, key: dict) -> None:
    """`defaults` are the admin's to change afterwards. The key is sent on every
    run: digarr masks the saved one, so a rotation could not be seen."""
    if not any(settings.get(field) for field in endpoint):
        api(token, "PATCH", "/settings", endpoint | defaults | key)
        log(f"Connected digarr to {what}")
    elif all(settings.get(field) == value for field, value in endpoint.items()):
        api(token, "PATCH", "/settings", key)
        log_debug(f"digarr is already connected to {what}; sent its key again")
    else:
        log_debug(f"digarr is connected to something other than {what}; left alone")


def configure(token: str) -> None:
    finish_setup(token)
    users = api(token, "GET", "/users")
    ensure_admin(token, users)
    settings = api(token, "GET", "/settings")

    if service_enabled("lidarr"):
        ensure_lidarr_targets(token, users)
        connect(token, settings, "Lidarr", {"lidarrUrl": LIDARR}, {}, {"lidarrApiKey": lidarr_api_key()})
    else:
        log_debug("lidarr is not enabled; digarr's approvals fetch nothing")

    if service_selected("agentgateway"):
        endpoint = {"aiProvider": "openai-compatible", "aiBaseUrl": GATEWAY_URL}
        connect(token, settings, "the gateway", endpoint, {"aiModel": "auto"}, {"aiApiKey": gateway_key("digarr")})
    else:
        log_debug("agentgateway is not enabled; digarr has no model to ask")


def main() -> int:
    if not wait_for_health(DIGARR_CONTAINER):
        die("digarr did not become healthy")
    token = sign_in()
    try:
        configure(token)
    finally:
        pilib.bearer_api(DIGARR, token, "POST", "/api/v1/auth/logout", {})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
