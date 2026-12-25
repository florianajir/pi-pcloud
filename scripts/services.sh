#!/bin/sh
# Manage optional pi-pcloud services through Docker Compose profiles.
#
# Every optional service in compose/*.yaml carries a profile named after itself
# (plus the catch-all "all"); COMPOSE_PROFILES in .env selects which run. An
# empty or missing value means core-only, as in docker compose. Enabled-ness
# is computed with `docker compose config --services` under the current
# selection, which is authoritative and handles coupled profiles (e.g.
# qbittorrent auto-enabling gluetun) for free.
#
# Subcommands:
#   list               List optional services and whether each is enabled
#   enable <service>   Add to COMPOSE_PROFILES, start it, run its init hooks
#   disable <service>  Remove from COMPOSE_PROFILES, stop and remove it
#   prune              Stop and remove what COMPOSE_PROFILES no longer selects;
#                      every start ends with it (scripts/stack-up.sh)
#   config             Interactive picker (scripts/services-picker.py)
#   pick               Same picker, printing the chosen COMPOSE_PROFILES value
#                      instead of applying it (used by install.sh)
#   names              The optional service names, one per line (completion)
#
# enable, disable and config run the hooks scripts/run-hooks.sh declares for the
# services they start, stop or reconfigure, in that file's order (see
# apply_selection). Post-start hooks tolerate failure, as on boot: the others
# still run, and the command then ends by naming the failed ones, with a
# non-zero status.
#
# DRY_RUN=1 prints the docker/hook commands and the would-be .env line
# instead of executing/writing anything. ENV_FILE=<path> (honored by lib.sh)
# points at another env file, mainly for tests; the effective selection is
# always passed to `docker compose up` explicitly so it never depends on
# which .env compose happens to read.
#
# What the Compose files declare and what a selection costs is read and printed
# by scripts/services-catalogue.py.
#
# Host-only: this script is never mounted into containers, so sourcing
# lib.sh is fine here (scripts that backrest mounts must not source it).

set -eu

# shellcheck source=scripts/lib.sh disable=SC1091
. "$(dirname "$0")/lib.sh"

failed_steps=""

# --- Helpers ---

is_dry_run() { [ "${DRY_RUN:-0}" = "1" ]; }

# Every declared profile except the catch-all "all", one per line, sorted.
known_profiles() {
    compose config --profiles | grep -v '^all$' | sort
}

# Services docker compose would run under the given selection.
services_for_profiles() {
    (cd "$PROJECT_DIR" && COMPOSE_PROFILES="$1" docker compose config --services)
}

# in_lines <newline-list> <item>: 0 if <item> is an exact line of the list.
in_lines() {
    printf '%s\n' "$1" | grep -qx "$2"
}

# Rewrite the COMPOSE_PROFILES line. Dry mode prints instead.
write_profiles() {
    if is_dry_run; then
        echo "DRY-RUN: would write to $ENV_FILE: COMPOSE_PROFILES=$1"
        return 0
    fi
    set_env_value COMPOSE_PROFILES "$1" || exit 1
    echo "✏️  Updated COMPOSE_PROFILES in $(basename "$ENV_FILE")"
}

# COMPOSE_PROFILES is written before the hooks run, because a hook may ask
# whether a service is enabled and run-if-enabled.sh reads that from .env. A
# failure after the write therefore leaves the line claiming a service that was
# never started - and since enabled-ness is read back from .env, the next
# `make config` sees nothing left to do. Armed before the write, disarmed once
# the containers are up.
#
# Holds "=<value>" while armed, so an empty selection is still one to put back.
_profiles_backup=""

arm_profiles_rollback() {
    if is_dry_run; then return 0; fi
    _profiles_backup="=$(get_env_value_clean COMPOSE_PROFILES)"
    trap 'rollback_profiles' EXIT INT TERM
}

disarm_profiles_rollback() {
    _profiles_backup=""
    trap - EXIT INT TERM
}

