#!/usr/bin/env python3
"""Store the Immich API key a person created, for the assistant's photo tool.

Immich has no way for an administrator to mint a key for someone else, so the
person creates one in Immich (Account settings > API keys) with asset.read,
asset.view and album.read, which the plugin uses, and user.read, with which
this script checks whose key it is. Then the operator runs:

    make assistant-immich-key person=<LLDAP uid>

The key is read without echo, checked from inside the gateway's container - the
same network path the plugin takes - against the person's own account and the
three permissions, and written where compose mounts it for the immich plugin.
That person's agent has the tool from its next turn; nothing restarts.
"""

import getpass
import json
import os
import subprocess
import sys

from pilib import container_is_running, die, log, resolve_data_location_path, safe_chmod, write_file_atomic

GATEWAY = "pi-openclaw"
IMMICH = "pi-immich"
# The image's `node` user, which reads the key.
CONTAINER_UID = 1000
# What config/openclaw/plugins/immich calls, each with the permission it needs.
CHECK = """
const key = (await new Response(process.stdin).text()).trim();
const base = "http://immich-server:2283/api";
const call = (path, init = {}) =>
  fetch(base + path, { ...init, headers: { "x-api-key": key, "content-type": "application/json" } });
const result = { missing: [] };
const me = await call("/users/me");
if (me.status === 401) {
  result.error = "Immich does not know this key";
} else if (me.status === 403) {
  result.error = "the key lacks user.read, needed to check whose it is";
} else if (!me.ok) {
  result.error = `Immich answered ${me.status} for the key's own account`;
} else {
  result.email = (await me.json()).email;
  const search = await call("/search/metadata", { method: "POST", body: JSON.stringify({ size: 1 }) });
  if (search.status === 403) result.missing.push("asset.read");
  const albums = await call("/albums");
  if (albums.status === 403) result.missing.push("album.read");
  const first = search.ok ? (await search.json())?.assets?.items?.[0] : null;
  if (first) {
    const preview = await call(`/assets/${first.id}/thumbnail`);
    if (preview.status === 403) result.missing.push("asset.view");
  }
}
console.log(JSON.stringify(result));
"""


def person_for(uid):
    people_file = resolve_data_location_path() / "openclaw" / "people.json"
    try:
        people = json.loads(people_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        die(f"cannot read the assistant's people list ({exc}); is OpenClaw set up?")
    for person in people:
        if uid in (person.get("id"), person.get("agent")):
            return person
    die(f"the assistant has no person {uid!r}: " + ", ".join(sorted(person["id"] for person in people)))


def check_key(key):
    proc = subprocess.run(
        ["docker", "exec", "-i", GATEWAY, "node", "--input-type=module", "-e", CHECK],
        input=key,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    try:
        return json.loads(proc.stdout.strip().splitlines()[-1])
    except (IndexError, json.JSONDecodeError):
        die(f"could not check the key from {GATEWAY}: {proc.stderr.strip()[-300:]}")


def main():
    if len(sys.argv) != 2 or not sys.argv[1]:
        die("usage: openclaw-immich-key.py <LLDAP uid>")
    person = person_for(sys.argv[1])
    for container in (GATEWAY, IMMICH):
        if not container_is_running(container):
            die(f"{container} is not running")

    prompt = f"Immich API key of {person['id']} (not shown): "
    key = getpass.getpass(prompt) if sys.stdin.isatty() else sys.stdin.readline()
    key = key.strip()
    if not key:
        die("no key given")

    result = check_key(key)
    if result.get("error"):
        die(result["error"])
    if result.get("email", "").lower() != str(person.get("email", "")).lower():
        die(f"this key belongs to {result.get('email')}, not to {person['id']}: create it from their own account")
    if result["missing"]:
        die("the key lacks " + ", ".join(result["missing"]) + ": edit its permissions in Immich, or create another")

    key_dir = resolve_data_location_path() / "openclaw" / "secrets" / "immich"
    if not key_dir.is_dir():
        die(f"{key_dir} does not exist yet: run `make update` once with immich-server and openclaw enabled")
    key_file = key_dir / person["agent"]
    try:
        write_file_atomic(key_file, key + "\n")
        safe_chmod(0o600, key_file)
        os.chown(key_file, CONTAINER_UID, CONTAINER_UID)
    except PermissionError:
        die(f"cannot write {key_file}: run it with sudo")
    log(f"Stored {person['id']}'s Immich key: their assistant has immich_on_this_day from its next turn")


if __name__ == "__main__":
    main()
