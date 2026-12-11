#!/usr/bin/env python3
"""Post-start for n8n: the OpenAI credential its AI nodes select on their own.

scripts/n8n-pre-start.sh points every OpenAI credential at agentgateway through
CREDENTIALS_OVERWRITE_DATA, which fills a credential's empty fields each time
it is used. n8n cannot create a credential from its configuration, so this
imports one that holds no data at all: the editor selects it in a new AI node,
and the key stays out of n8n's database. Deleted, it comes back on the next
start.

The import works before anyone has claimed the instance: the credential lands
in the owner's personal project, which the setup screen then hands over.
"""

import json
import subprocess
import time

import pilib
from pilib import die, log, log_debug, log_warn

CONTAINER = "pi-n8n"
CREDENTIAL = {"id": "agentgateway", "name": "agentgateway", "type": "openAiApi", "data": {}}

# n8n's CLI is the only documented way to read a credential, and it loads all
# of n8n for it (13 s on the Pi) on every start. So the check reads the table:
# a bump that moves it makes node throw, and the hook exits non-zero.
EXISTS_JS = """
const { DatabaseSync } = require("node:sqlite");
const db = new DatabaseSync("/home/node/.n8n/database.sqlite", { readOnly: true });
const row = db.prepare("SELECT id FROM credentials_entity WHERE id = ?").get(process.argv[1]);
console.log(row === undefined ? "false" : "true");
"""
IMPORT_ATTEMPTS = 5
IMPORT_RETRY_SECONDS = 10


def credential_exists():
    try:
        proc = subprocess.run(
            ["docker", "exec", CONTAINER, "node", "--no-warnings", "-e", EXISTS_JS, CREDENTIAL["id"]],
            capture_output=True, text=True, timeout=60, check=False,
        )  # fmt: skip
    except subprocess.TimeoutExpired:
        die("reading n8n's credentials table timed out")
    answer = proc.stdout.strip()
    if proc.returncode != 0 or answer not in ("true", "false"):
        die(f"could not read n8n's credentials table; has a bump moved it? {proc.stderr.strip()[-300:]}")
    return answer == "true"


def import_credential():
    """With n8n's own CLI, in a throwaway container on the same volume: inside
    pi-n8n, its ~410 MiB on top of the instance's would reach the 768m limit.
    SQLITE_BUSY, while the instance is still busy starting, is retried."""
    image = subprocess.run(
        ["docker", "inspect", "--format", "{{.Image}}", CONTAINER], capture_output=True, text=True, check=False
    ).stdout.strip()
    if not image:
        die(f"could not read {CONTAINER}'s image")
    command = ["docker", "run", "--rm", "-i", "--network", "none", "--volumes-from", CONTAINER, image]
    command += ["import:credentials", "--input=/dev/stdin"]
    for attempt in range(1, IMPORT_ATTEMPTS + 1):
        try:
            proc = subprocess.run(
                command, input=json.dumps([CREDENTIAL]), capture_output=True, text=True, timeout=300, check=False
            )
        except subprocess.TimeoutExpired:
            die("n8n import:credentials timed out")
        if proc.returncode == 0:
            return
        output = (proc.stdout + proc.stderr).strip()
        if "SQLITE_BUSY" not in output or attempt == IMPORT_ATTEMPTS:
            die(f"n8n import:credentials failed (exit {proc.returncode}): {output[-300:]}")
        log_debug(f"n8n's database is busy; retrying the import in {IMPORT_RETRY_SECONDS} s")
        time.sleep(IMPORT_RETRY_SECONDS)


def main():
    if not pilib.container_is_running(CONTAINER):
        log_debug(f"{CONTAINER} is not running; no AI credential to import")
        return
    if not pilib.container_env_value(CONTAINER, "CREDENTIALS_OVERWRITE_DATA"):
        log_debug(f"{CONTAINER} has no credential overwrite: agentgateway has not minted its key")
        return
    if not pilib.wait_for_health(CONTAINER):
        log_warn(f"{CONTAINER} is not healthy; the next start imports its AI credential")
        return
    if credential_exists():
        log_debug("n8n's agentgateway credential is in place")
        return
    import_credential()
    log("Imported n8n's agentgateway credential")


if __name__ == "__main__":
    main()
