#!/bin/sh
# Shared library for pi-pcloud scripts.
# Source with: . "$(dirname "$0")/lib.sh"

# --- Project paths ---
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PROJECT_DIR="${PROJECT_DIR:-$(dirname "$SCRIPT_DIR")}"
ENV_FILE="${ENV_FILE:-$PROJECT_DIR/.env}"
SCRIPT_NAME="${SCRIPT_NAME:-$(basename "$0" .sh)}"

# --- Logging ---

# LOG_LEVEL is error, warn, info (the default) or debug. A hook logs at info what
# it changed and at debug what it found already in place, so a start with
# nothing to do prints its phases, its warnings and nothing else.
#
# Warnings and errors carry their level in the text for logs read as plain
# text, in colour on a terminal (unless NO_COLOR is set), and as a syslog
# prefix when stderr is the journal, so `journalctl -p warning` filters them.
# Mirrored by pilib.py.
case "${LOG_LEVEL:-info}" in
    error) LOG_THRESHOLD=3 ;;
    warn | warning) LOG_THRESHOLD=4 ;;
    debug) LOG_THRESHOLD=7 ;;
    *) LOG_THRESHOLD=6 ;;
esac

# systemd sets JOURNAL_STREAM to the device and inode of the journal stream it
# connected, and a child inherits the variable even once stderr points elsewhere.
LOG_STYLE=plain
if [ -n "${JOURNAL_STREAM:-}" ] &&
    [ "$(stat -L -c '%d:%i' "/proc/$$/fd/2" 2>/dev/null)" = "$JOURNAL_STREAM" ]; then
    LOG_STYLE=journal
elif [ -t 2 ] && [ -z "${NO_COLOR:-}" ] && [ "${TERM:-dumb}" != dumb ]; then
    LOG_STYLE=color
fi

# Usage: log_at <syslog priority> <message...>
log_at() {
    local _priority="$1" _marker="" _color=""
    shift
    [ "$_priority" -le "$LOG_THRESHOLD" ] || return 0
    case "$_priority" in
        3) _marker="ERROR: " _color='\033[1;31m' ;;
        4) _marker="WARNING: " _color='\033[33m' ;;
        7) _color='\033[2m' ;;
    esac
    {
        case "$LOG_STYLE" in
            journal) printf '<%s>' "$_priority" ;;
            color) printf '%b' "$_color" ;;
        esac
        printf '[%s] %s %s%s' "$SCRIPT_NAME" "$(date '+%H:%M:%S')" "$_marker" "$*"
        [ "$LOG_STYLE" != color ] || [ -z "$_color" ] || printf '\033[0m'
        printf '\n'
    } >&2
}

log_debug() { log_at 7 "$@"; }
log() { log_at 6 "$@"; }
log_warn() { log_at 4 "$@"; }
log_error() { log_at 3 "$@"; }

die() {
    log_error "$@"
    exit 1
}

# --- Privilege prefix ---

# Empty when already root, `sudo` otherwise — the same rule install.sh and the
# Makefile apply to their own root-only commands, and for the same reason: a
# root-only image often ships no sudo binary at all, so a bare `sudo cp` there
# fails with "not found" and any `|| true` around it reports success. Use as
# `$SUDO cp ...`, unquoted, so the empty case expands to nothing.
# shellcheck disable=SC2034 # used as $SUDO by the scripts that source this
if [ "$(id -u)" = "0" ]; then
    SUDO=""
else
    SUDO="sudo"
fi

# --- Environment helpers ---

# Docker Compose's .env parser mangles more than `$VAR` interpolation: a
# trailing backslash escapes the newline, an unquoted value is truncated at
# whitespace-then-`#` (inline comment), surrounding quotes are stripped and
# leading/trailing whitespace is trimmed — while these scripts read .env
# verbatim (read_env_value_from_file below), so any of those would hand the
# services and the scripts two different values. install.sh refuses them at
# the prompt and scripts/check-env.sh re-checks the file; both call this
# function so the two cannot drift. A mid-value backslash is fine (Compose
# passes it through verbatim), only a trailing one escapes the newline.
# Newlines can only arrive from a pre-exported value; ENV_LF is a literal
# newline because $(...) strips trailing ones.
ENV_LF='
'
# shellcheck disable=SC2034 # read by install.sh and scripts/check-env.sh
ENV_VALUE_RULES="must not contain '\$', a newline or ' #', must not end with '\\', and must not start or end with a quote or whitespace (Docker Compose's .env parser mangles these)"

# shellcheck disable=SC1003 # '\' is a literal backslash pattern, not an escaped quote
env_value_is_safe() {
    case "$1" in
        *'$'* | *[[:space:]]'#'* | *'\' | \"* | *\" | \'* | *\' | *"$ENV_LF"*) return 1 ;;
        [[:space:]]* | *[[:space:]]) return 1 ;;
        *) return 0 ;;
    esac
}

read_env_value_from_file() {
    local file="$1"
    local key="$2"

    if [ ! -f "$file" ]; then
        return 0
    fi

    grep "^$key=" "$file" 2>/dev/null | tail -n1 | cut -d'=' -f2-
}

get_env_value() {
    read_env_value_from_file "$ENV_FILE" "$1"
}

# For the operator commands: a missing .env is a setup step left out, so the
# message names the fix rather than going through die's log prefix.
require_env_file() {
    [ -f "$ENV_FILE" ] && return 0
    echo "❌ .env missing (copy .env.dist)" >&2
    exit 1
}

# The operator commands' last stop before something they cannot take back:
# anything but a typed "yes", end of input included, ends the whole command.
# Usage: confirm_or_abort [question]
confirm_or_abort() {
    local answer=""
    printf "%sType 'yes' to confirm: " "${1:+$1 }"
    read -r answer || answer=""
    [ "$answer" = yes ] && return 0
    echo "Aborted"
    exit 1
}

