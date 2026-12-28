#!/usr/bin/env python3
"""Post-start for Lidarr: the music root folder, track renaming, qBittorrent as
its download client, and Lidarr as an application in Prowlarr, which then pushes
it every indexer. Idempotent: each is created when missing and corrected where a
field this script owns differs. The download client is written on every start:
Lidarr returns its password masked, so one rotated since cannot be told from the
current one.

The download client and the application are built from the live schemas, so
their field names follow the installed versions.
"""

import json
import xml.etree.ElementTree as ET

import pilib
from pilib import (
    LIDARR,
    PROJECT_DIR,
    container_is_running,
    die,
    docker_curl_json,
    lidarr_api_key,
    log,
    log_debug,
    log_error,
    service_enabled,
    wait_for_health,
)

LIDARR_CONTAINER = "pi-lidarr"
PROWLARR_CONTAINER = "pi-prowlarr"
PROWLARR = "http://pi-prowlarr:9696"
QB_ENV_FILE = PROJECT_DIR / "config" / "qbittorrent" / "qbittorrent.env"

# download/ in qBittorrent's and Lidarr's mounts alike; Navidrome reads it.
ROOT_FOLDER = "/downloads/music"
# The profiles Lidarr seeds on a fresh install. Only the root folder's defaults
# for the add-artist dialog, which offers the others.
QUALITY_PROFILE = "Any"
METADATA_PROFILE = "Standard"

QB_NAME = "qBittorrent"
# qBittorrent runs in gluetun's network namespace, so it answers on gluetun's
# name. The schema's port (8080) and category (lidarr) already fit.
QB_FIELDS = {"host": "gluetun"}


def api(base: str, key: str, method: str, path: str, body=None):
    args = ["-X", method, "-H", f"X-Api-Key: {key}"]
    if body is not None:
        args += ["-H", "Content-Type: application/json"]
    payload = None if body is None else json.dumps(body)
    return docker_curl_json(*args, f"{base}/api/v1/{path}", body=payload)


def field_values(item: dict) -> dict:
    return {f.get("name"): f.get("value") for f in item.get("fields", [])}


def with_fields(item: dict, values: dict) -> dict:
    fields = [{**f, "value": values[f["name"]]} if f.get("name") in values else f for f in item.get("fields", [])]
    return {**item, "fields": fields}


def schema_for(base: str, key: str, path: str, implementation: str) -> dict:
    for item in api(base, key, "GET", f"{path}/schema"):
        if item.get("implementation") == implementation:
            return item
    die(f"{base} offers no {implementation} {path}; its API changed")


def profile_id(key: str, path: str, name: str) -> int:
    profiles = api(LIDARR, key, "GET", path)
    if not profiles:
        die(f"Lidarr has no {path}")
    return next((p["id"] for p in profiles if p.get("name") == name), profiles[0]["id"])


def ensure_root_folder(key: str) -> None:
    folders = api(LIDARR, key, "GET", "rootfolder")
    if any((f.get("path") or "").rstrip("/") == ROOT_FOLDER for f in folders):
        log_debug(f"Lidarr root folder {ROOT_FOLDER} already present")
        return
    api(
        LIDARR,
        key,
        "POST",
        "rootfolder",
        {
            "name": "Music",
            "path": ROOT_FOLDER,
            "defaultQualityProfileId": profile_id(key, "qualityprofile", QUALITY_PROFILE),
            "defaultMetadataProfileId": profile_id(key, "metadataprofile", METADATA_PROFILE),
        },
    )
    log(f"Added Lidarr root folder {ROOT_FOLDER}")


def ensure_track_renaming(key: str) -> None:
    """Off by default in Lidarr, which then imports files under their own names,
    flat in the artist's folder: the discs of an album overwrite each other."""
    naming = api(LIDARR, key, "GET", "config/naming")
    if naming["renameTracks"]:
        log_debug("Lidarr already renames tracks")
        return
    api(LIDARR, key, "PUT", f"config/naming/{naming['id']}", {**naming, "renameTracks": True})
    log("Turned on Lidarr's track renaming")


