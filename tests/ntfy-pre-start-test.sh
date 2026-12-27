#!/bin/sh
# Tests for scripts/ntfy-pre-start.sh, which renders the credentials every ntfy
# publisher signs in with. A rewrite of that file changes the env_file of ntfy,
# backrest and uptime-kuma, so compose recreates all three: an unchanged input
# must come back byte for byte, without re-hashing a password or minting a
# token. A stub `docker` stands in for the htpasswd verifier, `ntfy user hash`
# (a fake bcrypt: the password behind a `$2y$10$` prefix), `ntfy token
# generate` and the compose render. Run with `make test`.
set -eu

TESTS_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_DIR="$(dirname "$TESTS_DIR")"
WORK="$(mktemp -d)"
export WORK
trap 'rm -rf "$WORK"' EXIT

# shellcheck source=tests/testlib.sh
. "$(dirname "$0")/testlib.sh"

mkdir -p "$WORK/scripts" "$WORK/bin" "$WORK/config/ntfy"
cp "$REPO_DIR/scripts/ntfy-pre-start.sh" "$REPO_DIR/scripts/lib.sh" "$WORK/scripts/"
RENDERED="$WORK/config/ntfy/ntfy.env"

cat >"$WORK/bin/docker" <<'STUB'
#!/bin/sh
printf '%s' "$*" | tr '\n' ' ' | cut -c1-60 >>"$WORK/calls"
case "$*" in
    "compose config --format json --no-env-resolution")
        printf '{"services":{"ntfy":{"image":"ntfy-stub"}}}\n' ;;
    *pi-backrest:local*)
        while IFS= read -r stored && IFS= read -r plain; do
            if [ "$stored" = "\$2y\$10\$$plain" ]; then echo y; else echo n; fi
        done ;;
    *"ntfy user hash"*)
        IFS= read -r password
        printf '$2y$10$%s\n' "$password" ;;
    *"ntfy token generate"*)
        n=$(($(cat "$WORK/tokens" 2>/dev/null || echo 0) + 1))
        echo "$n" >"$WORK/tokens"
        printf 'tk_minted%s\n' "$n" ;;
    *) exit 1 ;;
esac
STUB
chmod +x "$WORK/bin/docker"
PATH="$WORK/bin:$PATH"
export PATH

printf 'ADMIN_USER=admin\nPASSWORD=test-placeholder-password\n' >"$WORK/.env"

run_hook() {
    : >"$WORK/calls"
    /bin/sh "$WORK/scripts/ntfy-pre-start.sh" 2>"$WORK/log"
}

calls_matching() {
    grep -c -- "$1" "$WORK/calls" || true
}

value_of() {
    grep "^$1=" "$RENDERED" | cut -d= -f2-
}

# The credential keys the NTFY_PUBLISHERS table asks for, read out of the hook.
expected_keys() {
    sed -n "/^NTFY_PUBLISHERS='/,/^'/p" "$WORK/scripts/ntfy-pre-start.sh" |
        awk -F'|' 'NF == 3 {
            key = toupper($1); gsub("-", "_", key)
            print "NTFY_" key "_PASSWORD"; print "NTFY_" key "_HASH"
            if ($3 != "") print "NTFY_" key "_TOKEN"
        }' | sort
}

credential_keys() {
    grep -oE '^NTFY_[A-Z0-9_]+_(PASSWORD|HASH|TOKEN)=' "$RENDERED" | tr -d = | grep -vx NTFY_ADMIN_HASH | sort
}

ok "the hub lists every topic of the table, and no other" \
    "$(jq -r '.[].name' "$REPO_DIR/config/hub/topics.json" | sort | tr '\n' ' ')" \
    "$(sed -n "/^NTFY_PUBLISHERS='/,/^'/p" "$REPO_DIR/scripts/ntfy-pre-start.sh" | awk -F'|' 'NF == 3 {print $2}' | sort -u | tr '\n' ' ')"

# --- a fresh install -----------------------------------------------------------

run_hook
ok "a fresh install gets a credential for every publisher in the table" \
    "$(credential_keys | tr '\n' ' ')" "$(expected_keys | tr '\n' ' ')"
