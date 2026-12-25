#!/bin/sh
# Tests for scripts/install-system.sh, which puts the stack's files on the host
# and takes them back out (--remove), and for scripts/uninstall.sh, which wraps
# that removal with the data's.
#
# Both run against a throwaway checkout with a `sudo` stub that records each
# privileged command and runs none of them but `find`, which only reads here, so
# no file outside $WORK is written or deleted. What a command *would* install or
# remove is computed by the stub, which is what lets the removal be checked
# against the install: anything put on the host must come back off it. Run with
# `make test`.
set -eu

# Under root lib.sh leaves SUDO empty, so every privileged command - an rm
# under /etc included - would run for real instead of reaching the stub.
if [ "$(id -u)" = "0" ]; then
    echo "install-system-test.sh: skipped as root (the sudo stub cannot intercept)"
    exit 0
fi

TESTS_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_DIR="$(dirname "$TESTS_DIR")"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

# shellcheck source=tests/testlib.sh
. "$(dirname "$0")/testlib.sh"

CALLS="$WORK/calls"
INSTALLED="$WORK/installed"
REMOVED="$WORK/removed"
HOSTS_OUT="$WORK/hosts"
UNITS_OUT="$WORK/units"
export CALLS INSTALLED REMOVED HOSTS_OUT UNITS_OUT

# --- stubs ----------------------------------------------------------------------

mkdir -p "$WORK/bin" "$UNITS_OUT"

# Records the command and, for one that writes or deletes a host path, which
# path: the destination of a cp/install/ln (a directory destination gets the
# source's name, as cp would), every operand of an rm. Runs only a find.
cat >"$WORK/bin/sudo" <<'STUB'
#!/bin/sh
echo "sudo $*" >>"$CALLS"
if [ -n "${FAIL_SUDO:-}" ]; then
    case "$*" in *"$FAIL_SUDO"*) exit 1 ;; esac
fi
case "$1" in
    cp | install | ln)
        eval "src=\${$(($# - 1))}"
        eval "dst=\${$#}"
        case "$dst" in */) dst="$dst$(basename "$src")" ;; esac
        echo "$dst" >>"$INSTALLED"
        [ "$1" != install ] || cp "$src" "$UNITS_OUT/$(basename "$dst")"
        ;;
    rm)
        shift
        for arg in "$@"; do
            case "$arg" in -*) ;; *) echo "$arg" >>"$REMOVED" ;; esac
        done
        ;;
    tee) cat >>"$HOSTS_OUT" ;;
    find) "$@" ;;
esac
exit 0
STUB

cat >"$WORK/bin/docker" <<'STUB'
#!/bin/sh
echo "docker $*" >>"$CALLS"
STUB

chmod +x "$WORK/bin/"*
PATH="$WORK/bin:$PATH"
export PATH

# --- a checkout ------------------------------------------------------------------

APP="$WORK/app"
mkdir -p "$APP/scripts" "$APP/config/postgres"
cp "$REPO_DIR/scripts/install-system.sh" "$REPO_DIR/scripts/uninstall.sh" \
    "$REPO_DIR/scripts/lib.sh" "$APP/scripts/"
cp -R "$REPO_DIR/config/systemd" "$REPO_DIR/config/sysctl.d" "$REPO_DIR/config/journald" \
    "$REPO_DIR/config/completion" "$REPO_DIR/config/modules-load.d" "$APP/config/"
sed 's/^SERVICES="/&newservice /' "$REPO_DIR/config/postgres/init-databases.sh" \
    >"$APP/config/postgres/init-databases.sh"
for stub in configure-swap.sh configure-kernel-params.sh; do
    printf '#!/bin/sh\necho "%s $*" >>"$CALLS"\n' "$stub" >"$APP/scripts/$stub"
done

write_env() {
    printf 'HOST_NAME=example.test\nHOST_LAN_IP=192.0.2.10\nHOST_LAN_PARENT="eth1"\n' >"$APP/.env"
    [ -z "${1:-}" ] || printf 'POSTGRES_DATA_LOCATION=%s\n' "$1" >>"$APP/.env"
}
write_env

reset_records() {
    : >"$CALLS"
    : >"$INSTALLED"
    : >"$REMOVED"
    : >"$HOSTS_OUT"
}