rollback_profiles() {
    _rc="$?"
    trap - EXIT INT TERM
    [ -n "$_profiles_backup" ] || exit "$_rc"
    # A signal caught between two commands leaves $? at the last one's status,
    # usually 0 - and exiting 0 from a run that just undid its own .env write
    # reports the enable as done. Reaching here at all means it was not.
    [ "$_rc" -ne 0 ] || _rc=1
    _previous="${_profiles_backup#=}"
    _profiles_backup=""
    [ "$(get_env_value_clean COMPOSE_PROFILES)" != "$_previous" ] || exit "$_rc"
    if set_env_value COMPOSE_PROFILES "$_previous"; then
        echo "↩️  Restored the previous COMPOSE_PROFILES in $(basename "$ENV_FILE")" >&2
    else
        log_error "could not restore COMPOSE_PROFILES, which was: ${_previous:-<empty>}"
    fi
    exit "$_rc"
}

# `docker compose` with the output held back and replayed only if it fails:
# `stop` and `rm` each draw a progress block and `rm` announces every container
# it is about to remove, which repeats what we just printed ourselves. Dry mode
# prints instead.
run_compose_quiet() {
    if is_dry_run; then
        echo "DRY-RUN: docker compose $*"
        return 0
    fi
    _out="$(compose "$@" 2>&1)" || {
        printf '%s\n' "$_out" >&2
        return 1
    }
}

# `docker compose up` with the selection passed explicitly, so the started
# set never depends on which .env compose reads. Dry mode prints instead.
run_compose_up_with() {
    _sel="$1"
    shift
    if is_dry_run; then
        echo "DRY-RUN: COMPOSE_PROFILES=$_sel docker compose $*"
    else
        (cd "$PROJECT_DIR" && COMPOSE_PROFILES="$_sel" docker compose "$@")
    fi
}

# Elevated, because every other caller of the hooks is root: the systemd unit
# runs them through run-hooks.sh, so what they write under DATA_LOCATION is
# root-owned. Unprivileged, authelia-pre-start.sh fails on its first line -
# "mktemp: cannot create .../secrets/jwt_secret.XXXXXX: Permission denied".
# $SUDO is empty when already root (a root-only image often ships no sudo).
#
# Through `env`, because sudo resets the environment: a hook re-deriving
# PROJECT_DIR and ENV_FILE from its own path would ignore the ENV_FILE this run
# was given, COMPOSE_PROFILES is the selection being applied, and
# SELECTED_SERVICES what it runs, as stack-up.sh exports it. A dry run needs no
# root, since it writes nothing.
# Usage: run_elevated <script> [args...]
run_elevated() {
    _script="$1"
    shift
    _sudo="$SUDO"
    ! is_dry_run || _sudo=""
    $_sudo env "PROJECT_DIR=$PROJECT_DIR" "ENV_FILE=$ENV_FILE" "COMPOSE_PROFILES=$new_profiles" \
        "SELECTED_SERVICES=$(printf '%s\n' "$new_enabled" | tr '\n' ' ')" \
        "$(script_interpreter "$_script")" "$PROJECT_DIR/scripts/$_script" "$@"
}

# run-hooks.sh over the entries gated on <words>, in its order; a dry run asks
# it to name them instead.
# Usage: run_hooks <phase> <mode> <words>
run_hooks() {
    set -- "$1" "$2" --only "$3"
    ! is_dry_run || set -- "$@" --dry-run
    run_elevated run-hooks.sh "$@"
}

# Runs past a failed hook, as the boot does after the start, and keeps the
# names of the failed ones for report_failed_steps.
# Usage: run_hooks_keep_going <phase> <words>
run_hooks_keep_going() {
    _failed="$(run_hooks "$1" keep-going "$2")" ||
        failed_steps="$failed_steps ${_failed:-run-hooks.sh}"
}