def ensure_download_client(key: str) -> None:
    user = pilib.get_env_value("ADMIN_USER")
    password = pilib.read_env_value_from_file(QB_ENV_FILE, "QBITTORRENT_PASSWORD")
    if not (user and password):
        die(f"ADMIN_USER or {QB_ENV_FILE}'s QBITTORRENT_PASSWORD is not set; cannot register qBittorrent in Lidarr")

    readable = {**QB_FIELDS, "username": user}
    desired = {**readable, "password": password}
    current = next((c for c in api(LIDARR, key, "GET", "downloadclient") if c.get("name") == QB_NAME), None)
    if current is None:
        client = with_fields(schema_for(LIDARR, key, "downloadclient", "QBittorrent"), desired)
        api(LIDARR, key, "POST", "downloadclient", {**client, "name": QB_NAME, "enable": True})
        log(f"Added qBittorrent ({QB_FIELDS['host']}) to Lidarr")
        return

    # qBittorrent refuses such a name and keeps its own login, which only the
    # operator can have entered here.
    if len(user) < 3:
        readable = desired = QB_FIELDS

    # forceSave skips the login test, which a qBittorrent that is down would fail.
    api(LIDARR, key, "PUT", f"downloadclient/{current['id']}?forceSave=true", with_fields(current, desired))
    values = field_values(current)
    if all(values.get(k) == v for k, v in readable.items()):
        log_debug("Lidarr's qBittorrent download client already configured, password written again")
    else:
        log("Updated Lidarr's qBittorrent download client")


def prowlarr_api_key() -> str:
    """Prowlarr's key, from the host copy of the config.xml
    scripts/prowlarr-pre-start.sh renders."""
    path = pilib.resolve_data_location_path() / "prowlarr" / "config.xml"
    try:
        return (ET.parse(path).getroot().findtext("ApiKey") or "").strip()
    except (OSError, ET.ParseError) as exc:
        die(f"could not read Prowlarr's API key from {path}: {exc}")


def ensure_prowlarr_application(lidarr_key: str) -> None:
    key = prowlarr_api_key()
    if not key:
        die("Prowlarr's config.xml holds no API key")

    desired = {"prowlarrUrl": PROWLARR, "baseUrl": LIDARR, "apiKey": lidarr_key}
    current = next((a for a in api(PROWLARR, key, "GET", "applications") if a.get("implementation") == "Lidarr"), None)
    if current is None:
        app = with_fields(schema_for(PROWLARR, key, "applications", "Lidarr"), desired)
        api(PROWLARR, key, "POST", "applications", {**app, "name": "Lidarr"})
        log("Registered Lidarr in Prowlarr, which now syncs it the indexers")
        return

    values = field_values(current)
    # Prowlarr may mask a stored key: compare it only when it reads back in clear.
    stored_key = values.get("apiKey") or ""
    if stored_key and set(stored_key) <= {"*"}:
        values["apiKey"] = lidarr_key
    stale = [k for k, v in desired.items() if values.get(k) != v]
    if not stale:
        log_debug("Lidarr already registered in Prowlarr")
        return
    api(PROWLARR, key, "PUT", f"applications/{current['id']}", with_fields(current, desired))
    log(f"Updated Lidarr's registration in Prowlarr ({', '.join(stale)})")


def main() -> int:
    if not container_is_running(LIDARR_CONTAINER):
        log("Lidarr is not running, skipping")
        return 0

    key = lidarr_api_key()
    if not wait_for_health(LIDARR_CONTAINER):
        die("Lidarr did not become healthy")

    # A disabled service is never registered: both servers test a connection
    # before they save one.
    steps = [ensure_root_folder, ensure_track_renaming]
    if service_enabled("qbittorrent"):
        steps.append(ensure_download_client)
    else:
        log_debug("qbittorrent is not enabled; leaving Lidarr's download clients alone")
    if service_enabled("prowlarr") and container_is_running(PROWLARR_CONTAINER):
        steps.append(ensure_prowlarr_application)
    else:
        log_debug("prowlarr is not running; Lidarr gets no indexers from it")

    # Each on its own: a refused root folder must not keep a rotated password
    # from the download client.
    failed = False
    for step in steps:
        try:
            step(key)
        except pilib.CurlError as exc:
            log_error(f"{step.__name__} failed: {exc}")
            failed = True
    if failed:
        die("Lidarr bootstrap failed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
