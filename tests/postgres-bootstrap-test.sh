#!/bin/sh
# Tests for scripts/postgres-bootstrap.sh: a role created late, a superuser role
# demoted, the extensions of the databases listed in SUPERUSER_EXTENSIONS
# (config/postgres/init-databases.sh), and the exit status when one of those is
# refused. A stub `docker` plays the cluster: it answers each query from the
# variables below and records every statement it is sent, so no container is
# touched. Run with `make test`.
set -eu

TESTS_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_DIR="$(dirname "$TESTS_DIR")"
WORK="$(mktemp -d)"
export WORK
trap 'rm -rf "$WORK"' EXIT

# shellcheck source=tests/testlib.sh
. "$(dirname "$0")/testlib.sh"

mkdir -p "$WORK/scripts" "$WORK/config/postgres" "$WORK/bin"
cp "$REPO_DIR/scripts/postgres-bootstrap.sh" "$REPO_DIR/scripts/lib.sh" "$WORK/scripts/"
cp "$REPO_DIR/config/postgres/init-databases.sh" "$WORK/config/postgres/"
printf 'PASSWORD=stub-password\nDATA_LOCATION=%s/data\n' "$WORK" >"$WORK/.env"

# EXISTING: the databases their role owns; NOSUPERUSER, EXTENSIONS and NO_PASSWORD:
# the statements the immich role, its database's extensions and the superuser
# need; REFUSE: refuse what contains it; STOPPED: no container.
cat >"$WORK/bin/docker" <<'STUB'
#!/bin/sh
[ "$1" = ps ] && { [ -n "$STOPPED" ] || echo pi-postgres; exit 0; }
database=""
query=""
while [ "$#" -gt 0 ]; do
    case "$1" in
        -d) database="$2"; shift ;;
        -c) query="$query$2"; shift ;;
    esac
    shift
done
# `docker exec -i` takes its caller's stdin, whether psql reads it or not.
input="$(cat)"
sent="${query:-$input}"
if [ -n "$REFUSE" ]; then
    case "$sent" in
        *"$REFUSE"*) echo "ERROR:  refused by the stub" >&2; exit 3 ;;
    esac
fi
case "$query" in
    *datdba*) printf '%s\n' $EXISTING ;;
    *"FROM pg_roles"*) printf '%s\n' "$NOSUPERUSER" ;;
    *"FROM pg_extension"*) printf '%s\n' "$EXTENSIONS" ;;
    *"FROM pg_authid"*) printf '%s\n' "$NO_PASSWORD" ;;
    *) printf '%s\n' "$sent" | sed "s/^/$database: /" >>"$WORK/statements" ;;
esac
STUB
chmod +x "$WORK/bin/docker"
PATH="$WORK/bin:$PATH"
export PATH

services="$(sed -n 's/^SERVICES="\([^"]*\)".*/\1/p' "$REPO_DIR/config/postgres/init-databases.sh")"

# Usage: without <service>: every service but this one
without() {
    printf '%s\n' $services | grep -vx "$1"
}

# A cluster in shape. Set one of these before `bootstrap` to break it.
in_shape() {
    EXISTING="$services" NOSUPERUSER="" EXTENSIONS="" NO_PASSWORD="" REFUSE="" STOPPED=""
}
in_shape
export EXISTING NOSUPERUSER EXTENSIONS NO_PASSWORD REFUSE STOPPED

# Sets $status, $statements and $log, and puts the cluster back in shape.
bootstrap() {
    : >"$WORK/statements"
    status=0
    /bin/sh "$WORK/scripts/postgres-bootstrap.sh" </dev/null 2>"$WORK/log" || status=$?
    statements="$(cat "$WORK/statements")"
    log="$(cat "$WORK/log")"
    in_shape
}

# Usage: passes <description>
passes() {
    bootstrap
    ok "$1: the hook passes" "$status" 0
}

# Usage: fails <description> <what the error names>
fails() {
    bootstrap
    ok "$1: the hook fails" "$status" 1
    contains "  with an error that names it" "$log" "ERROR: $2"
}

passes "a cluster in shape"
ok "  without sending a statement" "$statements" ""
ok "  nor logging a line" "$log" ""

STOPPED=yes REFUSE="SELECT"
passes "a Postgres that does not run"

NOSUPERUSER='ALTER ROLE immich NOSUPERUSER'
passes "a superuser immich role"
ok "  is demoted" "$statements" "postgres: ALTER ROLE immich NOSUPERUSER"
contains "  and reported" "$log" "postgres database: ALTER ROLE immich NOSUPERUSER"

NO_PASSWORD='ALTER ROLE postgres PASSWORD NULL'
passes "a superuser with a password"
ok "  loses it" "$statements" "postgres: ALTER ROLE postgres PASSWORD NULL"

EXTENSIONS="ALTER EXTENSION vector UPDATE
ALTER EXTENSION vchord UPDATE
CREATE EXTENSION IF NOT EXISTS earthdistance CASCADE"
passes "outdated and missing immich extensions"
ok "  are updated and created there as postgres, in order" "$statements" \
    "immich: ALTER EXTENSION vector UPDATE
immich: ALTER EXTENSION vchord UPDATE
immich: CREATE EXTENSION IF NOT EXISTS earthdistance CASCADE"

EXISTING="$(without freshrss)"
passes "a missing role"
contains "  is created" "$statements" "PASSWORD %L', 'freshrss'"
lacks "  and no other" "$statements" "PASSWORD %L', 'immich'"

NO_PASSWORD='ALTER ROLE postgres PASSWORD NULL' REFUSE=datdba
fails "roles that cannot be listed" "could not list the roles and databases"
ok "  before any other step" "$statements" ""

# --- Every other refusal leaves the steps after it to run ---------------------

# Usage: fails_at_the_end <description> <what the error names>
fails_at_the_end() {
    NO_PASSWORD='ALTER ROLE postgres PASSWORD NULL'
    fails "$1" "$2"
    contains "  once the last step has run" "$statements" "ALTER ROLE postgres PASSWORD NULL"
}

EXISTING="$(without freshrss | grep -vx forgejo)" REFUSE="PASSWORD %L', 'freshrss'"
fails_at_the_end "a role that is refused" "could not create the freshrss role and database"
contains "  and the other roles are created" "$statements" "PASSWORD %L', 'forgejo'"

EXISTING="$(without digarr)"
fails_at_the_end "a role without its password file" "no password to create the digarr role with"
lacks "  rather than created with PASSWORD" "$statements" "PASSWORD %L', 'digarr'"

REFUSE="FROM pg_roles"
fails_at_the_end "attributes that cannot be read" "could not read what to repair in the postgres database"

NOSUPERUSER='ALTER ROLE immich NOSUPERUSER' REFUSE="immich NOSUPERUSER"
fails_at_the_end "a role that stays superuser" "the postgres database refused: ALTER ROLE immich NOSUPERUSER"

REFUSE="FROM pg_extension"
fails_at_the_end "extensions that cannot be read" "could not read what to repair in the immich database"

REFUSE="EXTENSION vector" EXTENSIONS="ALTER EXTENSION vector UPDATE
CREATE EXTENSION IF NOT EXISTS earthdistance CASCADE"
fails_at_the_end "an extension that cannot be updated" "the immich database refused: ALTER EXTENSION vector UPDATE"
contains "  and the other extensions are handled" "$statements" "IF NOT EXISTS earthdistance"

NO_PASSWORD='ALTER ROLE postgres PASSWORD NULL' REFUSE="postgres PASSWORD NULL"
fails "a superuser that keeps its password" "the postgres database refused: ALTER ROLE postgres PASSWORD NULL"

finish
