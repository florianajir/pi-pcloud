#!/bin/sh
# Tests for scripts/uptime-kuma-bootstrap.sh: the image it runs its Python part
# in, built when config/uptime-kuma changes, and only then, since a build asks the
# registry for its base image, and the containers it hands that part, as compose
# reads them. A stub `docker` keeps the label a build gives.
# The Python part has its own suite. Run with `make test`.
set -eu

TESTS_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_DIR="$(dirname "$TESTS_DIR")"
WORK="$(mktemp -d)"
export WORK
trap 'rm -rf "$WORK"' EXIT

# shellcheck source=tests/testlib.sh
. "$(dirname "$0")/testlib.sh"

mkdir -p "$WORK/scripts" "$WORK/config" "$WORK/bin"
cp "$REPO_DIR/scripts/uptime-kuma-bootstrap.sh" "$REPO_DIR/scripts/lib.sh" \
    "$REPO_DIR/scripts/services-catalogue.py" "$REPO_DIR/scripts/pilib.py" "$WORK/scripts/"
cp -r "$REPO_DIR/config/uptime-kuma" "$WORK/config/"
printf 'ADMIN_USER=admin\nHOST_NAME=pi.test\n' >"$WORK/.env"

cat >"$WORK/compose.yaml" <<'COMPOSE'
x-defaults: &defaults
  lookalike:
    container_name: pi-lookalike
services:
  plain:
    image: example/plain:1
    container_name: pi-plain
    volumes: ["${NOT_SET_HERE}:/extra"]
  anchored: &anchored
    image: example/anchored:1
    container_name: pi-anchored
  commented:  # a note
    image: example/commented:1
    container_name: pi-commented  # another
    profiles: ["commented", "all"]
  nameless:
    image: example/nameless:1
COMPOSE

DOCKER="$(command -v docker)"
export DOCKER
cat >"$WORK/bin/docker" <<'STUB'
#!/bin/sh
echo "$1" >>"$WORK/calls"
case "$*" in
    compose*) exec "$DOCKER" "$@" ;;
    run*) printf '%s\n' "$@" >"$WORK/run" ;;
    ps*) echo pi-uptime-kuma ;;
    "inspect --format "*) echo healthy ;;
    "inspect -f "*) echo 2026-01-01T00:00:00Z ;;
    "image inspect "*) cat "$WORK/label" 2>/dev/null ;;
    build*)
        [ -z "${REGISTRY_DOWN:-}" ] || exit 1
        while [ "$#" -gt 0 ]; do
            [ "$1" != --label ] || printf '%s\n' "${2#*=}" >"$WORK/label"
            shift
        done ;;
esac
STUB
chmod +x "$WORK/bin/docker"
PATH="$WORK/bin:$PATH"
export PATH

# Usage: bootstrap; sets $rc, $builds and $runs
bootstrap() {
    : >"$WORK/calls"
    rc=0
    SELECTED_SERVICES=uptime-kuma /bin/sh "$WORK/scripts/uptime-kuma-bootstrap.sh" 2>"$WORK/log" || rc=$?
    builds="$(grep -cx build "$WORK/calls" || true)"
    runs="$(grep -cx run "$WORK/calls" || true)"
}

bootstrap
ok "a first start builds the image, then runs it" "$rc $builds $runs" "0 1 1"
# An unset variable, which compose refuses in a volume, does not hide them.
ok "handing it each named container's service, an anchor or a comment after its name or not" \
    "$(sed -n 's/^CONTAINER_SERVICES=//p' "$WORK/run" | jq -cS .)" \
    '{"pi-anchored":"anchored","pi-commented":"commented","pi-plain":"plain"}'

bootstrap
ok "the next one runs it without a build" "$rc $builds $runs" "0 0 1"
ok "  and reports nothing" "$(cat "$WORK/log")" ""

sed -i 's/^FROM .*/FROM python:9.9.9-slim/' "$WORK/config/uptime-kuma/Dockerfile"
bootstrap
ok "a new base image is built" "$rc $builds $runs" "0 1 1"

echo 'another==1.0' >>"$WORK/config/uptime-kuma/requirements.txt"
bootstrap
ok "a changed requirement too" "$rc $builds $runs" "0 1 1"

touch "$WORK/config/uptime-kuma/added"
bootstrap
ok "and an added file" "$rc $builds $runs" "0 1 1"

rm "$WORK/label"
bootstrap
ok "an image that is gone is built again" "$rc $builds $runs" "0 1 1"

export REGISTRY_DOWN=1
touch "$WORK/config/uptime-kuma/another"
bootstrap
ok "a build that fails fails the hook, which runs no stale image" "$rc $builds $runs" "1 1 0"

unset REGISTRY_DOWN
echo 'services: [' >"$WORK/compose.yaml"
bootstrap
ok "compose files that cannot be read fail the hook, which leaves the monitors alone" \
    "$rc $runs $(grep -c 'could not render the project' "$WORK/log")" "1 0 1"

finish
