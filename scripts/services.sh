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
# $1 is the services being started or stopped, the rest goes to the script,
# whose status this returns.
sync_assistant_memory() {
    case " $1 " in
        *" forgejo "*) ;;
        *) return 0 ;;
    esac
    in_lines "$new_enabled" openclaw || return 0
    shift
    if is_dry_run; then
        echo "DRY-RUN: openclaw-sync.py${*:+ $*}"
        return 0
    fi
    log "Syncing the assistant's memory with Forgejo..."
    run_elevated openclaw-sync.py "$@"
}

# Their containers only: `rm` without -v keeps every volume. Not `rm -sf`: alone,
# `rm` leaves a service that was started again during the stop.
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
    _changed=" $1 "
    for _dep in $(compose_rows | awk -F'|' -v changed="$_changed" '
        {
            n = split($10, on, " ")
            for (i = 1; i <= n; i++)
                if (index(changed, " " on[i] " ")) { print $4; break }
        }'); do
        case "$_changed" in
            *" $_dep "*) continue ;;
        esac
        in_lines "$new_enabled" "$_dep" || continue
        printf ' %s' "$_dep"
    done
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
    sync_assistant_memory "$newly_on $newly_off" || {
        log_warn "openclaw-sync.py failed (continuing)"
        failed_steps="$failed_steps openclaw-sync.py"
    }

    if [ -n "$newly_off" ]; then
        echo "🛑 Stopping and removing$newly_off..."
        remove_services "$newly_off"
    fi
}