# Strip a trailing CR (a .env edited from Windows over Samba) and one layer of
# surrounding quotes — what Compose, systemd and run-if-enabled.sh all do to a
# value, and what get_env_value deliberately does not. Reading a list verbatim
# and writing it back is how a CR or a quote ends up *mid*-value, where it
# matches no profile at all and its service never starts.
unquote_env_value() {
    local value=""
    value="$(printf '%s' "$1" | tr -d '\r')"
    case "$value" in
        \"*\") value="${value#\"}"; value="${value%\"}" ;;
        \'*\') value="${value#\'}"; value="${value%\'}" ;;
    esac
    printf '%s' "$value"
}

get_env_value_clean() {
    unquote_env_value "$(get_env_value "$1")"
}

# Set one key of .env, or fail having changed nothing. The copy sits beside the
# file, where .env.tmp* is gitignored, so the rename that ends this is atomic.
# The body is a subshell, so its cleanup trap leaves the caller's own alone.
# Usage: set_env_value <KEY> <value>
set_env_value() (
    key="$1"
    value="$2"

    grep -q "^$key=" "$ENV_FILE" || {
        log_error "$key is missing from $ENV_FILE; add its line from .env.dist"
        exit 1
    }
    tmp="$(mktemp "$ENV_FILE.tmp.XXXXXX")" || exit 1
    trap 'rm -f "$tmp"' EXIT
    trap 'exit 1' INT TERM
    render_template "$ENV_FILE" "^$key=.*" "$key=$value" >"$tmp" || {
        log_error "could not write $key to a copy of $ENV_FILE"
        exit 1
    }
    [ "$(read_env_value_from_file "$tmp" "$key")" = "$value" ] || {
        log_error "$key did not read back as written; $ENV_FILE is untouched"
        exit 1
    }
    # The timer behind wan-allowlist-sync.sh can write while an operator command
    # does: replacing the file would revert whatever landed since the copy.
    [ "$(grep -v "^$key=" "$ENV_FILE")" = "$(grep -v "^$key=" "$tmp")" ] || {
        log_error "$ENV_FILE changed while $key was being written; left alone, run this again"
        exit 1
    }
    mv "$tmp" "$ENV_FILE" || exit 1
    fix_ownership "$ENV_FILE"
)

# Compose interpolates env_file values, so a literal '$' has to be doubled or it
# would be eaten as the start of a variable reference. Every hook that renders a
# generated env_file puts its values through this.
escape_compose_env_value() {
    printf '%s' "$1" | sed 's/[$]/$$/g'
}

# The value Compose hands a container for one escaped by the function above.
unescape_compose_env_value() {
    printf '%s' "$1" | sed 's/[$][$]/$/g'
}

# --- Data location ---

# Normalise one data root: strip trailing slashes, then make it absolute
# against PROJECT_DIR the way Compose resolves a relative bind source.
#
# Every caller appends "/something", so a trailing slash here doubled it -
# harmless to open(2), but it reaches anything printing or comparing these
# paths. Guarded so a bare "/" does not become the empty string.
absolute_data_root() {
    local path="$1"

    while :; do
        case "$path" in
            /) break ;;
            */) path="${path%/}" ;;
            *) break ;;
        esac
    done

    case "$path" in
        /*) printf '%s' "$path" ;;
        *) printf '%s/%s' "$PROJECT_DIR" "$path" ;;
    esac
}

resolve_data_location_path() {
    local data_location

    data_location="$(get_env_value DATA_LOCATION)"
    [ -n "$data_location" ] || data_location="./data"

    absolute_data_root "$data_location"
}

# Root the shared Postgres cluster lives under, made absolute the same way.
# Mirrors compose/compose-core.yaml's ${POSTGRES_DATA_LOCATION:-${DATA_LOCATION:-./data}}:
# unset and empty must both fall back, because .env.dist ships the key empty and
# an operator clearing the value means "put it back with the rest of the data",
# not "use the project directory".
resolve_postgres_data_location_path() {
    local postgres_data_location

    postgres_data_location="$(get_env_value POSTGRES_DATA_LOCATION)"
    [ -n "$postgres_data_location" ] || { resolve_data_location_path; return; }

    absolute_data_root "$postgres_data_location"
}

# The Postgres-backed services, each with a role and a database of its name,
# read from the script that creates them rather than restated.
postgres_backed_services() {
    sed -n 's/^SERVICES="\([^"]*\)".*/\1/p' \
        "$PROJECT_DIR/config/postgres/init-databases.sh"
}

# The Postgres roles with a generated password of their own, and the directory
# holding one file per role. Outside authelia-config: Authelia mounts that one
# and shares a network with postgres.
postgres_own_password_roles() {
    sed -n 's/^OWN_PASSWORD_SERVICES="\([^"]*\)".*/\1/p' \
        "$PROJECT_DIR/config/postgres/init-databases.sh"
}

postgres_role_password_dir() {
    printf '%s/postgres-secrets/roles' "$(resolve_data_location_path)"
}

# For a service that takes a connection string rather than a password: renders
# one with its role's own password into FILE, inside a 0700 directory only that
# service mounts. The password is hex, so it needs no escaping.
# Usage: render_postgres_url <scheme> <role> <file> <mode>
render_postgres_url() {
    local scheme="$1" role="$2" file="$3" mode="$4"
    local password_file="" url=""
    password_file="$(postgres_role_password_dir)/$role"
    [ -s "$password_file" ] ||
        die "no Postgres password for the $role role in $password_file (postgres-pre-start.sh writes it)"
    mkdir -p "$(dirname "$file")"
    safe_chmod 700 "$(dirname "$file")"
    url="$scheme://$role:$(cat "$password_file")@postgres/$role"
    if [ "$(cat "$file" 2>/dev/null || true)" != "$url" ]; then
        printf '%s' "$url" | write_secret_file "$file" || die "could not write $file"
        log "Rendered the $role database URL"
    fi
    safe_chmod "$mode" "$file"
    fix_ownership "$(dirname "$file")"
}

# --- Permissions ---

safe_chmod() {
    local mode="$1"
    local path="$2"
    if ! chmod "$mode" "$path" 2>/dev/null; then
        log_warn "could not chmod $mode $path (insufficient permissions?)"
    fi
}

# Fix ownership of a path to match the project directory owner so non-root
# users can still read generated files after a root-run systemd start.
fix_ownership() {
    local _owner
    _owner=$(stat -c '%u:%g' "$PROJECT_DIR" 2>/dev/null || true)
    if [ -n "$_owner" ] && [ "$_owner" != "0:0" ]; then
        chown -R "$_owner" "$1" 2>/dev/null || true
    fi
}

# A file's content hash, empty when it is missing. A hook that rewrites a file on
# every start compares it before and after, and reports only a real change.
file_digest() {
    sha256sum "$1" 2>/dev/null | cut -d' ' -f1
}

# --- Secret generation ---

# Run a generator and put its output at $1 only if it succeeded and produced
# something. `cmd > "$file"` truncates the target *before* cmd runs, so a
# generator that fails (missing python3, missing openssl, full disk) leaves an
# empty file behind — and a `[ ! -f "$file" ]` guard then treats that empty
# file as already generated, forever. The temp file is made
# next to the destination so the mv is atomic and inherits its directory mode.
# Usage: write_file_atomic <dest> <cmd> [args...]
write_file_atomic() {
    local dest="$1"
    shift
    local tmp=""
    # Docker creates a *directory* at a missing bind-mount source; mv into it
    # would succeed while the caller believes it wrote a file (the same trap
    # ensure_config_target_is_file exists for). Refuse it explicitly.
    if [ -d "$dest" ]; then
        log_error "$dest is a directory (created by a bind mount?) - refusing to write a file there"
        return 1
    fi
    tmp="$(mktemp "${dest}.XXXXXX")" || return 1
    if "$@" > "$tmp" && [ -s "$tmp" ] && mv "$tmp" "$dest"; then
        return 0
    fi
    rm -f "$tmp"
    return 1
}

# Docker materialises a *missing* bind-mount source as an empty directory, so a
# path that must be a file can come back as one - and then every `-r`/`-s` guard
# on it reads as success while the file is never written. Restore the file path:
# rmdir when it is only the empty directory compose made, move aside when it is
# not, because a non-empty one is somebody else's data.
# Usage: ensure_config_target_is_file <path>
ensure_config_target_is_file() {
    local target="$1"
    local backup_dir=""

    [ -d "$target" ] || return 0

    if [ -z "$(ls -A "$target" 2>/dev/null)" ]; then
        rmdir "$target" || {
            log_error "could not remove the empty directory at $target"
            return 1
        }
        log "Removed empty directory at $target to restore file path"
        return 0
    fi

    backup_dir="${target}.dir.bak.$(date +%Y%m%d-%H%M%S)"
    mv "$target" "$backup_dir" || {
        log_error "could not move the directory at $target aside"
        return 1
    }
    log "Moved directory $target to $backup_dir to restore file path"
}

# Same idea for a *rendered* file that carries a secret, piped in. `cmd > "$file"`
# creates it under the caller's umask, world-readable until a chmod that may
# never come; write_file_atomic's mktemp is 0600 from creation.
# Usage: <producer> | write_secret_file <dest>
write_secret_file() {
    write_file_atomic "$1" cat
}

