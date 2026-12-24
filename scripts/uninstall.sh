#!/bin/sh
# `make uninstall`: remove the stack, its state and everything it installed on
# the host, after an explicit "yes". What people entered in the services goes
# with the databases and the volumes; .env, the media libraries and the rest of
# DATA_LOCATION are kept.
#
# Host-only, never mounted into a container, so sourcing lib.sh is fine here.

set -eu

# Derived from this file's location, never inherited: an exported PROJECT_DIR
# or ENV_FILE would point every removal below at another tree.
unset PROJECT_DIR ENV_FILE

# shellcheck source=scripts/lib.sh disable=SC1091
. "$(dirname "$0")/lib.sh"

[ "$#" -eq 0 ] || die "takes no arguments (got: $*)"

# What the services keep under DATA_LOCATION, split by who filled it: the stack
# wrote the state and goes with it, a person filled the media libraries. Of the
# assistant's directory, only the credentials and the markers of accounts that
# go: kept, its hooks would take those accounts for created. The rest is about
# people.
STATE_PATHS='nextcloud-config nextcloud-themes n8n lldap authelia-config
openclaw/secrets openclaw/forgejo-provisioned'
# A chat disabled before the uninstall keeps its volume, and with it the
# assistant's account and the family room.
if service_enabled tuwunel,openclaw; then
    STATE_PATHS="$STATE_PATHS openclaw/matrix-account openclaw/family-room.json"
fi
MEDIA_DIRS='nextcloud immich comics manga download'
# The two API keys only open the Headscale whose volume goes: kept, they would
# stop the next install from minting its own.
GENERATED_CONFIGS='headplane/config.yaml headplane/headscale_api_key
homepage/secrets/headscale_api_key headscale/config.yaml
headscale/policy.hujson ntfy/ntfy.env beszel-agent/agent.env'

# Refuses a root that resolves to nothing or to "/", rather than letting
# `rm -rf "$root"/x` expand into `rm -rf /x`.
removable_root() {
    case "$1" in
        "" | "/") return 1 ;;
    esac
    printf '%s' "$1"
}

# The bind mounts follow DATA_LOCATION, as compose's ${DATA_LOCATION:-./data}
# does: a fixed ./data would leave every one of them behind on a moved data
# root while the Postgres cluster, which follows it too, is gone.
DATA_ROOT="$(removable_root "$(resolve_data_location_path)")" || DATA_ROOT=""

# Another disk when POSTGRES_DATA_LOCATION names one. Resolved through lib.sh so
# this cannot drift from what compose/compose-core.yaml mounts.
POSTGRES_ROOT="$(removable_root "$(resolve_postgres_data_location_path)")" || POSTGRES_ROOT=""

# The warning comes last, against the question: a terminal scrolls the rest away.
confirm() {
    local databases="" root="${DATA_ROOT:-<DATA_LOCATION>}" cluster=""
    databases="$(postgres_backed_services)"
    [ -n "$databases" ] || die "could not read SERVICES from config/postgres/init-databases.sh"
    cluster="$root/postgres*"
    [ "$POSTGRES_ROOT" = "$DATA_ROOT" ] ||
        cluster="$cluster and ${POSTGRES_ROOT:-<POSTGRES_DATA_LOCATION>}/postgres*"
    echo "🗑️  Uninstalling pi-pcloud..."
    echo
    echo "This removes:"
    echo "   - The containers, the Docker volumes of the enabled services, and every"
    echo "     volume Backrest backs up, even one whose service is disabled"
    echo "   - The Postgres cluster, $cluster, with every database:"
    echo "     $databases"
    echo "   - In $root, with any database dump in them:" $STATE_PATHS
    echo "   - In ./config:" $GENERATED_CONFIGS
    echo "   - On the host: the systemd units, sysctl and journald drop-ins, swap and kernel"
    echo "     settings, /etc/hosts record and pi-pcloud command"
    echo "Kept: .env, the media libraries ($MEDIA_DIRS) and the rest of $root."
    echo
    echo "⚠️  WARNING: the password vault, the chat and other data people entered go for"
    echo "   good: accounts, calendars, contacts, photo albums, the documents' index and"
    echo "   tags, feeds, issues, AI conversations, the assistant's memory, n8n's"
    echo "   workflows and files, Kavita's reading progress."
    echo "   To keep any of it, export it or back it up first: docs/BACKUP.md, \"Before an"
    echo "   uninstall\". Without S3 credentials, the nightly backup holds .env alone."
    echo
    confirm_or_abort "Are you sure?"
    echo
}

# POSTGRES_DATA_LOCATION can put the cluster on another disk entirely, which
# the data root glob misses - and a surviving PGDATA is exactly the failure
# remove_state describes.
remove_postgres_cluster() {
    if [ -z "$POSTGRES_ROOT" ]; then
        echo "  ⚠ could not resolve the Postgres data root; remove the cluster by hand"
        return 0
    fi
    echo "  · Postgres cluster at $POSTGRES_ROOT"
    $SUDO rm -rf "$POSTGRES_ROOT"/postgres*
}

# postgres* and not postgres: from 18 the cluster directory carries the major
# (data/postgres18), so the bare name leaves the whole cluster behind. A
# reinstall then finds a non-empty PGDATA, never runs init-databases.sh, and
# every service fails to authenticate against roles still holding the old
# PASSWORD. The glob also takes any leftover pg-major-upgrade.sh dump directory.
remove_state() {
    local path="" file=""
    echo "🐳 Removing containers and volumes..."
    docker compose down -v --remove-orphans 2>/dev/null ||
        echo "  ⚠ docker compose down failed; check \`docker volume ls\` for what is left"
    echo "🧹 Removing the services' state..."
    if [ -n "$DATA_ROOT" ]; then
        for path in $STATE_PATHS; do
            $SUDO rm -rf "$DATA_ROOT/$path"
        done
        $SUDO rm -rf "$DATA_ROOT"/postgres*
    else
        echo "  ⚠ could not resolve the data root; remove the services' state by hand"
    fi
    remove_postgres_cluster
    echo "🧹 Removing generated config files..."
    for file in $GENERATED_CONFIGS; do
        rm -f "$PROJECT_DIR/config/$file"
    done
}

# Found by the files db-backup.sh and sqlite-backup.sh write: the directories
# exist even when nothing was ever dumped, and root owns them.
kept_dump_dirs() {
    [ -n "$DATA_ROOT" ] || return 0
    $SUDO find -H "$DATA_ROOT" -mindepth 3 -maxdepth 3 -type f \
        \( -path '*/backups/*-sqlbkp_*.bak' -o -path '*/backrest/sqlite/*' \) \
        -printf '%h\n' 2>/dev/null | sort -u
}

report_kept() {
    local dir="" dumps=""
    echo "ℹ️  Media libraries kept - delete them by hand if you no longer want them:"
    for dir in $MEDIA_DIRS; do
        echo "   - ${DATA_ROOT:-<DATA_LOCATION>}/$dir"
    done
    dumps="$(kept_dump_dirs)"
    [ -n "$dumps" ] || return 0
    echo "ℹ️  Database dumps kept, as old as the last backup:"
    printf '%s\n' "$dumps" | sed 's/^/   - /'
}

confirm
cd "$PROJECT_DIR"
# Best-effort past the confirmation: a step that fails must not leave the rest
# behind. The host integration goes first, so the stack and its timers are
# stopped before their data disappears.
set +e
run_script install-system.sh --remove
remove_state
echo "✅ Uninstall complete"
echo
report_kept
echo "ℹ️  Note: .env file preserved. Remove manually if needed."
