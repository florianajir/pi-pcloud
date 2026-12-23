#!/bin/sh
# Tests for the ntfy token scripts/qbittorrent-bootstrap.sh hands qBittorrent: a
# refusal has to show in its exit status, which rotate-secret.sh reads. A stub
# `docker` plays qBittorrent's API; tests/qbittorrent-login-contract.py runs the
# real one. Run with `make test`.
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

# AUTORUN_STATUS: the answer to a new completion program; HEADER_WRITE: the exit
# status of the write of its header file. Every other write is taken.
cat >"$WORK/bin/docker" <<'STUB'
#!/bin/sh
[ "$1" = exec ] || exit 0
for arg in "$@"; do
    case "$arg" in
        http://127.0.0.1:8080/api/*) path="${arg#*/api/v2/}" ;;
        /config/ntfy-authorization) path=header ;;
    esac
done
case "$2 $path" in
    "-i header") cat >"$WORK/header"; exit "$HEADER_WRITE" ;;
    *header) cat "$WORK/header"; exit ;;
esac
case "$path" in
    app/webapiVersion) echo 2.11 ;;
    app/preferences | torrents/categories) echo '{}' ;;
    app/setPreferences)
        body="$(cat)"
        printf '%s\n' "$body" >>"$WORK/writes"
        case "$body" in
            *autorun*) printf '%s' "$AUTORUN_STATUS" ;;
            *) printf 200 ;;
        esac
        ;;
    *) printf '%s\n' "$path" >>"$WORK/writes"; printf 200 ;;
esac
STUB
chmod +x "$WORK/bin/docker"
PATH="$WORK/bin:$PATH"
export PATH

# Usage: bootstrap <qBittorrent's answer to the completion program> [header write status]
bootstrap() {
    : >"$WORK/writes"
    rc=0
    AUTORUN_STATUS="$1" HEADER_WRITE="${2:-0}" /bin/sh "$WORK/scripts/qbittorrent-bootstrap.sh" 2>"$WORK/log" || rc=$?
    writes="$(cat "$WORK/writes")"
    log="$(cat "$WORK/log")"
}

bootstrap 200
ok "a qBittorrent that takes the notification succeeds" "$rc" 0
ok "  with ntfy.env's token in the header file" "$(cat "$WORK/header")" "Authorization: Bearer rotated"
contains "  which the completion program names" "$writes" "-H @/config/ntfy-authorization"
ok "  and the token in no setting" "$(printf '%s' "$writes" | grep -c rotated || true)" 0

echo "Authorization: Bearer old" >"$WORK/header"
bootstrap 200 1
ok "a header file it cannot write fails the hook too" "$rc" 1
contains "  and says so" "$log" "could not write /config/ntfy-authorization"

bootstrap 403
ok "a refused notification fails the hook, which rotate-secret.sh reports" "$rc" 1
contains "  with qBittorrent's answer" "$log" "HTTP 403"
contains "  once the relocation is set" "$writes" "category_changed_tmm_enabled"
contains "  and the categories" "$writes" "torrents/createCategory"
contains "  and the login step has run" "$log" "3-char minimum"

finish