# Fails on a file that is there but cannot be read: its values would pass for
# missing, and the caller would mint new secrets over good ones. Reads it for
# real, because a failing disk passes `[ -r ]`.
# Usage: refuse_unreadable <file>
refuse_unreadable() {
    [ -e "$1" ] || return 0
    cat "$1" >/dev/null || {
        log_error "$1 exists but cannot be read - refusing to replace it: run this as root, or restore the file"
        return 1
    }
}

generate_secret() {
    if command -v openssl >/dev/null 2>&1; then
        openssl rand -hex 32
    else
        log_warn "openssl not found; falling back to /dev/urandom"
        head -c 32 /dev/urandom | od -A n -t x1 | tr -d ' \n'
    fi
}

# The whole of what a hook does for a secret it generates once and keeps in a
# file of its own: create it when missing or empty, never rewrite one that holds
# a value, and re-apply its mode and owner on every run. The generator defaults
# to generate_secret, the mode to 600.
# Usage: ensure_secret_file <file> <label> [mode [generator [args...]]]
ensure_secret_file() {
    local file="$1" label="$2" mode="${3:-600}"

    shift 2
    [ "$#" -eq 0 ] || shift
    [ "$#" -gt 0 ] || set -- generate_secret

    # A directory has a size, so the -s test below would keep it as the secret.
    ensure_config_target_is_file "$file" || return 1
    refuse_unreadable "$file" || return 1

    if [ -s "$file" ]; then
        log_debug "Kept $label"
    elif write_file_atomic "$file" "$@"; then
        log "Generated $label"
    else
        log_error "could not generate $label at $file"
        return 1
    fi
    safe_chmod "$mode" "$file"
    fix_ownership "$file"
}

# The whole of what a pre-start hook does when its service just needs one or
# more generated secrets in an env file: keep the values already there, mint the
# missing ones, write the file 0600 and hand it back to the project owner.
#
# Usage: ensure_env_secrets <file> <KEY | KEY=TEMPLATE> [...]
#
# A KEY=TEMPLATE entry is derived, never generated: TEMPLATE is written as
# given, a {SOURCE} in it (one at most) replaced by the value of SOURCE, a key
# listed before it. It is rebuilt on every run, so it cannot drift from its
# source. That is how one secret reaches readers that name it differently
# (KEY={SOURCE}) or want it wrapped (LiveKit's "name: {SOURCE}" pairs), beside
# the non-secret settings that go with it.
#
# It owns the whole file - anything in it that is not a listed key is dropped -
# which is what makes it safe to rewrite on every start. A service whose env
# file also carries settings a human edits must keep its own hook.
#
# Dropping is not the same as losing: a file holding a key nobody asked for is
# copied aside first, the way ensure_config_target_is_file moves a stray
# directory. A secret cannot be regenerated from nothing, and "deterministic"
# is not worth being destructive over the one case that says the caller's key
# list is wrong.
#
# Per key, not all-or-nothing: an env file that lost one of its two keys gets
# that one regenerated and keeps the other, rather than rotating both.
#
# Written once here because the sequence has an invisible failure in it.
# fix_ownership is the last line for a reason - the systemd unit runs the hooks
# as root, so without it the file lands root:root 0600, the next non-root
# `make update` dies reading its own secret, and `docker compose up` cannot load
# an env_file it just wrote. A hook that calls this cannot get it wrong.
ensure_env_secrets() {
    local _file="$1"
    local _generated=""
    local _body=""
    local _key=""
    local _value=""
    local _dir=""
    local _created=""
    local _template=""
    local _source=""

    shift
    [ "$#" -gt 0 ] || {
        log_error "ensure_env_secrets needs at least one key name"
        return 1
    }

    # A bind mount whose source did not exist leaves a *directory* where the
    # file belongs, and docker recreates it on every start until something moves
    # it aside. write_secret_file would refuse; this repairs.
    ensure_config_target_is_file "$_file" || return 1

    # The directories this creates are handed back too: left root-owned, a
    # config/<service>/ stops the next `git pull` from writing a tracked file
    # into it. Only those, since fix_ownership is recursive.
    _dir="$(dirname "$_file")"
    while [ ! -d "$_dir" ]; do
        _created="$_dir"
        _dir="$(dirname "$_dir")"
    done
    mkdir -p "$(dirname "$_file")" || return 1
    [ -z "$_created" ] || fix_ownership "$_created"

    # The state a root-run hook leaves behind when fix_ownership had nothing to
    # hand back to (a root-owned PROJECT_DIR).
    refuse_unreadable "$_file" || return 1

    for _key in "$@"; do
        case "$_key" in
            *=*)
                _template="${_key#*=}"
                _key="${_key%%=*}"
                _value="$_template"
                case "$_template" in
                    *\{*\}*)
                        _source="${_template#*\{}"
                        _source="${_source%%\}*}"
                        case "$_source" in
                            '' | *[!A-Za-z0-9_]*) _value="" ;;
                            *) _value="$(printf '%s' "$_body" | grep "^$_source=" | tail -n1 | cut -d= -f2-)" ;;
                        esac
                        [ -n "$_value" ] || {
                            log_error "$_key: {$_source} names no key listed before it"
                            return 1
                        }
                        _value="${_template%%"{$_source}"*}$_value${_template#*"{$_source}"}"
                        ;;
                esac
                ;;
            *)
                _value="$(read_env_value_from_file "$_file" "$_key")"
                if [ -z "$_value" ]; then
                    _value="$(generate_secret)" || return 1
                    [ -n "$_value" ] || {
                        log_error "could not generate a value for $_key"
                        return 1
                    }
                    _generated="$_generated $_key"
                fi
                ;;
        esac
        # A literal newline rather than $(printf): command substitution strips
        # trailing newlines, so the last key would run into the one after it.
        _body="$_body$_key=$_value
"
    done

    # Anything present that no caller claims. The rewrite below would drop it, so
    # it is kept where a human can find it and the log says where.
    if [ -f "$_file" ]; then
        local _unclaimed=""
        local _present=""
        for _present in $(grep -oE '^[A-Za-z_][A-Za-z0-9_]*=' "$_file" 2>/dev/null | tr -d '='); do
            for _key in "$@"; do
                [ "$_present" = "${_key%%=*}" ] && continue 2
            done
            _unclaimed="$_unclaimed $_present"
        done
        if [ -n "$_unclaimed" ]; then
            local _aside=""
            _aside="${_file}.bak.$(date +%Y%m%d-%H%M%S)"
            cp -p "$_file" "$_aside" || return 1
            safe_chmod 600 "$_aside"
            fix_ownership "$_aside"
            log_warn "${_unclaimed} in $_file is claimed by no caller; kept a copy at $_aside"
        fi
    fi

    # `scripts/<name>`, the same string the hooks wrote before this existed, so
    # `grep -rl "Managed by scripts/n8n-pre-start.sh"` still finds its file.
    # %s for the body, so a value holding a % is not read as a format.
    printf '# Managed by scripts/%s - do not edit, values here are generated\n%s' \
        "$(basename "$0")" "$_body" | write_secret_file "$_file" || {
        log_error "could not write $_file"
        return 1
    }
    safe_chmod 600 "$_file"
    fix_ownership "$_file"

    if [ -n "$_generated" ]; then
        log "Generated${_generated} in $_file"
    fi
}

# --- Running a sibling script ---

