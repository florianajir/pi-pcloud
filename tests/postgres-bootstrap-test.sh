#!/bin/sh
# Tests for scripts/postgres-bootstrap.sh's repairs of the databases listed in
# SUPERUSER_EXTENSIONS (config/postgres/init-databases.sh): a role created late
# gets its extensions from the superuser, a superuser role is demoted, and the
# extensions follow the image. A stub `docker` plays the cluster: it answers
# each query from the variables below and records every statement it is sent,
# so no container is touched. Run with `make test`.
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

# EXISTING: the roles with a database; ROLSUPER: the answer about the role;
# OUTDATED: outdated extensions before the first update pass, none after.
cat >"$WORK/bin/docker" <<'STUB'
#!/bin/sh
[ "$1" = ps ] && { echo pi-postgres; exit 0; }
database=""
query=""
while [ "$#" -gt 0 ]; do
    case "$1" in
        -d) database="$2"; shift ;;
        -c) query="$2"; shift ;;
    esac
    shift
done
if [ -z "$query" ]; then
    sed "s/^/$database: /" >>"$WORK/statements"
    [ -f "$WORK/updated" ] || : >"$WORK/updated"
    exit 0
fi
case "$query" in
    *INTERSECT*) printf '%s\n' $EXISTING ;;
    *rolsuper*) printf '%s\n' "$ROLSUPER" ;;
    *"FROM pg_database WHERE"*) echo 1 ;;
    *"count(*)"*) if [ -f "$WORK/updated" ]; then echo 0; else echo "$OUTDATED"; fi ;;
    *rolpassword*) echo f ;;
    *) printf '%s: %s\n' "$database" "$query" >>"$WORK/statements" ;;
esac
STUB
chmod +x "$WORK/bin/docker"
PATH="$WORK/bin:$PATH"
export PATH

services="$(sed -n 's/^SERVICES="\([^"]*\)".*/\1/p' "$REPO_DIR/config/postgres/init-databases.sh")"

# Usage: bootstrap <existing roles> <rolsuper> <outdated>
bootstrap() {
    rm -f "$WORK/statements" "$WORK/updated"
    : >"$WORK/statements"
    EXISTING="$1" ROLSUPER="$2" OUTDATED="$3" /bin/sh "$WORK/scripts/postgres-bootstrap.sh" 2>"$WORK/log"
    statements="$(cat "$WORK/statements")"
}

bootstrap "$services" f 0
ok "a cluster in shape is sent no statement" "$statements" ""

bootstrap "$services" t 0
ok "a superuser immich role is demoted" "$statements" 'postgres: ALTER ROLE "immich" WITH NOSUPERUSER;'

bootstrap "$services" f 2
contains "outdated immich extensions are updated as postgres" "$statements" \
    "immich: SELECT format('ALTER EXTENSION %I UPDATE', name)"
contains "  and reported" "$(cat "$WORK/log")" "immich extensions updated in 1 pass(es)"

bootstrap "$(printf '%s\n' $services | grep -vx immich)" f 0
contains "a missing immich role is created" "$statements" 'CREATE USER "immich"'
contains "  with its extensions, created by the superuser" "$statements" \
    "immich: CREATE EXTENSION IF NOT EXISTS vchord CASCADE;
immich: CREATE EXTENSION IF NOT EXISTS earthdistance CASCADE;"
lacks "  and no other database gets one" "$statements" "freshrss: CREATE EXTENSION"

finish
