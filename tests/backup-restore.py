#!/usr/bin/env python3
"""Backrest's s3-backup plan on CI's stack: every hook succeeds, and what the
snapshot holds restores.

Backrest runs the plan itself, so the hooks are the rendered config's, called the
way they are every night. The snapshot is restored beside its repository, the
settings and the assistant's records must be the live ones, each Postgres dump is
replayed into a new cluster as docs/BACKUP.md says to, and each live SQLite
database must have a sound copy, which the guide's command puts in its place.

For CI alone, once per boot: it takes a real snapshot and restores all of it, so
it refuses any repository but the directory CI's .env names.
"""

import json
import os
import re
import sys
from itertools import zip_longest

from testlib import ROOT, SUITE, check, finish, load_script, print_logs, wait_until

pilib = load_script("pilib.py")
docker = pilib.docker

PLAN = "s3-backup"
# BACKREST_S3_URI in .github/workflows/ci.yml.
CI_REPOSITORY = "/repos/ci"
RESTORED = "/repos/ci-restored"
SQLITE_COPIES = f"{RESTORED}/userdata/sqlite-backups/"
BACKREST = "pi-backrest"
POSTGRES = "pi-postgres"
NEW_CLUSTER = "pi-restored-postgres"


def in_backrest(script, *args):
    return docker("exec", BACKREST, "sh", "-euc", script, "sh", *args)


def output_of(result, what):
    if result.returncode != 0:
        sys.exit(f"{SUITE}: could not {what}: {(result.stderr or result.stdout).strip()[-2000:]}")
    return result.stdout


def plan_hooks():
    """The commands of the plan's start hooks, by their index in the plan."""
    script = """
        jq --arg plan "$1" '{
            uris: [.repos[] | select(.id == "s3").uri],
            hooks: [.plans[] | select(.id == $plan).hooks[]]
        }' "$BACKREST_CONFIG" """
    config = json.loads(output_of(in_backrest(script, PLAN), f"read the {PLAN} plan"))
    if config["uris"] != [CI_REPOSITORY]:
        sys.exit(f"{SUITE}: the s3 repository is not {CI_REPOSITORY}: this runs on CI's stack only")
    return {
        index: hook["actionCommand"]["command"]
        for index, hook in enumerate(config["hooks"])
        if "CONDITION_SNAPSHOT_START" in hook["conditions"]
    }


def backrest_api(method, request):
    login = r'printf "user = \"%s:%s\"\n" "$BACKREST_AUTH_USER" "$BACKREST_AUTH_PASSWORD"'
    curl = 'curl -sS --fail-with-body -K - -H "Content-Type: application/json" -d "$2"'
    return in_backrest(f'{login} | {curl} "http://localhost:9898/v1.Backrest/$1"', method, json.dumps(request))


def run_plan(hooks):
    """Have Backrest run the plan, and return the id of the snapshot it took."""
    answer = backrest_api("Backup", {"value": PLAN})
    listed = output_of(backrest_api("GetOperations", {"selector": {"planId": PLAN}}), "read Backrest's operations")
    operations = json.loads(listed).get("operations", [])
    # The next scheduled run is listed too, still pending.
    backups = [operation for operation in operations if "operationBackup" in operation and "unixTimeEndMs" in operation]
    if not backups:
        sys.exit(f"{SUITE}: Backrest did not run {PLAN}: {answer.stdout or answer.stderr}")
    backup = max(backups, key=lambda operation: int(operation["id"]))

    # By "plan/<plan>/hook/<index>", the last word of the name.
    statuses = {
        operation["operationRunHook"]["name"].split()[-1]: operation["status"]
        for operation in operations
        if "operationRunHook" in operation and operation["flowId"] == backup["flowId"]
    }
    for index, command in hooks.items():
        status = statuses.get(f"plan/{PLAN}/hook/{index}", "never ran")
        output = ""
        if status == "STATUS_ERROR":
            # What it printed the first time is behind a streaming API.
            again = in_backrest(command)
            output = f"; run again, it printed: {(again.stdout + again.stderr).strip()[-1000:]}"
        check(status == "STATUS_SUCCESS", f"the hook `{command}` succeeds: {status}{output}")
    complete = backup["status"] == "STATUS_SUCCESS"
    check(complete, f"the snapshot is complete: {backup['status']} {backup.get('displayMessage', '')}")
    if not backup.get("snapshotId"):
        sys.exit(f"{SUITE}: Backrest took no snapshot")
    return backup["snapshotId"]