# A tolerated failure is one warning line among the hooks' own output, and a
# closing "✅" would report a service whose bootstrap died half-way as enabled.
# So the command ends on the failure, non-zero. What it changed stands: the
# hooks are idempotent, so running it again finishes the job.
report_failed_steps() {
    [ -n "$failed_steps" ] || return 0
    echo "⚠️  $1, but these steps failed:$failed_steps" >&2
    echo "   Their output is above. Fix the cause, then run the same command again." >&2
    exit 1
}

# The assistant's memory lives in OpenClaw's volume, and Forgejo holds a copy
# that scripts/openclaw-sync.py keeps in step every quarter hour while Forgejo
# runs. A change to Forgejo runs that pass at once instead: right after Forgejo
# starts, which provisions the assistant there if it never was and pushes what
# was written meanwhile, and right before it stops, so what was edited there
# since the last pass is in the volume when it goes.
#
# $1 is the services being started or stopped.
sync_assistant_memory() {
    case " $1 " in
        *" forgejo "*) ;;
        *) return 0 ;;
    esac
    in_lines "$new_enabled" openclaw || return 0
    if is_dry_run; then
        echo "DRY-RUN: openclaw-sync.py"
        return 0
    fi
    log "Syncing the assistant's memory with Forgejo..."
    if ! run_elevated openclaw-sync.py; then
        log_warn "openclaw-sync.py failed (continuing)"
        failed_steps="$failed_steps openclaw-sync.py"
    fi
}

# Their containers only: `rm` without -v keeps every volume.
# Usage: remove_services <services>
remove_services() {
    # shellcheck disable=SC2086 # service names, split on purpose
    run_compose_quiet stop $1
    # shellcheck disable=SC2086 # service names, split on purpose
    run_compose_quiet rm -f $1
}

# The services whose hooks re-run though they neither start nor stop: the
# enabled ones whose pi-pcloud.reconfigure-on label names one of $1, the
# services that do. OpenClaw's pre-start renders maigret's tool only while
# maigret runs, and its bootstrap restarts the gateway onto the new render.
dependents_of() {
    run_script services-catalogue.py dependents "$1" "$new_enabled"
}

# The optional services of <list> that <other> lacks, as " a b". Both lists are
# newline-separated.
# Usage: optional_only_in <list> <other>
optional_only_in() {
    printf '%s\n' "$known" | grep -xF "$1" | grep -vxF "$2" | sed 's/^/ /' | tr -d '\n'
}

# Apply a new COMPOSE_PROFILES, the one way enable, disable and config change
# the selection. What starts and stops is the difference between the services
# compose runs before and after it, so a dependency started through another
# service's profile (gluetun under qbittorrent) comes and goes with that
# service, and keeps running while an enabled one still starts it.
#
# The hooks are those scripts/run-hooks.sh gates on the services that change,
# in its order. Before the start: their pre-start hooks, blocking as on boot,
# and the @enable ones. After it and before the stop: the rest, so a dependent
# drops what it used of a service before that service goes.
#
# enable and disable pass as <enabled-before> what runs with the service they
# name off, or on, whatever .env says: a second run of the same command then does
# all of the first, and finishes one that failed half-way. Sets new_enabled,
# newly_on and newly_off for report_selection.
# Usage: apply_selection <profiles> <enabled-before>
apply_selection() {
    new_profiles="$1"
    if [ "$(get_env_value_clean COMPOSE_PROFILES)" != "$new_profiles" ]; then
        arm_profiles_rollback
        write_profiles "$new_profiles"
    fi

    # A selection compose refuses would also fail the next boot's `up`, so it is
    # put back rather than kept, even on a disable.
    new_enabled="$(services_for_profiles "$new_profiles")" ||
        die "docker compose refuses COMPOSE_PROFILES=$new_profiles; nothing was changed"
    newly_on="$(optional_only_in "$new_enabled" "$2")"
    newly_off="$(optional_only_in "$2" "$new_enabled")"

    if [ -n "$newly_on" ]; then
        run_hooks pre-start blocking "@enable$newly_on" ||
            die "a pre-start hook failed; nothing was started"
        run_hooks_keep_going post-start @enable
        echo "🚀 Starting$newly_on..."
        # shellcheck disable=SC2086 # service names, split on purpose
        run_compose_up_with "$new_profiles" up -d $newly_on
    fi
    disarm_profiles_rollback
    [ -n "$newly_on$newly_off" ] || return 0

    _dependents="$(dependents_of "$newly_on $newly_off")"
    [ -z "$newly_on$_dependents" ] || echo "🔧 Configuring$newly_on$_dependents..."
    if [ -n "$_dependents" ]; then
        run_hooks_keep_going pre-start "$_dependents"
        # An env_file is frozen when its container is created: `up` recreates the
        # dependents whose hooks changed one, after their dependencies, since
        # AIOStreams looks for Prowlarr only as it starts. A failure is
        # tolerated, so that a disable still stops its service.
        # shellcheck disable=SC2086 # service names, split on purpose
        run_compose_up_with "$new_profiles" up -d $_dependents ||
            failed_steps="$failed_steps docker compose up -d$_dependents"
    fi
    run_hooks_keep_going post-start "$newly_on $_dependents @change"
    sync_assistant_memory "$newly_on $newly_off"

    if [ -n "$newly_off" ]; then
        echo "🛑 Stopping and removing$newly_off..."
        remove_services "$newly_off"
    fi
}