# Run another script from scripts/ by file name, picking the interpreter from
# its extension. The bootstraps are a mix of sh and python3 (AGENTS.md has the
# rule for which is which), and `sh` pointed at a .py is a syntax error on line
# 1, reported as the bootstrap "failing" with no hint why.
#
# Usage: script_interpreter <file-name>
script_interpreter() {
    case "$1" in
        *.py) printf 'python3' ;;
        *) printf '/bin/sh' ;;
    esac
}

# Usage: run_script <file-name> [args...]
run_script() {
    local _script="$1"
    shift
    "$(script_interpreter "$_script")" "$SCRIPT_DIR/$_script" "$@"
}

# --- Container helpers ---

compose() {
    (cd "$PROJECT_DIR" && docker compose "$@")
}

# Every container of the project, stopped ones and disabled services' included.
# Not `compose ps`, which loads the whole project first. The working_dir label
# spares knowing the project's name; oneoff=False drops `compose run` containers.
# Usage: compose_containers <docker ps format>
compose_containers() {
    docker ps -a \
        --filter "label=com.docker.compose.project.working_dir=$PROJECT_DIR" \
        --filter label=com.docker.compose.oneoff=False \
        --format "$1"
}

# The render as JSON. It holds .env values: pipe it straight into a jq that keeps
# names and paths. --no-env-resolution, or compose inlines each env_file as well.
compose_render() {
    compose config --format json --no-env-resolution 2>/dev/null
}

# The image compose runs <service> on, for a hook that starts a throwaway
# container of it: a second pin in a script is one Dependabot never bumps.
# Piped straight into jq, because the render inlines every env_file.
# Usage: compose_service_image <service>
compose_service_image() {
    local _image=""
    _image="$(compose config --format json 2>/dev/null | jq -r --arg service "$1" '.services[$service].image // empty')"
    [ -n "$_image" ] || {
        log_error "could not read $1's image out of the compose files"
        return 1
    }
    printf '%s' "$_image"
}

# Is <service> in COMPOSE_PROFILES? run-if-enabled.sh's test mode is the single
# answer to that question - it is what the systemd units and run-hooks.sh ask -
# so hooks that render a block only when another service exists call it through
# here rather than re-deriving the selection.
# Usage: service_enabled <service>[,<service>...]
service_enabled() {
    /bin/sh "$SCRIPT_DIR/run-if-enabled.sh" "$1"
}

# Export COMPOSE_PROFILES from .env, as systemd's EnvironmentFile= does, unless
# the caller already set one. Empty or missing means core-only, as in compose.
#
# Lives here rather than in stack-up.sh because changed-services.sh has to
# resolve the *same* selection to decide which services are running at all - and
# two copies of this is two answers to "is kavita enabled".
resolve_compose_profiles() {
    [ -z "${COMPOSE_PROFILES+x}" ] || return 0
    # Compose, systemd and run-if-enabled.sh all strip quotes and CR;
    # get_env_value reads verbatim. Left in, `"kavita"` would match no
    # profile, and no optional service would start.
    COMPOSE_PROFILES="$(get_env_value_clean COMPOSE_PROFILES)"
    export COMPOSE_PROFILES
}

# The services the selection runs, one per line - those it pulls in as
# dependencies too, which service_enabled cannot see. Empty when compose could
# not answer. Each render loads the whole project, so stack-up.sh and services.sh
# render once and export SELECTED_SERVICES to their hooks; a hook run on its own
# renders here.
selected_services() {
    if [ -n "${SELECTED_SERVICES:-}" ]; then
        # shellcheck disable=SC2086 # one name per word, split on purpose
        printf '%s\n' $SELECTED_SERVICES
        return 0
    fi
    resolve_compose_profiles
    compose config --services 2>/dev/null
}

# Mirrored in pilib.py. Usage: service_selected <service>
service_selected() {
    selected_services | grep -qx "$1"
}

# Silent generic retry loop; the caller logs around it.
# Usage: wait_for_cmd <max_retries> <interval_seconds> <command...>
wait_for_cmd() {
    local _tries="$1" _interval="$2"
    shift 2

    while [ "$_tries" -gt 0 ]; do
        if "$@" >/dev/null 2>&1; then
            return 0
        fi
        _tries=$((_tries - 1))
        sleep "$_interval"
    done
    return 1
}

# wait_for_cmd with the hooks' usual logging: the wait at debug, a timeout as
# an error - or a warning with --warn, for a wait the caller can do without.
# Usage: wait_until [--warn] <what> <max_retries> <interval_seconds> <command...>
wait_until() {
    local _timed_out=log_error _what=""
    if [ "$1" = --warn ]; then
        _timed_out=log_warn
        shift
    fi
    _what="$1"
    shift
    log_debug "Waiting for $_what..."
    if wait_for_cmd "$@"; then
        log_debug "Done waiting for $_what"
        return 0
    fi
    "$_timed_out" "Timed out waiting for $_what"
    return 1
}

container_is_running() {
    local name="$1"
    docker ps --format '{{.Names}}' | grep -q "^${name}$"
}

container_is_healthy() {
    [ "$(docker inspect --format '{{if .State.Health}}{{.State.Health.Status}}{{end}}' "$1" 2>/dev/null)" = healthy ]
}

# Usage: wait_for_container <name> [max_retries] [interval_seconds]
wait_for_container() {
    wait_until "the $1 container" "${2:-120}" "${3:-2}" container_is_running "$1"
}

# Usage: wait_for_health <name> [max_retries] [interval_seconds]
wait_for_health() {
    wait_until "$1 to be healthy" "${2:-120}" "${3:-2}" container_is_healthy "$1"
}

# The same, for a caller that carries on regardless: a timeout is a warning.
# Usage: wait_for_health_warning <name> [max_retries] [interval_seconds]
wait_for_health_warning() {
    wait_until --warn "$1 to be healthy" "${2:-120}" "${3:-2}" container_is_healthy "$1"
}

# The JSON object in <path> inside a container, {} when there is no such file
# yet, to merge settings into. Fails on anything else, a container that stopped
# included, or the write back would drop the rest of the file.
# Usage: container_json <container> <path>
container_json() {
    local _json=""
    _json="$(docker exec "$1" sh -c 'if [ -e "$1" ]; then cat "$1"; else echo "{}"; fi' _ "$2")" || {
        log_error "$2 in $1 cannot be read - refusing to replace it"
        return 1
    }
    # Slurped, so that an empty file is an answer to refuse, not one jq skips.
    printf '%s' "$_json" | jq -sce 'select(map(type) == ["object"]) | .[0]' 2>/dev/null || {
        log_error "$2 in $1 is not a JSON object - refusing to replace it"
        return 1
    }
}

# Prowlarr's API key, from the host copy of its config.xml rather than through
# `docker exec`: the callers are pre-start hooks, so on a cold boot no container
# is up yet and a container read would come back empty - and a hook would then
# rewrite its env file *without* the Prowlarr block, dropping a source that was
# working. prowlarr-pre-start.sh runs earlier in the same sequence and is what
# puts the key in that file. Empty when it cannot be read; every caller checks.
prowlarr_api_key() {
    local config_file=""
    config_file="$(resolve_data_location_path)/prowlarr/config.xml"
    [ -r "$config_file" ] || return 0
    arr_api_key_from_xml <"$config_file"
}

# The <ApiKey> of an *arr config.xml read on stdin, or nothing.
arr_api_key_from_xml() {
    grep -oE '<ApiKey>[^<]+</ApiKey>' 2>/dev/null | sed -e 's|<ApiKey>||' -e 's|</ApiKey>||' | tr -d '\r\n'
}