def restore(snapshot):
    script = """
        RESTIC_PASSWORD="$(jq -r '.repos[] | select(.id == "s3").password' "$BACKREST_CONFIG")"
        export RESTIC_PASSWORD
        # Backrest applies the retention right after a backup, with the repository locked.
        restic -r "$1" --retry-lock 2m restore "$2" --target "$3" --verify --quiet"""
    output_of(in_backrest(script, CI_REPOSITORY, snapshot, RESTORED), "restore the snapshot")


def check_settings():
    """What a new install could only generate with other values. diff -q names the files
    that differ, never their contents: they hold the stack's credentials."""
    for live, restored in (
        ("/pi-web-src/.env", "pi-web-env/.env"),
        ("/pi-web-src/config", "pi-web-env/config"),
        ("/userdata/openclaw-data", "openclaw-data"),
    ):
        result = in_backrest('diff -rq "$1" "$2"', live, f"{RESTORED}/userdata/{restored}")
        found = (result.stdout + result.stderr).strip()[:1000]
        check(result.returncode == 0, f"the snapshot's {restored} is the live one: {found}")


def start_new_cluster():
    """What `docker compose up -d postgres` makes on an empty data directory."""
    repos = pilib.resolve_data_location_path() / "backrest" / "repos"
    roles = repos / RESTORED.removeprefix("/repos/") / "userdata" / "postgres-roles"
    os.environ["POSTGRES_PASSWORD"] = pilib.get_env_value("PASSWORD")
    started = docker(
        "run", "-d", "--name", NEW_CLUSTER, "--network", "immich", "-e", "POSTGRES_PASSWORD",
        "--tmpfs", "/var/lib/postgresql",
        "-v", f"{ROOT}/config/postgres/init-databases.sh:/docker-entrypoint-initdb.d/01-init-databases.sh:ro",
        "-v", f"{roles}:/run/secrets/postgres:ro",
        "-v", f"{repos}:/repos:ro",
        pilib.docker_inspect(POSTGRES, "{{.Image}}"),
    )  # fmt: skip
    output_of(started, "start a new cluster")
    # Over TCP: the server that runs the init script listens on its socket alone.
    if not wait_until(lambda: docker("exec", NEW_CLUSTER, "pg_isready", "-qh", "127.0.0.1").returncode == 0, 90):
        print_logs(NEW_CLUSTER)
        sys.exit(f"{SUITE}: the new cluster did not start")


def query(container, database, sql):
    result = docker("exec", container, "psql", "-qAt", "-U", "postgres", "-d", database, "-c", sql)
    return output_of(result, f"query {database} in {container}").splitlines()


def tables(container, database):
    listing = """
        SELECT schemaname, tablename FROM pg_tables
        WHERE schemaname NOT IN ('pg_catalog', 'information_schema') ORDER BY 1, 2"""
    return query(container, database, listing)


OBJECT = ("-- Name: ", "-- Data for Name: ")


def contents(dump):
    """A dump's objects, rows and sequence values. Not the definitions: Postgres
    rewords some as it replays them, and psql stopped on none. Nor the order of
    a table's rows, which a replay can store differently."""
    rows = None
    for line in dump.split("\n"):
        if rows is not None:
            if line == "\\.":
                yield from (*sorted(rows), line)
                rows = None
            else:
                rows.append(line)
        elif line.startswith((*OBJECT, "SELECT pg_catalog.setval(")):
            yield line
        elif line.startswith("COPY ") and line.endswith(" FROM stdin;"):
            yield line
            rows = []


def first_difference(dump, other):
    """The object two dumps first differ on, or None. Not the line, which can be a row."""
    section = None
    for lines in zip_longest(contents(dump), contents(other), fillvalue=""):
        section = next((line.removeprefix("-- ") for line in lines if line.startswith(OBJECT)), section)
        if lines[0] != lines[1]:
            return section
    return None


