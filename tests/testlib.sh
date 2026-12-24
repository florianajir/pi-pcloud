#!/bin/sh
# The assertions every suite shares. Source it near the top of a suite:
#
#   # shellcheck source=tests/testlib.sh
#   . "$(dirname "$0")/testlib.sh"
#
# then end the suite with `finish`, whose status is the suite's: a run that
# counted a single failure exits non-zero, so `make test` and CI stop on it.

# lib.sh prefers these to its own paths and to .env: a caller's export would point
# the script under test at another install, or at services the suite did not select.
unset PROJECT_DIR ENV_FILE LOG_LEVEL COMPOSE_PROFILES

# A made-up credential with everything a shell, sed, jq or a printf format could
# mangle. Its consumers must get these exact bytes.
# shellcheck disable=SC2016,SC2034 # literal; read by the suites sourcing this
AWKWARD='p|a&s\s"w'"'"'o$HOME`r`d%s\n é€'

pass=0
fail=0

# The counters, for a result none of the assertions below can phrase. failed
# prints its message, if given; any detail goes on the lines after it.
# Usage: passed | failed [message]
passed() {
    pass=$((pass + 1))
}

failed() {
    fail=$((fail + 1))
    [ "$#" -eq 0 ] || printf 'FAIL %s\n' "$1"
}

# Usage: ok <description> <got> <want>
ok() {
    if [ "$2" = "$3" ]; then
        passed
    else
        failed "$1"
        printf '  got  [%s]\n  want [%s]\n' "$2" "$3"
    fi
}

# Passes when the command succeeds; its output is left as it is.
# Usage: check <description> <command> [args...]
check() {
    _check_description="$1"
    shift
    if "$@"; then
        passed
    else
        failed "$_check_description"
    fi
}

# Usage: contains <description> <text> <substring>
contains() {
    case "$2" in
        *"$3"*) ok "$1" yes yes ;;
        *) ok "$1" "$2" "(contains) $3" ;;
    esac
}

# Usage: lacks <description> <text> <substring>
lacks() {
    case "$2" in
        *"$3"*) ok "$1" "$2" "(lacks) $3" ;;
        *) ok "$1" yes yes ;;
    esac
}

finish() {
    printf '\n%s: %d passed, %d failed\n' "$(basename "$0")" "$pass" "$fail"
    [ "$fail" -eq 0 ]
}