# The closing lines: what changed and what it costs, then any failed hook.
# Usage: report_selection [<label>]
report_selection() {
    if [ -z "$newly_on$newly_off" ]; then
        echo "✅ No service changes (COMPOSE_PROFILES=${new_profiles:-<empty: core only>})"
        ram_note "$new_enabled"
        return 0
    fi
    _label="${1:-}"
    [ -n "$_label" ] ||
        _label="Applied${newly_on:+ · enabled:$newly_on}${newly_off:+ · disabled:$newly_off}"
    [ -n "$failed_steps" ] || echo "✅ $_label"
    change_note "$newly_on" "$newly_off"
    ram_note "$new_enabled"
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

# --- Checklist layout ---

# One record per service in compose/*.yaml, pipe-separated, in the order the
# files are read:
#   <section>|<root>|<child>|<name>|<companion-of>|<needs>|<description>|
#   <ram-mib>|<optional>|<reconfigure-on>
# config_rows below turns the optional ones into the picker's rows;
# always_on_ram_mib sums the rest. Everything comes out of compose/*.yaml, so
# neither can drift from the stack:
#   homepage.group=            the section the service is listed under
#   pi-pcloud.companion-of=    the service it is pointless without, which is
#                              what the picker draws it indented beneath
#   pi-pcloud.reconfigure-on=  services whose enabling or disabling changes
#                              what this one's hooks write (openclaw renders
#                              maigret's tool only while maigret runs), so they
#                              re-run its hooks; space-separated
#   homepage.description=      the one-line description shown beside it;
#   pi-pcloud.description=     the same, on a service with no dashboard tile:
#                              Homepage logs an error on every page load for a
#                              container whose homepage.* labels lack a name
#                              and a group
#   profiles:                 a service listing others in its own profile list
#                              is a dependency they cannot run without (gluetun
#                              for the containers sharing its network
#                              namespace), reported as <needs>. A service with
#                              no profiles list at all is core: it runs whatever
#                              the selection says, which is <optional>=0
#   mem_limit:                 the memory ceiling, in MiB, shown beside the
#                              service and summed into the picker's header
# The companion and the profile list are different relations on purpose:
# qbittorrent needs gluetun but is a service in its own right, listed under
# Download, while aiometadata only makes sense under aiostreams. Both propagate when a
# box is toggled; only companion-of nests. A service with no section label
# borrows its companion, else "Other".
compose_rows() {
    awk '
        function mib(line,   value) {
            value = line
            sub(/^[^:]*:[ \t]*/, "", value)
            sub(/[ \t].*$/, "", value)
            gsub(/"/, "", value)
            if (value ~ /[gG]$/) return int((value + 0) * 1024)
            if (value ~ /[mM]$/) return int(value + 0)
            if (value ~ /[kK]$/) return int((value + 0) / 1024)
            return int((value + 0) / 1048576)
        }
        /^services:[ \t]*$/ { in_services = 1; next }
        /^[A-Za-z0-9_-]+:/ {
            if (in_services) collect()
            in_services = 0
            next
        }
        !in_services { next }
        /^  [A-Za-z0-9_-]+:[ \t]*$/ {
            collect()
            svc = $0
            gsub(/[ :]/, "", svc)
            next
        }
        /^[ \t]+profiles:/ { profiles = $0; next }
        /^[ \t]+mem_limit:/ { mem = mib($0); next }
        /homepage\.group=/ {
            group = $0
            sub(/.*homepage\.group=/, "", group)
            sub(/"[ \t]*$/, "", group)
            next
        }
        /(homepage|pi-pcloud)\.description=/ {
            desc = $0
            sub(/.*(homepage|pi-pcloud)\.description=/, "", desc)
            sub(/"[ \t]*$/, "", desc)
            gsub(/\|/, "/", desc)
            next
        }
        /pi-pcloud\.companion-of=/ {
            companion = $0
            sub(/.*pi-pcloud\.companion-of=/, "", companion)
            sub(/"[ \t]*$/, "", companion)
            next
        }
        /pi-pcloud\.reconfigure-on=/ {
            reconfigure = $0
            sub(/.*pi-pcloud\.reconfigure-on=/, "", reconfigure)
            sub(/"[ \t]*$/, "", reconfigure)
            next
        }
        END {
            collect()
            for (i = 1; i <= n; i++) {
                cnt = split(prof[i], part, ",")
                for (j = 1; j <= cnt; j++)
                    if (part[j] != "" && part[j] != "all" && part[j] != name[i])
                        needs[part[j]] = needs[part[j]] " " name[i]
            }
            for (i = 1; i <= n; i++) {
                g = grp[i]
                if (g == "" && comp[i] != "")
                    for (k = 1; k <= n; k++)
                        if (name[k] == comp[i] && grp[k] != "") g = grp[k]
                if (g == "") g = "Other"
                section[name[i]] = g
            }
            for (i = 1; i <= n; i++) {
                root = comp[i] != "" ? comp[i] : name[i]
                child = comp[i] != "" ? 1 : 0
                sub(/^ /, "", needs[name[i]])
                # A sidecar carries no dashboard description of its own; saying
                # what it runs with beats an empty column.
                text = info[i] != "" ? info[i] : (comp[i] != "" ? "runs with " comp[i] : "")
                printf "%s|%s|%d|%s|%s|%s|%s|%d|%d|%s\n", section[name[i]], root, child, name[i], comp[i], needs[name[i]], text, ram[i], optional[i], reconf[i]
            }
        }
        function collect() {
            if (svc != "") {
                n++
                name[n] = svc
                grp[n] = group
                comp[n] = companion
                info[n] = desc
                ram[n] = mem
                p = profiles
                sub(/^[^[]*\[/, "", p)
                sub(/\].*$/, "", p)
                gsub(/["\t ]/, "", p)
                prof[n] = p
                optional[n] = profiles != "" ? 1 : 0
                reconf[n] = reconfigure
            }
            svc = ""; profiles = ""; group = ""; companion = ""; desc = ""; reconfigure = ""
            mem = 0
        }
    ' "$PROJECT_DIR"/compose/*.yaml
}

# What ram-usage.sh has recorded for each service on this host, as
# "<service> <held-mib> <peak-mib>". Empty when nothing has ever been measured
# here, which is the state a fresh install stays in until the first command
# that reads the cgroups.
observed_mib() {
    run_script ram-usage.sh observed 2>/dev/null || true
}

# One row per optional service, as
# "<service>:<section>:<companion-of>:<needs>:<ram-mib>:<held-mib>:<peak-mib>:<description>"
# (description last, so a colon inside it survives), ordered by section.
# Sorting goes through sort(1) because mawk has no asort. Fields are
# colon-separated, not tab-separated: `read` folds runs of IFS whitespace, which
# would swallow the empty fields a row carries.
#
# held and peak are 0 for a service this host has never run, which is exactly
# the case the ceiling was always the only answer for.
config_rows() {
    _observed="$(observed_mib)"
    compose_rows \
        | awk -F'|' '$9 == 1' \
        | sort -t'|' -k1,1 -k2,2 -k3,3n -k4,4 \
        | awk -F'|' -v observed="$_observed" '
            BEGIN {
                n = split(observed, line, "\n")
                for (i = 1; i <= n; i++)
                    if (split(line[i], f, " ") >= 3) {
                        held[f[1]] = f[2] + 0
                        peak[f[1]] = f[3] + 0
                    }
            }
            {
                printf "%s:%s:%s:%s:%s:%d:%d:%s\n",
                    $4, ($3 == 0 ? $1 : ""), $5, $6, $8, held[$4], peak[$4], $7
            }'
}

# The ceilings of the services the picker never lists, because they run whatever
# it is told: Traefik, Authelia, Postgres, Pi-hole and the rest. Counted into
# every total, since they are what the optional ones are picked on top of.
always_on_ram_mib() {
    compose_rows | awk -F'|' '$9 == 0 { total += $8 } END { print total + 0 }'
}

# The measured side of it: what those same always-on services were last
# recorded holding, and their peaks, as "<held> <peak>" in MiB. The picker needs
# both floors or its two header lines count different populations - ceilings for
# the whole stack against measurements for the optional half of it.
always_on_observed_mib() {
    _core="$(compose_rows | awk -F'|' '$9 == 0 { print $4 }')"
    observed_mib | awk -v core="$_core" '
        BEGIN { n = split(core, part, "\n"); for (i = 1; i <= n; i++) on[part[i]] = 1 }
        $1 in on { held += $2; peak += $3 }
        END { printf "%d %d\n", held + 0, peak + 0 }'
}

# MemTotal, MemAvailable, SwapTotal and SwapFree in MiB, in that order; four
# zeroes when /proc/meminfo cannot be read (no /proc, another kernel). One
# reader for all four: they are only ever wanted together.
host_mem_mib() {
    awk '
        /^MemTotal:/     { total = $2 }
        /^MemAvailable:/ { avail = $2 }
        /^SwapTotal:/    { swtotal = $2 }
        /^SwapFree:/     { swfree = $2 }
        END {
            printf "%d %d %d %d\n",
                total / 1024, avail / 1024, swtotal / 1024, swfree / 1024
        }
    ' /proc/meminfo 2>/dev/null || echo "0 0 0 0"
}

# What the running containers of this project hold right now, in MiB, and how
# many of them there are. "0 0" whenever nothing can be measured - no Docker, a
# stopped stack, a kernel without cgroup v2 - which is what ram_note branches
# on rather than testing any of those conditions itself.
#
# `record` rather than `snapshot`: the same reading, filed on the way past. This
# is what keeps the picker supplied, since every `make services`, `enable` and
# `disable` comes through here and the cache is the only thing that can put a
# number beside a service that is currently off.
measured_mib() {
    run_script ram-usage.sh record 2>/dev/null \
        | awk 'NF >= 2 { held += $2; n++ } END { printf "%d %d\n", held / 1048576, n + 0 }'
}

# What a selection costs, in one or two lines.
#
# The declared ceilings are the only figure this had for a long time, and on
# their own they answer nothing: the shipped default declares 34G on a 16G host
# and holds 8.5G of it, so the total barely moves when a service is toggled and
# matches nothing the user can see in `free -h`. They stay - they are the only
# number that responds to the selection at all, and the only one available
# before a single container has ever run - but with what the stack actually
# holds beside them whenever that can be read.
#
# Ceilings, not usage, and the difference is the whole point of the wording. The
# stack ships overcommitted on purpose (docs/ARCHITECTURE.md, "Rationing CPU and
# memory"): a limit is what a service may take when it misbehaves, not what it
# holds. So the unmeasured warning is not at 1x, which any interesting selection
# crosses on a Pi, but past RAM_RATIO_WARN - more ceiling than the machine the
# stack was tuned for was ever asked to carry.
RAM_RATIO_WARN=2.5
# Measured, there is a better question than the ratio: how much room is left.
# Below this share of MemTotal, the next service enabled is paid for in swap.
RAM_FREE_WARN_PCT=15

ram_note() {
    _picked_ram="$(config_rows | awk -F: -v list="$1" '
        BEGIN { n = split(list, part, "\n"); for (i = 1; i <= n; i++) on[part[i]] = 1 }
        $1 in on { total += $5 }
        END { print total + 0 }')"
    # LC_ALL=C: awk formats %.1f through the locale, and a fr_FR host would
    # print "2,3x" where the picker beside it prints "2.3x".
    #
    # Both readers hand over space-separated fields for awk to split, rather
    # than one command substitution per figure: six of those to print two lines
    # is how a display line starts costing more than what it displays.
    LC_ALL=C awk -v picked="$_picked_ram" -v core="$(always_on_ram_mib)" \
        -v warn="$RAM_RATIO_WARN" -v freewarn="$RAM_FREE_WARN_PCT" \
        -v mem="$(host_mem_mib)" -v measured="$(measured_mib)" '
        function human(mib) {
            return mib >= 1024 ? sprintf("%.1fG", mib / 1024) : sprintf("%dM", mib)
        }
        BEGIN {
            split(mem, m, " ")
            ram = m[1]; avail = m[2]; swap_total = m[3]; swap_free = m[4]
            split(measured, d, " ")
            held = d[1]; running = d[2]
            total = picked + core

            if (running > 0 && ram > 0) {
                line = sprintf("🧠 RAM %s held by %d container%s · %s free of %s",
                    human(held), running, (running == 1 ? "" : "s"),
                    human(avail), human(ram))
                if (swap_total > 0)
                    line = line sprintf(" · swap %s of %s",
                        human(swap_total - swap_free), human(swap_total))
                print line
                # The verdict is conditional, unlike the figure: a selection
                # whose ceilings fit under MemTotal is not overcommitted, and
                # printing that it is by design is how the line stops being
                # read on the one host where it would have meant something.
                printf "   ceilings %s for this selection — %.1fx the host%s\n",
                    human(total), total / ram,
                    (total > ram ? ", overcommitted by design" : ", fits even if all peak")
                if (avail * 100 >= ram * freewarn) exit
                printf "⚠️  Only %s free: the next service enabled is paid for in swap.\n", human(avail)
                printf "   `make doctor` says which ceilings are already binding.\n"
                exit
            }

            # Nothing running to measure - a fresh install, a stopped stack, a
            # host without Docker. The declared total is all there is.
            if (ram <= 0) {
                printf "🧠 RAM ceilings %s (always-on core included)\n", human(total)
                exit
            }
            printf "🧠 RAM ceilings %s of %s RAM — %.1fx (always-on core included)\n",
                human(total), human(ram), total / ram
            if (total / ram <= warn) exit
            printf "⚠️  More ceiling than this host was built to carry. Untick a heavy\n"
            printf "   service (make config) or expect swapping when several peak together.\n"
        }'
}

# What a change just cost, one line per service that moved.
#
# The totals ram_note prints barely react to it - one service in forty is a
# rounding error on a 34G ceiling total and on an 8.5G measured one alike - so
# the figure that answers "what did I just do" is the delta, and it has to be
# per service to be one. The measured column is whatever ram-usage.sh last
# recorded here, which is also the only number available for a service that has
# just been switched off and has no cgroup left to read.
change_note() {
    _on="${1:-}"
    _off="${2:-}"
    [ -n "$_on$_off" ] || return 0
    # LC_ALL=C, as in ram_note: %.1f goes through the locale.
    config_rows | LC_ALL=C awk -F: -v on="$_on" -v off="$_off" '
        function human(mib) {
            return mib >= 1024 ? sprintf("%.1fG", mib / 1024) : sprintf("%dM", mib)
        }
        BEGIN {
            n = split(on, part, " ")
            for (i = 1; i <= n; i++) if (part[i] != "") sign[part[i]] = "+"
            n = split(off, part, " ")
            for (i = 1; i <= n; i++) if (part[i] != "") sign[part[i]] = "-"
        }
        $1 in sign {
            printf "   %s %-24s %6s ceiling · %s\n", sign[$1], $1, human($5),
                ($6 > 0 ? human($6) " measured here" : "never run on this host")
        }'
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

    # The picker only chooses: it reads
    # "service:section:parent:needs:ram:held:peak:state:description"
    # rows and writes back the services that stay ticked. Files, not a pipe,
    # because it takes over the terminal (see scripts/services-picker.py). The
    # always-on ceilings go with them, since the picker lists none of those
    # services and they are what the selection is stacked on top of.
    _rows="$(mktemp)"
    _picked="$(mktemp)"
    _known="$(known_profiles)"
    while IFS=: read -r _svc _section _parent _needs _ram _held _peak _desc; do
        [ -n "$_svc" ] || continue
        in_lines "$_known" "$_svc" || continue
        if in_lines "$_enabled" "$_svc"; then
            _state=on
        else
            _state=off
        fi
        printf '%s:%s:%s:%s:%s:%s:%s:%s:%s\n' \
            "$_svc" "$_section" "$_parent" "$_needs" "$_ram" \
            "$_held" "$_peak" "$_state" "$_desc" >>"$_rows"
    done <<EOF
$(config_rows)
EOF
    if [ ! -s "$_rows" ]; then
        rm -f "$_rows" "$_picked"
        echo "❌ No optional services declared in compose/*.yaml" >&2
        return 2
    fi
    _core_observed="$(always_on_observed_mib)"
    # shellcheck disable=SC2086 # two numbers, split into two arguments on purpose
    if ! python3 "$PROJECT_DIR/scripts/services-picker.py" "$_rows" "$_picked" \
        "$(always_on_ram_mib)" $_core_observed </dev/tty >/dev/tty; then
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
    known="$(known_profiles)"
    enabled="$(services_for_profiles "$profiles")"
    for svc in $known; do
        if in_lines "$enabled" "$svc"; then
            printf '  ✅ %s enabled\n' "$svc"
        else
            printf '  ⛔ %s disabled\n' "$svc"
        fi
    done
    ram_note "$enabled"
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

# Sets new_profiles and new_enabled from the COMPOSE_PROFILES line.
read_selection() {
    new_profiles="$(get_env_value_clean COMPOSE_PROFILES)"
    new_enabled="$(services_for_profiles "$new_profiles")" ||
        die "docker compose refuses COMPOSE_PROFILES=$new_profiles; nothing was removed"
}

# Take <services>, one per line, out of newly_off.
keep_services() {
    # shellcheck disable=SC2086 # service names, split on purpose
    newly_off="$(optional_only_in "$(printf '%s\n' $newly_off)" "$1")"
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
    read_selection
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

    # Nobody watches a start, so Forgejo goes only once what was edited there is in
    # the assistant's memory. Unless it is stopped, by a removal cut short before
    # its `rm` for one: no later start could sync it either, and its data stays.
    states="$(compose_containers '{{.Label "com.docker.compose.service"}}:{{.State}}')" ||
        die "docker did not list the containers; nothing was removed"
    in_lines "$states" forgejo:exited || sync_assistant_memory "$newly_off" --strict || {
        log_warn "forgejo stays: the assistant's memory could not be synced with it. The next start tries again (make disable forgejo removes it anyway)"
        keep_services forgejo
    }

    # The renders and the sync took a while: keep what was enabled meanwhile.
    while [ "$(get_env_value_clean COMPOSE_PROFILES)" != "$new_profiles" ]; do
        read_selection
        keep_services "$new_enabled"
    done
    [ -n "$newly_off" ] || return 0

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

# Just the service names, one per line: read straight out of compose/*.yaml with
# no docker call, so shell completion stays instant.
cmd_names() {
    config_rows | cut -d: -f1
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

cmd="${1:-}"
if [ "$#" -gt 0 ]; then shift; fi
case "$cmd" in
    list) cmd_list ;;
    enable) cmd_enable "${1:-}" ;;
    disable) cmd_disable "${1:-}" ;;
    prune) cmd_prune ;;
    config) cmd_config ;;
    pick) cmd_pick ;;
    names) cmd_names ;;
    *) usage; exit 1 ;;
esac