def check_dump(database):
    """Replay the database's newest dump, then dump the result as its own role."""
    newest = 'find "$1" -name "$2-sqlbkp_*.bak" | sort | tail -n 1'
    dump = output_of(in_backrest(newest, RESTORED, database), f"look for a dump of {database}").strip()
    check(dump, f"the snapshot has a dump of {database}")
    if not dump:
        return
    psql = ("psql", "-q", "-v", "ON_ERROR_STOP=1", "-U", "postgres", "-d", database, "-f", dump)
    replayed = docker("exec", NEW_CLUSTER, *psql)
    check(replayed.returncode == 0, f"the dump of {database} replays: {replayed.stderr.strip()[-500:]}")
    if replayed.returncode != 0:
        return
    check(tables(NEW_CLUSTER, database) == tables(POSTGRES, database), f"{database} is restored with every table")

    # With db-backup.sh's pg_dump and login, so any difference is the restore's.
    script = """
        PGPASSWORD="$DB_PASSWORD"
        [ ! -f "/userdata/postgres-roles/$2" ] || PGPASSWORD="$(cat "/userdata/postgres-roles/$2")"
        export PGPASSWORD
        pg_dump -h "$1" -U "$2" -d "$2" """
    again = in_backrest(script, NEW_CLUSTER, database)
    check(again.returncode == 0, f"the {database} role reads what was restored: {again.stderr.strip()[-500:]}")
    if again.returncode == 0:
        original = output_of(in_backrest('cat "$1"', dump), f"read the dump of {database}")
        difference = first_difference(original, again.stdout)
        check(difference is None, f"{database} has the objects and rows of its dump, up to {difference}")


def check_postgres():
    listing = "SELECT datname FROM pg_database WHERE NOT datistemplate AND datname <> 'postgres'"
    databases = query(POSTGRES, "postgres", listing)
    try:
        start_new_cluster()
        for database in databases:
            check_dump(database)
    finally:
        docker("rm", "-fv", NEW_CLUSTER)


def check_sqlite():
    """Every SQLite file in the snapshot, so none the plan excludes, is a copy or has one,
    and `--put-back` replaces it with that copy. Pi-hole's lists are a dump instead."""
    script = (ROOT / "scripts/sqlite-backup.sh").read_text(encoding="utf-8")
    entries = re.findall(r"^([\w-]+):(/userdata/\S+)$", script, re.MULTILINE)

    def copy_of(database):
        for name, path in entries:
            if database == path:
                return f"{SQLITE_COPIES}{name}.db"
            if path.endswith("/") and database.startswith(path):
                return f"{SQLITE_COPIES}{name}/{database.removeprefix(path)}"
        return None

    find = """
        find "$1" -type f -size +0 -exec sh -c '
            for file; do
                IFS= read -rn 15 magic < "$file"
                [ "$magic" != "SQLite format 3" ] || printf "%s\\n" "$file"
            done' sh {} +"""
    files = output_of(in_backrest(find, RESTORED), "look for SQLite files").splitlines()
    copies = {path for path in files if path.startswith(SQLITE_COPIES)}
    check(copies, "the snapshot has copies of the SQLite databases")

    copy_for = {path: copy_of(path.removeprefix(RESTORED)) for path in sorted(set(files) - copies)}
    for path, copy in copy_for.items():
        check(copy in copies, f"{path} has a copy")
    for copy in sorted(copies):
        result = in_backrest('sqlite3 "$1" "PRAGMA integrity_check"', copy)
        check(result.stdout.strip() == "ok", f"{copy} is sound: {(result.stdout + result.stderr).strip()[:500]}")

    result = in_backrest('sh /hooks/sqlite-backup.sh --put-back "$1"', RESTORED)
    check(result.returncode == 0, f"the copies are put back: {(result.stdout + result.stderr).strip()[:500]}")
    for path, copy in copy_for.items():
        if copy in copies:
            same = in_backrest('cmp "$1" "$2"', copy, path).returncode == 0
            check(same, f"{path} is its copy once they are put back")

    # Twice: the second time, as in a restore, the tables are there.
    replay = """
        for _ in 1 2; do sqlite3 -bail /tmp/gravity.db < "$1"; done
        sqlite3 /tmp/gravity.db 'SELECT count(*) FROM adlist'"""
    result = in_backrest(replay, f"{SQLITE_COPIES}pihole-gravity-config.sql")
    check(result.returncode == 0 and result.stdout.strip() not in ("", "0"),
          f"Pi-hole's lists replace those in place: {(result.stdout + result.stderr).strip()[:500]}")  # fmt: skip


def main():
    snapshot = run_plan(plan_hooks())
    restore(snapshot)
    check_settings()
    check_postgres()
    check_sqlite()
    finish()


if __name__ == "__main__":
    main()
