#!/bin/sh
# `make people`, and pi-pcloud-people.timer every morning: the hooks that read
# LLDAP's accounts and groups, or set something up for each account of a service,
# run without waiting for a start.
#
# As root, like the start: the assistant's keys of someone who left are in
# directories closed to everyone else. Host-only, never mounted into a container,
# so sourcing lib.sh is fine here.

set -eu

# shellcheck source=scripts/lib.sh disable=SC1091
. "$(dirname "$0")/lib.sh"

# No hook can do anything without it, and the first would wait minutes to say so.
container_is_healthy pi-lldap ||
    die "LLDAP is not running, or not healthy yet: nothing was applied. Once it is, run \`make people\` again"

failed="$(run_script run-hooks.sh post-start keep-going --only @people)" ||
    die "LLDAP's groups are applied in part only, see the errors above: ${failed:-run-hooks.sh} failed. Once fixed, run \`make people\` again"

log "LLDAP's groups are applied"