# Mint a 1-year Headscale API key. Headscale's json output moved the key
# between a bare string and an object across versions, hence the two parses.
create_headscale_api_key() {
    local raw_output api_key
    raw_output=$(docker exec pi-headscale "${HEADSCALE_BIN:-headscale}" apikeys create --expiration 8760h --output json 2>/dev/null | tr -d '\r\n')
    api_key=$(printf '%s' "$raw_output" | sed -n -E 's/^"([^"]+)"$/\1/p')
    if [ -z "$api_key" ]; then
        api_key=$(printf '%s' "$raw_output" | grep -oE '"(api_key|apiKey|key)"[[:space:]]*:[[:space:]]*"[^"]+"' | head -1 | sed -E 's/^"[^"]+"[[:space:]]*:[[:space:]]*"([^"]+)"$/\1/')
    fi
    printf '%s' "$api_key"
}

# Days before its expiry a stored Headscale API key is replaced.
HEADSCALE_API_KEY_RENEW_DAYS=30

# The id of a stored Headscale API key that is expired or within
# HEADSCALE_API_KEY_RENEW_DAYS of it; nothing while it is still good. Matched on
# the prefix Headscale lists (hskey-api-<12>-***, legacy <7>***), never the key,
# which reaches jq through its environment rather than argv. Fails when no listed
# key matches: minting on a broken match would add a key on every start.
# Usage: headscale_api_key_to_replace <key>
headscale_api_key_to_replace() {
    local _list=""
    # An empty answer must fail here: jq reads no input as no key to replace.
    _list="$(docker exec pi-headscale "${HEADSCALE_BIN:-headscale}" apikeys list --output json 2>/dev/null)" &&
        [ -n "$_list" ] || {
        log_error "could not list Headscale's API keys"
        return 1
    }
    printf '%s' "$_list" | HEADSCALE_API_KEY="$1" jq -r \
        --argjson now "$(date +%s)" \
        --argjson margin "$((HEADSCALE_API_KEY_RENEW_DAYS * 86400))" '
        [(. // [])[] | select((.prefix // "" | rtrimstr("***")) as $prefix
            | $prefix != "" and ($ENV.HEADSCALE_API_KEY | startswith($prefix)))]
        | if length == 1 then .[0] else error("no single key matches") end
        | .expiration.seconds as $expires
        | if $expires != null and $expires <= $now + $margin then .id else empty end
    ' 2>/dev/null || {
        log_error "no key in Headscale's API key list matches the stored one (deleted, or the list changed shape)"
        return 1
    }
}

# Expire the key a renewal replaced rather than leave it valid until its date.
# Only a warning when it cannot: it lapses on its own within the renewal margin.
# Usage: expire_headscale_api_key <id>
expire_headscale_api_key() {
    if docker exec pi-headscale "${HEADSCALE_BIN:-headscale}" apikeys expire --id "$1" >/dev/null 2>&1; then
        log "Expired the replaced Headscale API key (id $1)"
    else
        log_warn "could not expire the replaced Headscale API key (id $1); it lapses on its own"
    fi
}

# Echo a Kavita admin's API key (scripts/kavita-admin-api-key.py), or nothing when
# there is no admin yet. Fails when Kavita's database cannot be read.
# Usage: kavita_admin_api_key [container]
kavita_admin_api_key() {
    run_script kavita-admin-api-key.py "${1:-pi-kavita}" 2>/dev/null
}

# A short-lived admin JWT for Kavita's API. /api/Plugin/authenticate is the only
# credential path left once our OIDC config sets DisablePasswordAuthentication, so
# every script that has to talk to Kavita goes through here. Empty output with
# status 0 means no admin exists yet (fresh install), which callers skip on; a
# key that cannot be read, or that Kavita gives no token for, is a failure.
# Usage: kavita_token [container]
kavita_token() {
    _kt_container="${1:-pi-kavita}"
    _kt_key="$(kavita_admin_api_key "$_kt_container")" || return 1
    [ -n "$_kt_key" ] || return 0

    # The URL holds the key, so it goes in on stdin: a container's processes are
    # in the host's process table too.
    printf 'url = "http://localhost:5000/api/Plugin/authenticate?apiKey=%s&pluginName=pi-web-bootstrap"\n' "$_kt_key" \
        | docker exec -i "$_kt_container" curl -sS -X POST --config - 2>/dev/null \
        | jq -nre 'input.token // empty' 2>/dev/null
}

# Echo changedetection.io's API access token, or nothing. Minted into the
# datastore on its first start with no environment equivalent, so reading it back
# is the only way to get it. From inside the container: on the host that file is
# a root-owned 0600 a non-root `make update` could not open.
#
# Empty output, never a failing status: callers assign it, and `set -e` does not
# exempt an assignment, so a failing status here would kill the hook before it
# could log its own warning.
# Usage: changedetection_api_key [container]
changedetection_api_key() {
    local container="${1:-pi-changedetection}"

    container_is_running "$container" || return 0

    docker exec "$container" python3 -c \
        'import json; print(json.load(open("/datastore/changedetection.json"))["settings"]["application"].get("api_access_token", ""), end="")' \
        2>/dev/null || true
}

# The token is minted in memory at first start and only reaches the datastore
# file when the store commits, so a hot `make enable changedetection` asks for
# it while the file is still absent. Waiting beats "retrying next start": on an
# enable there is no next start until someone runs one.
# Usage: wait_until <what> 15 2 changedetection_has_api_key
changedetection_has_api_key() {
    [ -n "$(changedetection_api_key "$@")" ]
}

# Where scripts/audiobookshelf-bootstrap.sh persists the API key every later
# script authenticates with. Inside /config rather than beside it so Backrest's
# read-only mount of that directory carries it off-site: local logins are
# switched off once the key exists, which makes it the only credential left, and
# a lost one can then only be replaced by hand from a browser SSO session.
# Usage: audiobookshelf_api_key_file
audiobookshelf_api_key_file() {
    printf '%s/audiobookshelf/config/pi-web-api-key' "$(resolve_data_location_path)"
}

# Echo the stored Audiobookshelf API key, or nothing. Probed rather than
# trusted: the value is a JWT the server can have forgotten (a key deleted in
# the UI, a /config restored from a snapshot older than the file), and a dead
# key must fall through to the password login below rather than fail the caller.
# Usage: audiobookshelf_api_key [base_url]
audiobookshelf_api_key() {
    local base_url="${1:-http://pi-audiobookshelf}"
    local file="" key=""

    file="$(audiobookshelf_api_key_file)"
    [ -r "$file" ] || return 1
    key="$(tr -d '\r\n' < "$file")"
    [ -n "$key" ] || return 1

    audiobookshelf_accepts "$base_url" "$key" || return 1
    printf '%s' "$key"
}

# Usage: audiobookshelf_accepts <base_url> <key>
audiobookshelf_accepts() {
    docker_curl -o /dev/null -H "Authorization: Bearer $2" "$1/api/me" >/dev/null 2>&1
}