# The closing lines: what changed and what it costs, then any failed hook.
# Usage: report_selection [<label>]
report_selection() {
    _label="${1:-Applied${newly_on:+ · enabled:$newly_on}${newly_off:+ · disabled:$newly_off}}"
    [ -n "$newly_on$newly_off" ] ||
        _label="No service changes (COMPOSE_PROFILES=${new_profiles:-<empty: core only>})"
    [ -n "$failed_steps" ] || echo "✅ $_label"
    run_script services-catalogue.py report "$new_enabled" "$newly_on" "$newly_off"
    report_failed_steps "$_label"
}

# Validate the service argument; on failure print usage plus the valid list.
validate_service() {
    _svc="$1"
    _cmd="$2"
    _known="$3"
    if [ -z "$_svc" ]; then
        echo "❌ Usage: pi-pcloud $_cmd <service> (or make $_cmd <service>). Valid services:" >&2
        printf '%s\n' "$_known" | sed 's/^/  - /' >&2
        exit 1
    fi
    if ! in_lines "$_known" "$_svc"; then
        echo "❌ Unknown service '$_svc'. Valid services:" >&2
        printf '%s\n' "$_known" | sed 's/^/  - /' >&2
        exit 1
    fi
}

# Runs the picker over the current selection and prints the COMPOSE_PROFILES
# value it produced (empty means core services only). Status: 0 printed,
# 1 cancelled, 2 no picker available here. Shared with install.sh through the
# `pick` subcommand, so a fresh install and `make config` offer the same list,
# nesting and linked toggling.
pick_profiles() {
    _enabled="$1"
    # A terminal must exist, but it need not be our stdin or stdout: the value
    # travels through this function's stdout (install.sh captures it) and the
    # installer itself may be running from `curl | sh`, where stdin is the
    # script. The picker is wired to /dev/tty for both directions below.
    { true </dev/tty; } 2>/dev/null || return 2
    command -v python3 >/dev/null 2>&1 || return 2

    # Files, not a pipe: the picker takes over the terminal. It lists no always-on
    # service, so their three figures, the floor of its totals, go with the rows.
    _rows="$(mktemp)"
    _picked="$(mktemp)"
    _core="$(run_script services-catalogue.py picker-rows "$_enabled" "$_rows")" || {
        rm -f "$_rows" "$_picked"
        return 2
    }
    _known="$(cut -d: -f1 "$_rows" | sort)"
    # shellcheck disable=SC2086 # three numbers, split into three arguments on purpose
    if ! run_script services-picker.py "$_rows" "$_picked" $_core \
        </dev/tty >/dev/tty; then
        rm -f "$_rows" "$_picked"
        return 1
    fi
    _selection="$(sort -u "$_picked")"
    rm -f "$_rows" "$_picked"

    # Everything ticked is written as "all", so a service added by a later
    # update is enabled too instead of silently missing from an explicit list.
    if [ "$(printf '%s\n' "$_selection" | grep -v '^$' | sort)" = "$_known" ]; then
        echo all
    else
        printf '%s\n' "$_selection" | grep -v '^$' | paste -sd, - || true
    fi
}