# Sets $out and $rc.
run() {
    rc=0
    out="$(env "$@" 2>&1)" || rc=$?
}

# --- install ---------------------------------------------------------------------

reset_records
run sh "$APP/scripts/install-system.sh"
ok "install succeeds" "$rc" 0
cp "$INSTALLED" "$WORK/installed-by-install"

for unit in "$APP"/config/systemd/system/*.service; do
    name="$(basename "$unit")"
    if [ -f "$UNITS_OUT/$name" ]; then
        rendered="$(cat "$UNITS_OUT/$name")"
        lacks "$name is rendered with no placeholder left" "$rendered" "__"
    else
        ok "$name is installed" no yes
    fi
done
for timer in "$APP"/config/systemd/system/*.timer; do
    contains "$(basename "$timer") is installed" "$(cat "$INSTALLED")" \
        "/etc/systemd/system/$(basename "$timer")"
done

stack_unit="$(cat "$UNITS_OUT/pi-pcloud.service")"
contains "the stack unit runs from this checkout" "$stack_unit" "ExecStart=/bin/sh $APP/scripts/stack-up.sh"
contains "  with HOST_LAN_PARENT unquoted" "$stack_unit" "ethtool -K eth1 "

ok "the /etc/hosts block names headscale" "$(cat "$HOSTS_OUT")" "$(printf '%s\n%s\theadscale.%s\n%s' \
    '# pi-pcloud local overrides' 192.0.2.10 example.test '# end pi-pcloud local overrides')"
contains "the command links into the checkout" "$(cat "$CALLS")" \
    "sudo ln -sfn $APP/scripts/pi-pcloud /usr/local/bin/pi-pcloud"
contains "swap is sized" "$(cat "$CALLS")" "configure-swap.sh "
contains "the journald drop-in is installed" "$(cat "$INSTALLED")" \
    "/etc/systemd/journald.conf.d/pi-pcloud.conf"
contains "the kernel modules are listed for the next boot" "$(cat "$INSTALLED")" \
    "/etc/modules-load.d/pi-pcloud.conf"
contains "  and loaded now" "$(cat "$CALLS")" \
    "modprobe -a iptable_filter iptable_nat ip6table_filter ip6table_nat"
contains "the timers start now, not at the next boot" "$(cat "$CALLS")" "systemctl enable --now nextcloud-cron.timer"

reset_records
run FAIL_SUDO=modprobe sh "$APP/scripts/install-system.sh"
ok "a kernel without one of the modules does not stop the install" "$rc" 0
contains "  which says so" "$out" "not all loaded"

# --- remove -----------------------------------------------------------------------

reset_records
run sh "$APP/scripts/install-system.sh" --remove
ok "remove succeeds" "$rc" 0
missing=""
while read -r path; do
    grep -qxF "$path" "$REMOVED" || missing="$missing $path"
done <"$WORK/installed-by-install"
ok "everything install put on the host, remove takes off" "$missing" ""
contains "the stack and its timers are stopped" "$(cat "$CALLS")" "systemctl stop nextcloud-cron.timer"
contains "the /etc/hosts block is dropped" "$(cat "$CALLS")" \
    "sudo sed -i /# pi-pcloud local overrides/,/# end pi-pcloud local overrides/d /etc/hosts"
contains "the swap config is restored" "$(cat "$CALLS")" "configure-swap.sh remove"
contains "the kernel parameters are removed" "$(cat "$CALLS")" "configure-kernel-params.sh remove"

reset_records
run FAIL_SUDO="systemctl stop" sh "$APP/scripts/install-system.sh" --remove
contains "a failing step does not stop the removal" "$(cat "$REMOVED")" "/usr/local/bin/pi-pcloud"

reset_records
run sh "$APP/scripts/install-system.sh" --bogus
[ "$rc" -ne 0 ] && failed=yes || failed=no
ok "an unknown argument is refused" "$failed" yes
ok "  before anything runs" "$(cat "$CALLS")" ""

# --- uninstall: the confirmation ----------------------------------------------------

mkdir -p "$APP/data/nextcloud" "$APP/data/postgres18" "$APP/config/headscale" "$APP/config/ntfy" \
    "$APP/config/headplane" "$APP/config/homepage/secrets"
MEDIA_DIRS='nextcloud immich comics manga download'
: >"$APP/config/headscale/config.yaml"
: >"$APP/config/ntfy/ntfy.env"
: >"$APP/config/headplane/headscale_api_key"
: >"$APP/config/homepage/secrets/headscale_api_key"

# What the stub was asked to delete beyond the checkout's data and the host
# files install put there. lib.sh spells the default data root $APP/./data.
removed_outside() {
    grep -v -E -e "^$APP/(\./)?data/" -e '^/(etc|usr)/' "$REMOVED" || true
}

# The selected services, which the docker stub cannot tell.
SELECTED_SERVICES=kavita
export SELECTED_SERVICES

uninstall() {
    reset_records
    rc=0
    out="$(printf '%s\n' "$1" | env ${2:+PROJECT_DIR="$2"} sh "$APP/scripts/uninstall.sh" 2>&1)" || rc=$?
}

# Whole-line match: data/nextcloud-config contains data/nextcloud.
removed() {
    if grep -qxF "$1" "$REMOVED"; then echo yes; else echo no; fi
}

media_removed() {
    local dir="" list=""
    for dir in $MEDIA_DIRS; do
        [ "$(removed "$1/$dir")" = no ] || list="$list $dir"
    done
    printf '%s' "${list# }"
}

# What goes from the assistant's directory.
assistant_removed() {
    sed -n "s|^$APP/\./data/openclaw/||p" "$REMOVED" | sort | tr '\n' ' '
}

uninstall no
[ "$rc" -ne 0 ] && failed=yes || failed=no
ok "anything but yes aborts" "$failed" yes
contains "  and says so" "$out" "Aborted"
ok "  before anything runs" "$(cat "$CALLS")" ""
ok "  and leaves the generated config" "$([ -f "$APP/config/headscale/config.yaml" ] && echo kept)" kept
contains "the prompt says what people lose" "$out" "the password vault"
contains "  and names each database" "$out" " vaultwarden "
contains "  one just added to SERVICES included" "$out" " newservice "

uninstall YES
contains "the confirmation is exact" "$out" "Aborted"

reset_records
rc=0
out="$(sh "$APP/scripts/uninstall.sh" </dev/null 2>&1)" || rc=$?
contains "no answer at all aborts" "$out" "Aborted"

# --- uninstall: what goes -------------------------------------------------------------

mkdir -p "$APP/data/vaultwarden/backups" "$APP/data/forgejo/backups" "$APP/data/backrest/sqlite"
: >"$APP/data/vaultwarden/backups/vaultwarden-sqlbkp_20260101_040000.bak"
: >"$APP/data/backrest/sqlite/n8n.db"

uninstall yes
ok "yes uninstalls" "$rc" 0
contains "  and says so" "$out" "✅ Uninstall complete"
first_stop="$(grep -n 'systemctl stop' "$CALLS" | head -n1 | cut -d: -f1)"
volumes="$(grep -n 'docker compose down -v' "$CALLS" | head -n1 | cut -d: -f1)"
ok "the stack stops before its volumes go" "$([ "${first_stop:-0}" -gt 0 ] && [ "$first_stop" -lt "${volumes:-0}" ] && echo yes)" yes
ok "the state directories go" "$(removed "$APP/./data/lldap")" yes
ok "  Nextcloud's config.php with them" "$(removed "$APP/./data/nextcloud-config")" yes
ok "  and what signs Headplane's sessions" "$(removed "$APP/./data/headplane-secrets")" yes
contains "  the versioned Postgres cluster too" "$(cat "$REMOVED")" "$APP/./data/postgres18"
ok "  and the assistant's accounts, but not those in the volume of a disabled chat" \
    "$(assistant_removed)" "forgejo-provisioned secrets "
ok "the media libraries stay" "$(media_removed "$APP/./data")" ""
contains "  and the end of the run lists them by path" "$out" "   - $APP/./data/immich"
contains "  with the database dumps left" "$out" "   - $APP/./data/vaultwarden/backups"
contains "  and the SQLite copies" "$out" "   - $APP/./data/backrest/sqlite"
lacks "  but no directory without a dump" "$out" "$APP/./data/forgejo/backups"
ok "nothing is removed outside the checkout's data and the host files" "$(removed_outside)" ""
ok "the generated config goes, Headscale's API keys included" \
    "$(cd "$APP/config" && find headscale ntfy headplane homepage -type f)" ""
ok ".env stays" "$([ -f "$APP/.env" ] && echo kept)" kept

mkdir -p "$WORK/elsewhere/data/nextcloud"
uninstall yes "$WORK/elsewhere"
lacks "an exported PROJECT_DIR is ignored" "$(cat "$REMOVED")" "$WORK/elsewhere"

# --- uninstall: the assistant's accounts ---------------------------------------------------

SELECTED_SERVICES="openclaw tuwunel"
uninstall yes
ok "with the chat selected, the assistant's accounts there go too" \
    "$(assistant_removed)" "family-room.json forgejo-provisioned matrix-account secrets "

# Kept: who the assistant answers, what they chose, and what the hooks render or
# compare again.
kept="admins.json memory-index-scope morning-photos.json openclaw.json people.json room-key-backup-checked"

# The files its hooks keep there, named in their source by a literal or a constant.
assistant_files() {
    local ref=""
    set -- "$REPO_DIR"/scripts/openclaw[-_]*.py
    grep -ohE '(data_dir(\(\))?|data_location_path\(\) / "openclaw") / ("[^"]+"|[A-Z0-9_]+)|cache\(("[^"]+"|[A-Z0-9_]+)' "$@" |
        sed 's/.*[ (]//' | sort -u |
        while read -r ref; do
            case "$ref" in
                \"*) echo "$ref" | tr -d '"' ;;
                *) sed -n "s/^$ref = \"\(.*\)\"\$/\1/p" "$@" | grep . || echo "$ref" ;;
            esac
        done | sort -u
}
# shellcheck disable=SC2046,SC2086 # one name per word, split on purpose
ok "  every file its hooks keep there is deleted, or kept on purpose" "$(assistant_files)" \
    "$(printf '%s\n' $(assistant_removed) $kept | sort -u)"

# --- uninstall: a data root outside the checkout ------------------------------------------

# A symlink with a space in its name and a trailing slash in .env: an unquoted
# path would send an rm run as root elsewhere.
usb="$WORK/usb disk"
mkdir -p "$WORK/disk/postgres18" "$WORK/disk/forgejo/backups"
: >"$WORK/disk/forgejo/backups/forgejo-sqlbkp_20260101_040000.bak"
ln -s "$WORK/disk" "$usb"
write_env
printf 'DATA_LOCATION=%s/\n' "$usb" >>"$APP/.env"
uninstall yes
ok "the state directories follow DATA_LOCATION" "$(removed "$usb/lldap")" yes
ok "  with the cluster there" "$(removed "$usb/postgres18")" yes
ok "  and leave the checkout's data/ alone" "$(removed "$APP/./data/lldap")" no
ok "  without touching the media there" "$(media_removed "$usb")" ""
ok "  nor anything beyond it" "$(removed_outside | grep -vF "$usb/")" ""
contains "  and the dumps left there are found" "$out" "   - $usb/forgejo/backups"

# --- uninstall: the cluster outside data/ ------------------------------------------------

mkdir -p "$WORK/nvme/postgres18"
write_env "$WORK/nvme"
uninstall yes
contains "a cluster under POSTGRES_DATA_LOCATION goes too" "$(cat "$REMOVED")" "$WORK/nvme/postgres18"
contains "  and the prompt names where it is" "$out" "$WORK/nvme/postgres*"

write_env /
uninstall yes
contains "a root that resolves to / is refused" "$out" "could not resolve the Postgres data root"
ok "  rather than expanded into /postgres*" \
    "$(removed_outside)" ""

# --- uninstall: no option deletes the media ------------------------------------------

write_env
reset_records
rc=0
out="$(printf 'yes\n' | sh "$APP/scripts/uninstall.sh" --purge 2>&1)" || rc=$?
[ "$rc" -ne 0 ] && failed=yes || failed=no
ok "an argument, --purge included, is refused" "$failed" yes
ok "  before anything runs" "$(cat "$CALLS")" ""

finish