# Echo a new Audiobookshelf API key called <name>, in place of any it already has:
# a key's value is shown once, at creation, so one whose copy is lost or refused is
# dead, and each run would leave another behind in the settings page.
# Usage: new_audiobookshelf_api_key <base_url> <token> <name>
new_audiobookshelf_api_key() {
    local base_url="$1" token="$2" name="$3" dead_ids="" id="" user_id="" key=""

    # Strict on purpose: `input` fails on an empty answer, `map` on one without
    # the list, where a laxer filter would find no key and add one on every run.
    dead_ids="$(docker_curl -H "Authorization: Bearer $token" "$base_url/api/api-keys" 2>/dev/null |
        jq -nr --arg name "$name" 'input.apiKeys | map(select(.name == $name) | .id)[]' 2>/dev/null)" || {
        log_error "could not list Audiobookshelf API keys"
        return 1
    }
    for id in $dead_ids; do
        docker_curl -X DELETE -H "Authorization: Bearer $token" "$base_url/api/api-keys/$id" >/dev/null 2>&1 ||
            log_warn "could not remove the dead '$name' API key from Audiobookshelf"
    done

    user_id="$(docker_curl -H "Authorization: Bearer $token" "$base_url/api/me" 2>/dev/null |
        jq -r '.id // empty' 2>/dev/null)" || user_id=""
    [ -n "$user_id" ] || {
        log_error "could not read the Audiobookshelf user id"
        return 1
    }

    # isActive has to be sent: the API stores !!req.body.isActive, so an omitted
    # field creates a key that authenticates nothing. No expiresIn either: an
    # expiring key would take its readers down on some date nobody wrote down.
    key="$(jq -cn --arg name "$name" --arg user "$user_id" '{name: $name, userId: $user, isActive: true}' |
        docker_curl_stdin -X POST -H "Authorization: Bearer $token" -H 'Content-Type: application/json' \
            "$base_url/api/api-keys" 2>/dev/null |
        jq -r '.apiKey.apiKey // empty' 2>/dev/null)" || key=""
    [ -n "$key" ] || {
        log_error "could not create an Audiobookshelf API key called '$name'"
        return 1
    }
    # Its own hook switches local logins off on the strength of this key.
    audiobookshelf_accepts "$base_url" "$key" || {
        log_error "Audiobookshelf refuses the API key called '$name' it just created"
        return 1
    }
    printf '%s' "$key"
}

# Audiobookshelf hands out an access token only in exchange for a login, and the
# root account it created in scripts/audiobookshelf-bootstrap.sh is the one
# account whose credentials are known: ADMIN_USER / PASSWORD from .env. Returns
# nothing before that bootstrap has run, which is the expected state on a fresh
# install. The body goes over stdin so the password never reaches `ps`.
#
# Only works while `local` is still an active auth method: the /login route is
# wired to passport's local strategy, and disabling the method unuses that
# strategy, so the request errors rather than 401s. That is why this is the
# fallback and the API key is the primary - see audiobookshelf_token.
# Usage: audiobookshelf_password_token [base_url]
audiobookshelf_password_token() {
    local base_url="${1:-http://pi-audiobookshelf}"
    local user="" password=""

    user="$(get_env_value ADMIN_USER)"
    password="$(get_env_value PASSWORD)"
    [ -n "$user" ] && [ -n "$password" ] || return 1

    ABS_PASSWORD="$password" jq -cn --arg u "$user" '{username: $u, password: $ENV.ABS_PASSWORD}' \
        | api_send_json_stdin POST "$base_url" "/login" 2>/dev/null \
        | jq -r '.user.accessToken // empty'
}

# Echo something that authenticates as the Audiobookshelf root account, or
# nothing. The stored API key first, because it is what still works once local
# logins are off; the password login second, because a fresh install has no key
# yet and minting one needs an authenticated call.
# Usage: audiobookshelf_token [base_url]
audiobookshelf_token() {
    local base_url="${1:-http://pi-audiobookshelf}"

    audiobookshelf_api_key "$base_url" && return 0
    audiobookshelf_password_token "$base_url"
}

authelia_container_has_oidc_materials() {
    local client_id="$1"

    if ! container_is_running "pi-authelia"; then
        return 1
    fi

    compose exec -T authelia sh -ec "[ -r /config/secrets/oidc_${client_id}_secret.txt ] && grep -q \"client_id: ${client_id}\" /config/configuration.yml" >/dev/null 2>&1
}

# Usage: ensure_authelia_oidc_materials <client_id> <display_name> [max_retries] [interval_seconds]
ensure_authelia_oidc_materials() {
    local client_id="$1"
    local display_name="$2"
    local max_retries="${3:-120}"
    local interval="${4:-2}"
    local data_root config_file secret_file pre_start_script

    [ -n "$client_id" ] || {
        log_error "Missing client_id for ensure_authelia_oidc_materials"
        return 1
    }

    [ -n "$display_name" ] || display_name="$client_id"

    data_root="$(resolve_data_location_path)"
    config_file="$data_root/authelia-config/configuration.yml"
    secret_file="$data_root/authelia-config/secrets/oidc_${client_id}_secret.txt"
    pre_start_script="$PROJECT_DIR/scripts/authelia-pre-start.sh"

    # A container that started before this secret existed leaves a *directory*
    # here, and the `-r` guard below is true for a directory. The client is
    # silently never given a secret and the service comes up healthy with an
    # empty one.
    ensure_config_target_is_file "$secret_file" || return 1

    if [ -r "$secret_file" ] && [ -f "$config_file" ] && grep -q "client_id: ${client_id}" "$config_file" 2>/dev/null; then
        return 0
    fi

    if authelia_container_has_oidc_materials "$client_id"; then
        return 0
    fi

    log "Detected missing ${display_name} OIDC materials in Authelia config data"

    if [ ! -f "$pre_start_script" ]; then
        log_warn "Missing $pre_start_script; cannot auto-heal Authelia OIDC materials"
        return 1
    fi

    if ! sh "$pre_start_script"; then
        log_warn "authelia-pre-start.sh failed while preparing ${display_name} OIDC materials"
        return 1
    fi

    if container_is_running "pi-authelia"; then
        log "Restarting Authelia to apply OIDC client updates"
        if compose restart authelia >/dev/null; then
            wait_for_health_warning pi-authelia "$max_retries" "$interval" || true
        else
            log_warn "Failed to restart Authelia automatically"
        fi
    fi

    if [ ! -r "$secret_file" ] || [ ! -f "$config_file" ] || ! grep -q "client_id: ${client_id}" "$config_file" 2>/dev/null; then
        if authelia_container_has_oidc_materials "$client_id"; then
            return 0
        fi
        log_warn "${display_name} OIDC materials are still missing after regeneration attempt"
        return 1
    fi

    return 0
}

# --- Trilium ---

# Where scripts/trilium-bootstrap.sh leaves the ETAPI token and where
# scripts/agentgateway-pre-start.sh reads it. One definition: the two run in
# different phases, and a drifting path fails silently - agentgateway would
# just send no credential.
#
# Under agentgateway's secrets directory, not Trilium's data directory, even
# though Trilium mints it: that data directory is `chown -R`'d to uid 1000 by
# the container on every start, so a hook running as anyone else cannot manage
# a file inside it. agentgateway-pre-start.sh already owns this directory, and
# agentgateway is the only consumer.
# Usage: trilium_etapi_token_file
trilium_etapi_token_file() {
    printf '%s/agentgateway/secrets/trilium_etapi_token' "$(resolve_data_location_path)"
}

# Echo the stored ETAPI token, or nothing before it has been minted. Never
# fails: callers treat empty as "not ready yet".
# Usage: read_trilium_etapi_token
read_trilium_etapi_token() {
    local token_file=""

    token_file="$(trilium_etapi_token_file)"
    [ -r "$token_file" ] || return 0
    cat "$token_file" 2>/dev/null || return 0
}