expected_keys >"$WORK/expected"
ok "  and the other scripts read none it does not have" \
    "$(grep -ohE --exclude=ntfy-pre-start.sh 'NTFY_[A-Z0-9_]+_(PASSWORD|TOKEN)' "$REPO_DIR"/scripts/*.sh "$REPO_DIR"/scripts/*.py |
        sort -u | grep -vxFf "$WORK/expected" || true)" ""
contains "  and the admin's hash" "$(cat "$RENDERED")" 'NTFY_ADMIN_HASH=$$2y$$10$$test-placeholder-password'
ok "  its topic, the one it may write to" \
    "$(grep -oE '^NTFY_[A-Z0-9_]+_TOPIC=.*' "$RENDERED" | sed 's/^NTFY_//; s/_TOPIC=/:/' | tr 'A-Z_' 'a-z-' | sort)" \
    "$(value_of NTFY_AUTH_ACCESS | tr ',' '\n' | sed 's/:rw$//' | sort)"
ok "  readable by its owner only" "$(stat -c %a "$RENDERED")" 600
ok "  from one compose render" "$(calls_matching 'compose config')" 1
cp "$RENDERED" "$WORK/first"

# --- an existing install -------------------------------------------------------

inode="$(stat -c %i "$RENDERED")"
run_hook
ok "an unchanged file is rendered byte for byte" "$(cmp -s "$WORK/first" "$RENDERED" && echo same)" same
ok "  and left in place, not rewritten" "$(stat -c %i "$RENDERED")" "$inode"
ok "  one container verifies every stored hash" "$(calls_matching pi-backrest:local)" 1
ok "  and nothing is hashed, minted or rendered" "$(grep -c -v pi-backrest:local "$WORK/calls" || true)" 0
lacks "  nor logged at info" "$(cat "$WORK/log")" "Rendered"

# A new PASSWORD in .env: the admin hash no longer verifies, the others do.
printf 'ADMIN_USER=admin\nPASSWORD=stub-password\n' >"$WORK/.env"
run_hook
ok "a changed PASSWORD re-hashes the admin" "$(value_of NTFY_ADMIN_HASH)" '$$2y$$10$$stub-password'
ok "  and only the admin" "$(calls_matching 'ntfy user hash')" 1
ok "  the publishers keep their hashes" "$(value_of NTFY_BACKREST_HASH)" \
    "$(grep '^NTFY_BACKREST_HASH=' "$WORK/first" | cut -d= -f2-)"
contains "  the user table follows" "$(value_of NTFY_AUTH_USERS)" 'admin:$$2y$$10$$stub-password:admin,backrest:'
printf 'ADMIN_USER=admin\nPASSWORD=test-placeholder-password\n' >"$WORK/.env"

# --- a file that cannot be read --------------------------------------------------

# Opens, then fails every read with EIO as a dying disk does.
ln -sf /proc/self/mem "$RENDERED"
rc=0
run_hook || rc=$?
ok "a file that cannot be read fails the hook" "$rc" 1
contains "  with an error that names it" "$(cat "$WORK/log")" "ERROR: $RENDERED"
ok "  and nothing is minted over it" "$(readlink "$RENDERED")" /proc/self/mem
rm "$RENDERED"

# --- rotation --------------------------------------------------------------------

# What rotate-secret.sh's ntfy target leaves before it calls the hook.
grep -v -E '^NTFY_[A-Z0-9_]*(PASSWORD|TOKEN|HASH)=' "$WORK/first" >"$RENDERED"
rm -f "$WORK/tokens"
run_hook
ok "a rotation keeps the Uptime Kuma admin password" "$(value_of UPTIME_KUMA_ADMIN_PASSWORD)" \
    "$(grep '^UPTIME_KUMA_ADMIN_PASSWORD=' "$WORK/first" | cut -d= -f2-)"
ok "  reissues every publisher password" \
    "$(grep '_PASSWORD=' "$WORK/first" | grep -v UPTIME_KUMA_ADMIN | grep -cxFf - "$RENDERED" || true)" 0
ok "  and every token" "$(value_of NTFY_AUTH_TOKENS | grep -o 'tk_minted' | wc -l | tr -d ' ')" \
    "$(expected_keys | grep -c _TOKEN)"
ok "  from one compose render" "$(calls_matching 'compose config')" 1
ok "  and leaves the topics as they were" "$(grep '_TOPIC=' "$RENDERED")" "$(grep '_TOPIC=' "$WORK/first")"

finish
