#!/bin/sh
# Tests for config/backrest/auth-entrypoint.sh, which writes Backrest's login into
# config.json and starts it only once a login is there. A stub `htpasswd` makes a
# fake bcrypt (the password behind a `$2y$10$` prefix), and the image's own
# entrypoint is a stub that says it ran. Run with `make test`.
set -eu

REPO_DIR="$(cd "$(dirname "$0")/.." && pwd)"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

# shellcheck source=tests/testlib.sh
. "$(dirname "$0")/testlib.sh"

mkdir "$WORK/bin"
sed "s|exec /docker-entrypoint|exec $WORK/bin/start|" \
    "$REPO_DIR/config/backrest/auth-entrypoint.sh" >"$WORK/entrypoint.sh"

printf '#!/bin/sh\necho "started $*"\n' >"$WORK/bin/start"
cat >"$WORK/bin/htpasswd" <<'STUB'
#!/bin/sh
[ -z "${HTPASSWD_FAILS:-}" ] || exit 1
IFS= read -r password
case "$1" in
    -niBC) printf ':$2y$10$%s\n' "$password" ;;
    -vi) [ "$(cat "$2")" = "$3:\$2b\$10\$$password" ] ;;
    *) exit 1 ;;
esac
STUB
chmod +x "$WORK/bin/start" "$WORK/bin/htpasswd"

# A user as config.json stores it.
# Usage: user <name> <hash>
user() {
    jq -nc --arg name "$1" --arg hash "$2" '{name: $name, passwordBcrypt: ($hash | @base64)}'
}

CONFIG="$WORK/config.json"
NO_LOGIN='{"modno":1,"auth":{"disabled":true}}'
LOGIN="{\"modno\":1,\"auth\":{\"disabled\":false,\"users\":[$(user admin earlier)]}}"

# Usage: start [NAME=value ...]; sets $out and $status
start() {
    status=0
    out="$(env PATH="$WORK/bin:$PATH" BACKREST_CONFIG="$CONFIG" \
        BACKREST_AUTH_USER=admin BACKREST_AUTH_PASSWORD="$AWKWARD" "$@" \
        /bin/sh "$WORK/entrypoint.sh" /backrest 2>"$WORK/log")" || status=$?
}

starts() {
    ok "$1: Backrest starts" "$status $out" "0 started /backrest"
}

refuses() {
    ok "$1: Backrest does not start" "$status $out" "1 "
    contains "$1: says why" "$(cat "$WORK/log")" "defines no login"
}

# The password config.json holds for a user, in the stub's bcrypt.
# Usage: password_of <user>
password_of() {
    jq -r --arg u "$1" '.auth.users[] | select(.name == $u) | .passwordBcrypt' "$CONFIG" | base64 -d
}

echo "$NO_LOGIN" >"$CONFIG"
start
starts "first start"
ok "first start: the password is the env file's" "$(password_of admin)" "\$2b\$10\$$AWKWARD"
ok "first start: the login is on" "$(jq .auth.disabled "$CONFIG")" false

before="$(cat "$CONFIG")"
start
starts "restart"
contains "restart: the stored hash matches" "$(cat "$WORK/log")" "already up to date"
ok "restart: config.json is left alone" "$(cat "$CONFIG")" "$before"

jq -c --argjson other "$(user other theirs)" '.auth.users = [$other] + .auth.users' "$CONFIG" >"$WORK/two"
cat "$WORK/two" >"$CONFIG"
start BACKREST_AUTH_PASSWORD=rotated
starts "rotation"
ok "rotation: the new password" "$(password_of admin)" "\$2b\$10\$rotated"
ok "rotation: another user keeps theirs" "$(password_of other)" theirs

# Every way to end without a login.
for without in BACKREST_AUTH_USER= BACKREST_AUTH_PASSWORD= HTPASSWD_FAILS=1; do
    echo "$NO_LOGIN" >"$CONFIG"
    start "$without"
    refuses "$without"

    echo "$LOGIN" >"$CONFIG"
    start "$without"
    starts "$without with an earlier login"
    ok "$without: the earlier login is kept" "$(cat "$CONFIG")" "$LOGIN"
done

echo '{"modno":1' >"$CONFIG"
start
refuses "a broken config.json"

: >"$CONFIG"
start
refuses "an empty config.json"

rm "$CONFIG"
start
refuses "no config.json"

echo '{"auth":{"users":[]}}' >"$CONFIG"
start BACKREST_AUTH_PASSWORD=
refuses "an empty list of users"

echo "$LOGIN" | jq -c '.auth.disabled = true' >"$CONFIG"
start BACKREST_AUTH_PASSWORD=
refuses "a login turned off"

finish