# Echo a logged-in Trilium session cookie, or nothing.
#
# Shared by trilium-bootstrap.sh and rotate-password.sh, which both need one and
# would otherwise keep two copies of the same handshake. `POST /login` needs no
# CSRF, but its handler redirects to Authelia rather than checking the password
# once SSO is enrolled - so an empty answer here means "no scriptable way in",
# not "wrong password".
#
# A cookie alone is not a login: a *failed* attempt gets a session too, so the
# result is confirmed against /bootstrap before it is handed back.
# Usage: trilium_open_session <base_url> <password>
trilium_open_session() {
    local base_url="$1" password="$2" headers="" session=""

    [ -n "$password" ] || return 1

    headers="$(TRILIUM_PASSWORD="$password" jq -cn '{password: $ENV.TRILIUM_PASSWORD}' \
        | docker_curl_stdin -X POST -D - -o /dev/null \
            -H 'Content-Type: application/json' \
            "$base_url/login" 2>/dev/null)" || return 1

    session="$(printf '%s' "$headers" | tr -d '\r' \
        | sed -n 's/^[Ss]et-[Cc]ookie: *\(trilium\.sid=[^;]*\).*/\1/p' | head -1)"
    [ -n "$session" ] || return 1

    api_get_with_cookie "$base_url" "/bootstrap" "$session" 2>/dev/null \
        | jq -e '.loggedIn == true' >/dev/null 2>&1 || return 1

    printf '%s' "$session"
}

# Echo "<cookie header>|<csrf token>" for a write against Trilium's /api.
#
# One request, not two: csrf-csrf binds the token to the session id and
# /bootstrap re-issues `trilium.sid` alongside `trilium-csrf`, so headers and
# body fetched separately pair a token with the wrong session - a 403 visible
# only in Trilium's own log.
# Usage: trilium_csrf_material <base_url> <session>
trilium_csrf_material() {
    local base_url="$1" session="$2" response="" headers="" body="" cookies="" token=""

    response="$(docker_curl -i -H "Cookie: $session" "$base_url/bootstrap" 2>/dev/null)" || return 1

    headers="$(printf '%s' "$response" | tr -d '\r' | sed -n '1,/^$/p')"
    body="$(printf '%s' "$response" | tr -d '\r' | sed -n '/^$/,$p' | tail -n +2)"

    token="$(printf '%s' "$body" | jq -r '.csrfToken // empty' 2>/dev/null)"
    [ -n "$token" ] || return 1

    # `-d';'`, one character: paste treats -d as a *list* it cycles through, so
    # `-d'; '` joins the third cookie with a space instead of a semicolon and
    # mangles it. Two cookies hid that; /bootstrap sets exactly two today.
    cookies="$(printf '%s' "$headers" \
        | sed -n 's/^[Ss]et-[Cc]ookie: *\([^;]*\).*/\1/p' | paste -sd';' -)"
    [ -n "$cookies" ] || cookies="$session"

    printf '%s|%s' "$cookies" "$token"
}

# --- OIDC secret retrieval ---

# Falls back from the env var to the secret file on disk to a docker exec, so it
# works before the file exists on a fresh install and after the stack is up.
# Usage: get_oidc_secret <client_name> [env_var_name]
get_oidc_secret() {
    local client_name="$1"
    local env_var_name="${2:-}"
    local secret_value data_root secret_file

    if [ -n "$env_var_name" ]; then
        secret_value="$(eval "printf '%s' \"\${$env_var_name:-}\"")"
        [ -z "$secret_value" ] && secret_value="$(get_env_value "$env_var_name")"
        if [ -n "$secret_value" ]; then
            printf '%s' "$secret_value"
            return 0
        fi
    fi

    data_root="$(resolve_data_location_path)"
    secret_file="$data_root/authelia-config/secrets/oidc_${client_name}_secret.txt"
    if [ -r "$secret_file" ]; then
        tr -d '\r\n' < "$secret_file"
        return 0
    fi

    secret_value="$(compose exec -T authelia sh -ec "cat /config/secrets/oidc_${client_name}_secret.txt" 2>/dev/null | tr -d '\r\n')"
    if [ -n "$secret_value" ]; then
        printf '%s' "$secret_value"
        return 0
    fi

    return 1
}

# --- HTTP to a compose service ---

# curl runs on the host, which Docker lets reach a container's unpublished ports
# at its address on any bridge network (Engine 28 release notes); only the name
# needs resolving. A curl container per request would cost 3-4 s on a Pi.
#
# The timeouts matter: these run from hooks under a Type=oneshot unit with no
# TimeoutStartSec, so a service that accepts the connection and never answers
# hangs the whole start sequence forever.
CURL_TIMEOUTS="--connect-timeout 5 --max-time 30"

# The network whose address a service name resolves to. Almost every service is
# on frontend; a caller whose target sits on a dedicated segment overrides it.
DOCKER_CURL_NETWORK="${DOCKER_CURL_NETWORK:-frontend}"

# The address Docker's DNS gives <name> on DOCKER_CURL_NETWORK, empty when no
# running container answers to that name there. The containers named <name> and
# pi-<name> are asked first: only an alias is worth inspecting every container
# on the network for. Mirrored in pilib.py.
# Usage: docker_dns_address <name>
docker_dns_address() {
    local _format="{{if .State.Running}}{{with index .NetworkSettings.Networks \"$DOCKER_CURL_NETWORK\"}}{{.IPAddress}} {{join .DNSNames \" \"}}{{end}}{{end}}"
    local _answering='{ for (i = 2; i <= NF; i++) if ($i == name) { print $1; found = 1; exit } } END { exit !found }'

    # A missing name fails the inspect, and the other's line is still the answer.
    docker inspect --type container --format "$_format" "$1" "pi-$1" </dev/null 2>/dev/null \
        | awk -v name="$1" "$_answering" ||
        docker ps -q --filter "network=$DOCKER_CURL_NETWORK" </dev/null 2>/dev/null \
        | xargs -r docker inspect --type container --format "$_format" 2>/dev/null \
        | awk -v name="$1" "$_answering" ||
        true
}

# A `--resolve` pin for each http(s) URL among curl's arguments, so the URL and
# its Host header stay what the service expects. Fails like curl on an unknown
# host (exit 6) when a name has no address on the network.
# Usage: docker_curl_resolve <curl args...>
docker_curl_resolve() {
    local _arg="" _authority="" _host="" _port="" _address=""
    for _arg in "$@"; do
        case "$_arg" in
            http://*) _port=80 ;;
            https://*) _port=443 ;;
            *) continue ;;
        esac
        _authority="${_arg#*://}"
        _authority="${_authority%%[/?#]*}"
        _authority="${_authority##*@}"
        _host="${_authority%%:*}"
        [ "$_host" = "$_authority" ] || _port="${_authority#*:}"
        # localhost and an IPv4 literal are used as given.
        case "$_host" in
            localhost) continue ;;
            *[!0-9.]*) ;;
            *) continue ;;
        esac
        _address="$(docker_dns_address "$_host")"
        if [ -z "$_address" ]; then
            echo "curl: (6) $_host has no address on the $DOCKER_CURL_NETWORK network" >&2
            return 6
        fi
        printf -- '--resolve %s:%s:%s\n' "$_host" "$_port" "$_address"
    done
}

# docker_curl without -fsS, for a caller that reads an error status itself.
#
# Every -H reaches curl through a file descriptor: argv is in the host's process
# table, where any local `ps` would read the key or token in one. Not through
# stdin, which is the request body's. pilib.py puts both in a config on stdin.
docker_curl_raw() {
    local _resolve="" _headers="" _left="$#"
    _resolve="$(docker_curl_resolve "$@")" || return 6
    while [ "$_left" -gt 0 ]; do
        case "$1" in
            -H | --header)
                _headers="${_headers:+$_headers
}$2"
                shift 2
                _left=$((_left - 2))
                ;;
            *)
                set -- "$@" "$1"
                shift
                _left=$((_left - 1))
                ;;
        esac
    done
    # shellcheck disable=SC2086  # flag pairs, split on purpose; none holds whitespace
    curl $CURL_TIMEOUTS $_resolve ${_headers:+-H @/dev/fd/3} "$@" 3<<EOF