# The tick state a picker run should start from: what is enabled today.
current_enabled() {
    services_for_profiles "$(get_env_value_clean COMPOSE_PROFILES)"
}

# --- Subcommands ---

cmd_list() {
    require_env_file
    profiles="$(get_env_value_clean COMPOSE_PROFILES)"
    echo "🧩 Optional services (COMPOSE_PROFILES=${profiles:-<empty: core only>})"
    enabled="$(services_for_profiles "$profiles")"
    run_script services-catalogue.py list "$enabled"
}

# A COMPOSE_PROFILES value without <service>, "all" written out first.
# Usage: profiles_without <profiles> <service>
profiles_without() {
    _list="$1"
    [ "$_list" != all ] || _list="$known"
    printf '%s\n' "$_list" | tr ',' '\n' | grep -vx "$2" | paste -sd, - || true
}

cmd_enable() {
    svc="${1:-}"
    require_env_file
    known="$(known_profiles)"
    validate_service "$svc" enable "$known"
    current="$(get_env_value_clean COMPOSE_PROFILES)"
    case ",$current," in
        ,all,) new=all; echo "ℹ️  COMPOSE_PROFILES=all: every service is already enabled" ;;
        ,,) new="$svc" ;;
        *",$svc,"*) new="$current"; echo "ℹ️  $svc already in COMPOSE_PROFILES" ;;
        *) new="$current,$svc" ;;
    esac
    # Assigned, not passed inline: an argument would hide a render that failed. The
    # service itself is dropped, so one another profile starts is applied again too.
    was_enabled="$(services_for_profiles "$(profiles_without "$new" "$svc")")"
    apply_selection "$new" "$(printf '%s\n' "$was_enabled" | grep -vx "$svc")"
    report_selection "$svc enabled"
}

cmd_disable() {
    svc="${1:-}"
    require_env_file
    known="$(known_profiles)"
    validate_service "$svc" disable "$known"
    current="$(get_env_value_clean COMPOSE_PROFILES)"
    [ "$current" != all ] ||
        echo "ℹ️  COMPOSE_PROFILES was 'all' (= everything enabled): writing the explicit list first"
    new="$(profiles_without "$current" "$svc")"
    [ -n "$new" ] || echo "⚠️  COMPOSE_PROFILES is now empty: only core services will run"
    was_enabled="$(services_for_profiles "${new:+$new,}$svc")"
    apply_selection "$new" "$was_enabled"
    if in_lines "$new_enabled" "$svc"; then
        echo "ℹ️  $svc keeps running: an enabled service's profile still starts it"
    fi
    report_selection "$svc disabled"
}

