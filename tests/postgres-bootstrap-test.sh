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

# EXISTING: the databases their role owns; ROLSUPER and HAS_PASSWORD: the answers
# about the immich role and the superuser; EXTENSIONS: the statements the immich
# database's extensions need; REFUSE: refuse what contains it; STOPPED: no container.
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
    *"SELECT rolsuper"*) printf '%s\n' "$ROLSUPER" ;;
    *pg_available_extensions*) [ -z "$EXTENSIONS" ] || printf '%s\n' "$EXTENSIONS" ;;
    *"SELECT rolpassword"*) printf '%s\n' "$HAS_PASSWORD" ;;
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
    EXISTING="$services" ROLSUPER=f HAS_PASSWORD=f EXTENSIONS="" REFUSE="" STOPPED=""
}
in_shape
export EXISTING ROLSUPER HAS_PASSWORD EXTENSIONS REFUSE STOPPED

# Sets $status, $statements and $log, and puts the cluster back in shape.
bootstrap() {
    : >"$WORK/statements"
    status=0
    /bin/sh "$WORK/scripts/postgres-bootstrap.sh" </dev/null 2>"$WORK/log" || status=$?
    statements="$(cat "$WORK/statements")"
    log="$(cat "$WORK/log")"
    in_shape
}

bootstrap
ok "a cluster in shape is sent no statement" "$statements" ""
ok "  and passes" "$status" 0
ok "  without a line in the log" "$log" ""

STOPPED=yes REFUSE="SELECT"
bootstrap
ok "a Postgres that does not run is left alone" "$status" 0

ROLSUPER=t
bootstrap
ok "a superuser immich role is demoted" "$statements" 'postgres: ALTER ROLE "immich" WITH NOSUPERUSER;'
ok "  and the hook passes" "$status" 0

HAS_PASSWORD=t
bootstrap
ok "the superuser's password is removed" "$statements" 'postgres: ALTER ROLE postgres WITH PASSWORD NULL;'
ok "  and the hook passes" "$status" 0

EXTENSIONS="ALTER EXTENSION vector UPDATE
ALTER EXTENSION vchord UPDATE
CREATE EXTENSION IF NOT EXISTS earthdistance CASCADE"
bootstrap
ok "the immich extensions are updated and created as postgres, in order" "$statements" \
    "immich: ALTER EXTENSION vector UPDATE
immich: ALTER EXTENSION vchord UPDATE
immich: CREATE EXTENSION IF NOT EXISTS earthdistance CASCADE"
contains "  and reported" "$log" "immich database: ALTER EXTENSION vchord UPDATE"
ok "  and the hook passes" "$status" 0

EXISTING="$(without freshrss)"
bootstrap
contains "a missing role is created" "$statements" "PASSWORD %L', 'freshrss'"
lacks "  and no other" "$statements" "PASSWORD %L', 'immich'"
ok "  and the hook passes" "$status" 0

# --- What is refused fails the hook, once the other steps have run ------------

ROLSUPER=t HAS_PASSWORD=t REFUSE="SELECT datname"
bootstrap
ok "a cluster whose roles cannot be listed fails the hook" "$status" 1
contains "  and the log says so" "$log" "ERROR: could not list the roles and databases"

EXISTING="$(without freshrss | grep -vx forgejo)" ROLSUPER=t REFUSE="PASSWORD %L', 'freshrss'"
bootstrap
ok "a role that cannot be created fails the hook" "$status" 1
contains "  and is named" "$log" "ERROR: could not create the freshrss role and database"
contains "  after the other roles" "$statements" "PASSWORD %L', 'forgejo'"
contains "  and the other steps" "$statements" "NOSUPERUSER"

EXISTING="$(without digarr)"
bootstrap
ok "a role without its password file fails the hook" "$status" 1
contains "  and is named" "$log" "ERROR: no password to create the digarr role with"
lacks "  rather than created with PASSWORD" "$statements" "PASSWORD %L', 'digarr'"

HAS_PASSWORD=t REFUSE="SELECT rolsuper"
bootstrap
ok "a role whose attributes cannot be read fails the hook" "$status" 1
contains "  after the other steps" "$statements" "PASSWORD NULL"

ROLSUPER=t HAS_PASSWORD=t REFUSE=NOSUPERUSER
bootstrap
ok "a role that stays superuser fails the hook" "$status" 1
contains "  and is named" "$log" "ERROR: could not revoke SUPERUSER from the immich role"
contains "  after the other steps" "$statements" "PASSWORD NULL"

HAS_PASSWORD=t REFUSE=pg_available_extensions
bootstrap
ok "extensions that cannot be read fail the hook" "$status" 1
contains "  after the other steps" "$statements" "PASSWORD NULL"

HAS_PASSWORD=t REFUSE="EXTENSION vector" EXTENSIONS="ALTER EXTENSION vector UPDATE
CREATE EXTENSION IF NOT EXISTS earthdistance CASCADE"
bootstrap
ok "an extension that cannot be updated fails the hook" "$status" 1
contains "  and is named" "$log" "ERROR: the immich database refused: ALTER EXTENSION vector UPDATE"
contains "  after the other extensions" "$statements" "EXTENSION IF NOT EXISTS earthdistance"
contains "  and the other steps" "$statements" "PASSWORD NULL"

HAS_PASSWORD=t REFUSE="PASSWORD NULL"
bootstrap
ok "a superuser that keeps its password fails the hook" "$status" 1

finish