$_headers
EOF
}

docker_curl() {
    docker_curl_raw -fsS "$@"
}

# Same, with the request body on stdin: use it whenever the payload carries a
# credential, which `-d` would put in argv.
docker_curl_stdin() {
    docker_curl_raw -fsS --data @- "$@"
}

# Sends the JSON on stdin and echoes the HTTP status, whatever it is: a service
# that did not answer in time is no status (000), for the caller to report, not a
# failure that would end a `set -e` script at its `code="$(...)"`.
# Usage: docker_curl_send_json <method> <curl args...>
docker_curl_send_json() {
    local method="$1"
    shift
    docker_curl_raw -sS -o /dev/null -w '%{http_code}' -X "$method" \
        -H 'Content-Type: application/json' --data @- "$@" || true
}

# Usage: api_send_json_stdin <method> <base_url> <path> [cookie]  (body on stdin)
api_send_json_stdin() {
    local method="$1"
    local base_url="$2"
    local path="$3"
    local cookie="${4:-}"

    if [ -n "$cookie" ]; then
        docker_curl_stdin -X "$method" \
            -H "Cookie: $cookie" \
            -H 'Content-Type: application/json' \
            "$base_url$path"
    else
        docker_curl_stdin -X "$method" \
            -H 'Content-Type: application/json' \
            "$base_url$path"
    fi
}

# The ntfy container's address on any of its networks. Container IPs change on
# recreate, so this is resolved per publish rather than cached.
resolve_ntfy_address() {
    docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}} {{end}}' \
        "${NTFY_CONTAINER:-pi-ntfy}" 2>/dev/null | awk '{print $1}'
}

# Publish to ntfy from the host; NTFY_URL overrides the container lookup.
# Credentials reach curl on stdin as a config file, so they never appear in the
# process table the way -u or a header on the command line would. Returns
# non-zero when the notification did not go out.
# Usage: ntfy_publish <user> <password> <topic> <title> <priority> <tags> <message>
ntfy_publish() {
    local user="$1"
    local password="$2"
    local topic="$3"
    local title="$4"
    local priority="$5"
    local tags="$6"
    local message="$7"
    local base_url=""
    local address=""

    if [ -n "${NTFY_URL:-}" ]; then
        base_url="${NTFY_URL%/}"
    else
        address="$(resolve_ntfy_address)"
        if [ -z "$address" ]; then
            log_warn "could not resolve ${NTFY_CONTAINER:-pi-ntfy} address; skipping notification"
            return 1
        fi
        base_url="http://$address"
    fi

    if printf 'user = "%s:%s"\n' "$user" "$password" | curl -fsS -K - \
        --retry 3 --max-time 15 \
        -H "Title: $title" \
        -H "Priority: $priority" \
        -H "Tags: $tags" \
        --data-binary "$message" \
        "$base_url/$topic" >/dev/null 2>&1; then
        return 0
    fi

    log_warn "failed to publish notification to ntfy topic '$topic'"
    return 1
}

# Usage: wait_for_http_endpoint <url> <name> [max_retries] [interval_seconds]
wait_for_http_endpoint() {
    wait_until "${2:-$1}" "${3:-120}" "${4:-2}" docker_curl "$1"
}

# Usage: api_get_with_cookie <base_url> <path> [cookie]
api_get_with_cookie() {
    local base_url="$1"
    local path="$2"
    local cookie="${3:-}"

    if [ -n "$cookie" ]; then
        docker_curl -H "Cookie: $cookie" "$base_url$path"
    else
        docker_curl "$base_url$path"
    fi
}


# --- qBittorrent ---

# The WebUI password qbittorrent-pre-start.sh generates, which every download
# client stores instead of PASSWORD, so a leaked copy opens nothing else.
# shellcheck disable=SC2034 # read by the scripts sourcing lib.sh
QBITTORRENT_ENV_FILE="$PROJECT_DIR/config/qbittorrent/qbittorrent.env"

# Exits 0 when qBittorrent's WebUI login is <username> and <password>, checked
# against the PBKDF2 hash in qBittorrent.conf (base64 salt:digest, HMAC-SHA512,
# 100000 rounds). Not by signing in: the auth bypass accepts any password here.
# Usage: qbittorrent_credentials_match <container> <username> <password>
qbittorrent_credentials_match() {
    local conf="" stored=""
    conf="$(docker exec "$1" cat /config/qBittorrent/qBittorrent.conf 2>/dev/null)" || return 1
    [ "$(printf '%s\n' "$conf" | qbittorrent_webui_value Username)" = "$2" ] || return 1
    stored="$(printf '%s\n' "$conf" | qbittorrent_webui_value Password_PBKDF2)"
    [ -n "$stored" ] || return 1
    QB_STORED="$stored" QB_PASSWORD="$3" python3 -I -c '
import base64, hashlib, hmac, os, re
found = re.fullmatch(r"\"?@ByteArray\(([^:]+):([^)]+)\)\"?", os.environ["QB_STORED"])
if not found:
    raise SystemExit(1)
salt, digest = (base64.b64decode(part) for part in found.groups())
derived = hashlib.pbkdf2_hmac("sha512", os.environ["QB_PASSWORD"].encode(), salt, 100000, len(digest))
raise SystemExit(0 if hmac.compare_digest(derived, digest) else 1)'
}

# Prints <key> from the [WebUI] section of the qBittorrent.conf on stdin. By
# section, because a key name recurs across them: [Network] has a proxy Username.
qbittorrent_webui_value() {
    awk -v key="$1=" '
        /^\[/ { in_section = ($0 == "[WebUI]"); next }
        in_section && index($0, key) == 1 { print substr($0, length(key) + 1); exit }
    '
}

# --- Utilities ---

# Escape a value for use as the replacement in a `sed "s|…|…|g"` render: a
# literal \, & or | would otherwise be interpreted (or terminate the
# expression) and corrupt the rendered config. Values read via get_env_value
# cannot contain newlines (it is line-based), so those need no handling.
sed_escape() {
    printf '%s' "$1" | sed 's/[\\&|]/\\&/g'
}

# Echo <file> with every match of each sed pattern replaced by its value, taken
# literally. sed reads its script on stdin: as an argument, any local `ps` would
# read a secret in it.
# Usage: render_template <file> <pattern> <value> [<pattern> <value>...]
render_template() {
    local _file="$1"
    shift
    while [ "$#" -gt 1 ]; do
        printf 's|%s|%s|g\n' "$1" "$(sed_escape "$2")"
        shift 2
    done | sed -f - "$_file"
}

is_truthy() {
    case "$(printf '%s' "$1" | tr '[:upper:]' '[:lower:]')" in
        1|true|yes|on) return 0 ;;
        *) return 1 ;;
    esac
}

sql_escape() {
    printf '%s' "$1" | sed "s/'/''/g"
}

# Deduped, in the given priority order, always ending with "admin".
# Usage: build_candidate_usernames "$EMAIL" "$ADMIN_USER"
build_candidate_usernames() {
    local result="" candidate
    for candidate in "$@"; do
        [ -n "$candidate" ] || continue
        case " $result " in
            *" $candidate "*) ;;
            *) result="${result:+$result }$candidate" ;;
        esac
    done
    [ -n "$result" ] || result="admin"
    case " $result " in
        *" admin "*) ;;
        *) result="$result admin" ;;
    esac
    printf '%s' "$result"
}