# A service taken out of COMPOSE_PROFILES by hand keeps its containers: to
# compose, a profile that is off makes no orphan. The start that calls this has
# just run every hook for the new selection; only the removal is left.
cmd_prune() {
    present="$(compose_containers '{{.Label "com.docker.compose.service"}}')" ||
        die "docker did not list the containers; nothing was removed"
    selected="$(selected_services)" && [ -n "$selected" ] ||
        die "docker compose did not list the selected services; nothing was removed"
    # Usually nothing, known without rendering the project again.
    leftover="$(printf '%s\n' "$present" | grep . | grep -vxF "$selected")" || return 0

    # Read again, for a service enabled while the start ran.
    new_profiles="$(get_env_value_clean COMPOSE_PROFILES)"
    new_enabled="$(services_for_profiles "$new_profiles")" ||
        die "docker compose refuses COMPOSE_PROFILES=$new_profiles; nothing was removed"
    known="$(known_profiles)"
    newly_off="$(optional_only_in "$leftover" "$new_enabled")"
    [ -n "$newly_off" ] || return 0

    # A lost line or a typo would stop services in use. Split as compose does, on
    # commas alone: to it, "kavita openclaw" is one profile that selects nothing.
    names="$(printf '%s\n' "$new_profiles" | tr ',' '\n' |
        sed 's/^[[:space:]]*//; s/[[:space:]]*$//' | grep .)" || true
    unknown="$(printf '%s\n' "$names" | grep -vxF "$known" | paste -sd, -)"
    if [ -z "$names" ] || [ -n "$unknown" ]; then
        log_warn "COMPOSE_PROFILES is empty or names unknown services${unknown:+ ($unknown)}, so what it leaves out stays:$newly_off (make disable <name> removes one)"
        return 0
    fi

    sync_assistant_memory "$newly_off"

    # The renders and the sync took a while: a `make enable` may have run meanwhile.
    if [ "$(get_env_value_clean COMPOSE_PROFILES)" != "$new_profiles" ]; then
        log "COMPOSE_PROFILES has just changed; the next start removes what it leaves out"
        return 0
    fi

    log "Removing$newly_off: no longer in COMPOSE_PROFILES (the data stays)"
    remove_services "$newly_off"
}

# Print the COMPOSE_PROFILES value the user picks, and nothing else, so
# install.sh can offer the same screen while owning its own .env writing.
cmd_pick() {
    require_env_file
    _value="$(pick_profiles "$(current_enabled)")" || return "$?"
    printf '%s\n' "$_value"
}

# The declared profiles again, off the files this time: completion asks on every
# Tab, and compose takes about a second to load the project. Every profiles list
# is on one line (tests/compose-invariants.py).
cmd_names() {
    sed -n 's/^ *profiles: *\[\(.*\)\].*/\1/p' "$PROJECT_DIR"/compose/*.yaml |
        tr -d '" ' | tr ',' '\n' | grep -vx all | sort -u
}

cmd_config() {
    require_env_file
    known="$(known_profiles)"
    old_enabled="$(current_enabled)"

    # `|| rc=$?` keeps set -e out of it: a cancelled picker is a normal outcome.
    rc=0
    picked="$(pick_profiles "$old_enabled")" || rc="$?"
    case "$rc" in
        1)
            echo "Cancelled — no changes."
            return 0
            ;;
        2)
            echo "❌ 'config' needs an interactive terminal and python3 (shipped with" >&2
            echo "   Raspberry Pi OS). Use 'make enable s=<service>' /" >&2
            echo "   'make disable s=<service>' instead." >&2
            exit 1
            ;;
    esac
    [ -n "$picked" ] || echo "⚠️  Nothing selected: COMPOSE_PROFILES will be empty — only core services will run"
    apply_selection "$picked" "$old_enabled"
    report_selection
}

# --- Main ---

usage() {
    echo "Usage: services.sh {list|enable <service>|disable <service>|prune|config|pick|names}" >&2
}

# One read of the Compose files, for the commands that ask for them several times.
share_catalogue() {
    SERVICES_CATALOGUE="$(run_script services-catalogue.py dump)"
    export SERVICES_CATALOGUE
}

cmd="${1:-}"
if [ "$#" -gt 0 ]; then shift; fi
case "$cmd" in
    list) cmd_list ;;
    enable) share_catalogue; cmd_enable "${1:-}" ;;
    disable) share_catalogue; cmd_disable "${1:-}" ;;
    prune) cmd_prune ;;
    config) share_catalogue; cmd_config ;;
    pick) cmd_pick ;;
    names) cmd_names ;;
    *) usage; exit 1 ;;
esac
