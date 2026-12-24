#!/bin/sh
# Tests for what scripts/qbittorrent-bootstrap.sh does when qBittorrent refuses a
# setting: its exit status says so, which rotate-secret.sh reads, and the other
# settings are still made. A stub `docker` plays qBittorrent's API;
# tests/qbittorrent-login-contract.py runs the real one. Run with `make test`.
set -eu

TESTS_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_DIR="$(dirname "$TESTS_DIR")"
WORK="$(mktemp -d)"
export WORK
trap 'rm -rf "$WORK"' EXIT

# shellcheck source=tests/testlib.sh
. "$(dirname "$0")/testlib.sh"

mkdir -p "$WORK/scripts" "$WORK/config/ntfy" "$WORK/config/qbittorrent" "$WORK/bin"
cp "$REPO_DIR/scripts/qbittorrent-bootstrap.sh" "$REPO_DIR/scripts/lib.sh" "$WORK/scripts/"
# Under qBittorrent's 3-character minimum, so the hook leaves the login alone.
printf 'ADMIN_USER=me\n' >"$WORK/.env"
printf 'NTFY_QBITTORRENT_TOKEN=rotated\nNTFY_QBITTORRENT_TOPIC=downloads\n' >"$WORK/config/ntfy/ntfy.env"
printf 'QBITTORRENT_PASSWORD=pw\n' >"$WORK/config/qbittorrent/qbittorrent.env"

# Takes every write but the one REFUSED names: header (the completion program's
# header file), a preference or a category.
cat >"$WORK/bin/docker" <<'STUB'
#!/bin/sh
[ "$1" = exec ] || exit 0
for arg in "$@"; do
    case "$arg" in
        http://127.0.0.1:8080/api/*) path="${arg#*/api/v2/}" ;;
        /config/ntfy-authorization) path=header ;;
        category=*) category="${arg#*=}" ;;
    esac
done
case "$2 $path" in
    "-i header") cat >"$WORK/header"; [ "$REFUSED" != header ]; exit ;;
    *header) cat "$WORK/header"; exit ;;
esac
case "$path" in
    app/webapiVersion) echo 2.11 ;;
    app/preferences | torrents/categories) echo '{}' ;;
    app/setPreferences)
        body="$(cat)"
        printf '%s\n' "$body" >>"$WORK/writes"
        case "$body" in
            *"\"$REFUSED\""*) printf 403 ;;
            *) printf 200 ;;
        esac
        ;;
    *)
        printf '%s %s\n' "$path" "$category" >>"$WORK/writes"
        if [ "$category" = "$REFUSED" ]; then printf 409; else printf 200; fi
        ;;
esac
STUB
chmod +x "$WORK/bin/docker"
PATH="$WORK/bin:$PATH"
export PATH

# Usage: bootstrap [what qBittorrent refuses]
bootstrap() {
    : >"$WORK/writes"
    rc=0
    REFUSED="${1:-none}" /bin/sh "$WORK/scripts/qbittorrent-bootstrap.sh" 2>"$WORK/log" || rc=$?
    writes="$(cat "$WORK/writes")"
    log="$(cat "$WORK/log")"
}

bootstrap
ok "a qBittorrent that takes every setting succeeds" "$rc" 0
ok "  with ntfy.env's token in the header file" "$(cat "$WORK/header")" "Authorization: Bearer rotated"
contains "  which the completion program names" "$writes" "-H @/config/ntfy-authorization"
ok "  and the token in no setting" "$(printf '%s' "$writes" | grep -c rotated || true)" 0
every_write="$writes"

echo "Authorization: Bearer old" >"$WORK/header"
bootstrap header
ok "a header file it cannot write fails the hook too" "$rc" 1
contains "  and says so" "$log" "could not write /config/ntfy-authorization"

# Usage: refusal <what qBittorrent refuses> <what the error says>
refusal() {
    bootstrap "$1"
    ok "a refused $1 fails the hook" "$rc" 1
    ok "  with one error" "$(grep -c ERROR "$WORK/log" || true)" 1
    contains "  which names it" "$(grep ERROR "$WORK/log" || true)" "$2"
    ok "  once every other setting is made" "$writes" "$every_write"
    contains "  and the login step has run" "$log" "3-char minimum"
}

refusal autorun_program "autorun setPreferences returned HTTP 403"
refusal category_changed_tmm_enabled "category_changed_tmm_enabled: setPreferences returned HTTP 403"
refusal manga "'manga' category: torrents/createCategory returned HTTP 409"

printf 'NTFY_QBITTORRENT_TOPIC=downloads\n' >"$WORK/config/ntfy/ntfy.env"
bootstrap
ok "a missing ntfy token fails the hook" "$rc" 1
contains "  which the log names" "$log" "ERROR: NTFY_QBITTORRENT_TOKEN not found"
ok "  once every other setting is made" "$writes" "$(printf '%s\n' "$every_write" | grep -v autorun)"

finish
