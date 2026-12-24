#!/bin/sh
# Post-start: claim the Trilium instance, point its AI assistant at
# agentgateway, turn its MCP server on, and mint the ETAPI token agentgateway
# needs to reach it.
#
# `aiEnabled`, `mcpEnabled` and `llmProviders` are database options with no
# environment equivalent, and `PUT /api/options` wants a session cookie plus a
# CSRF token. `POST /login` redirects to Authelia once SSO is enrolled, so the
# only window in which this can be automated is before that - hence claiming
# the instance with ${PASSWORD} rather than waiting for the owner, which also
# closes the first-run land-grab. See docs/AI.md and docs/SECURITY.md.
#
# A post-start hook (scripts/run-hooks.sh). Idempotent.

set -eu

# shellcheck source=scripts/lib.sh disable=SC1091
. "$(dirname "$0")/lib.sh"

TRILIUM_URL="${TRILIUM_URL:-http://trilium:8080}"
AGENTGATEWAY_URL="${AGENTGATEWAY_URL:-http://agentgateway:4000}"

# The provider config id written into `llmProviders`. Stable, because it is the
# key the option is matched on: changing it would add a second provider card
# rather than update this one.
PROVIDER_ID="agentgateway"

# --- Reading Trilium's state ---

setup_status() {
    docker_curl "$TRILIUM_URL/api/setup/status" 2>/dev/null
}

# Create the document if there is none, then set the owner password if none is
# set. Deliberately not gated on `hasExistingData`: that flag means "a database
# was already here at boot", not "has notes", and reads false against a
# populated instance. The real guards are upstream - checkAppNotInitialized and
# checkPasswordNotSet.
claim_instance() {
    local status="" password=""

    status="$(setup_status)" || {
        log_error "Trilium did not answer /api/setup/status"
        return 1
    }

    # The only destructive call here - new-document runs discardExistingData()
    # first - so it is reached only when Trilium reports no schema at all.
    #
    # ?skipDemoDb drops the 177-note "Trilium Demo" tree; the built-in help
    # subtree is separate and stays. Its *value* is never read (upstream tests
    # `!== undefined`), so `=false` would skip the demo too - not a boolean.
    # `= false`, not `!= true`: an unparseable or renamed field yields neither,
    # and `!= true` sent *that* down the discardExistingData() path against a
    # populated instance, with only upstream's checkAppNotInitialized between it
    # and the notes.
    if [ "$(printf '%s' "$status" | jq -r '.isInitialized | tostring' 2>/dev/null)" = "false" ]; then
        log "Creating Trilium's initial document (without the demo notes)"
        printf '{}' \
            | api_send_json_stdin POST "$TRILIUM_URL" "/api/setup/new-document?skipDemoDb=true" >/dev/null 2>&1 || {
            log_error "Trilium refused to create the initial document"
            return 1
        }
    fi

    password="$(get_env_value PASSWORD)"
    [ -n "$password" ] || {
        log_error "PASSWORD is empty; cannot claim Trilium"
        return 1
    }

    # Attempted, never judged: success and checkPasswordNotSet's refusal are both
    # `res.redirect("login")`, so no status distinguishes them. Whether the stack
    # owns the password is answered by the sign-in below instead.
    TRILIUM_PASSWORD="$password" jq -cn '$ENV.TRILIUM_PASSWORD as $p | {password1: $p, password2: $p}' \
        | docker_curl_stdin -X POST \
            -H 'Content-Type: application/json' \
            "$TRILIUM_URL/set-password" >/dev/null 2>&1 || true
}

# /set-password never says whether it worked, and without a password the first
# visitor sets one and becomes the owner. No readable answer counts as none.
# `!= false`: once one is set, only a signed-in browser is sent the field.
has_owner_password() {
    [ "$(docker_curl "$TRILIUM_URL/bootstrap" 2>/dev/null \
        | jq -r 'type == "object" and .passwordSet != false' 2>/dev/null)" = true ]
}

# --- The options themselves ---

# The models agentgateway serves, as the LlmModelInfo array Trilium stores in
# `selectedModels`. Denormalised because its picker renders straight from the
# option and never re-fetches: an empty list means no models at all.
gateway_models() {
    local key="$1"

    docker_curl -H "Authorization: Bearer $key" "$AGENTGATEWAY_URL/v1/models" 2>/dev/null \
        | jq -c '[.data[]? | {id: .id, name: .id}]' 2>/dev/null
}

# Leaves them in apply_options' $models.
fetch_gateway_models() {
    models="$(gateway_models "$1")"
    [ -n "$models" ]
}

# <desired>, plus what takes agentgateway out of the providers <current> holds:
# the others stay, and the assistant is turned off when there is none.
# Usage: without_gateway <current> <desired>
without_gateway() {
    printf '%s' "$1" | DESIRED="$2" jq -c --arg id "$PROVIDER_ID" '
        ((.llmProviders // "[]") | fromjson? // []) as $all
        | ($all | map(select(.id != $id))) as $others
        | ($ENV.DESIRED | fromjson)
        + if $others == $all then {}
          else {llmProviders: ($others | tostring)}
               + if $others == [] then {aiEnabled: "false"} else {} end
          end'
}

apply_options() {
    local cookies="$1" csrf_token="$2"
    local key_file="" key="" models="" current="" desired="" outcome=""

    current="$(api_get_with_cookie "$TRILIUM_URL" "/api/options" "$cookies" 2>/dev/null)" || current='{}'

    # MCP needs nothing from agentgateway, so it is set whatever happens to the
    # LLM half below.
    desired='{"mcpEnabled": "true", "checkForUpdates": "false"}'
    outcome="Enabled Trilium's MCP server (no AI provider written this run)"

    # `trilium` is a profile of its own and agentgateway is not implied by it,
    # so a stack with notes and no gateway is a valid selection - not an error,
    # and not something to fail a boot over. The selection, not the container:
    # `make disable` runs this hook while the gateway is still up.
    key_file="$(resolve_data_location_path)/agentgateway/secrets/trilium_llm_key"
    if ! service_selected agentgateway; then
        # Unread, the options would pass for ones without the gateway's provider.
        [ "$current" != '{}' ] ||
            { log_warn "could not read Trilium's options; agentgateway may still be one of its AI providers"; return 1; }
        desired="$(without_gateway "$current" "$desired")"
        outcome="Enabled Trilium's MCP server, without agentgateway as an AI provider (not enabled)"
    elif [ ! -r "$key_file" ]; then
        log "NOTE: agentgateway's Trilium key is unreadable; enabling MCP only"
    else
        key="sk-$(cat "$key_file")"
        # It has no healthcheck, and `make enable` runs this hook as it starts.
        # A list never fetched is not written, unlike an empty one: Trilium's
        # picker renders straight from the option and never re-fetches, so it
        # would blank a working provider until someone noticed.
        if wait_until --warn "agentgateway to list its models" 30 2 fetch_gateway_models "$key"; then
            [ "$models" != '[]' ] \
                || log "NOTE: agentgateway listed no models; the provider is saved without a preselection"

            # `openai-compatible`, not `openai`: the latter talks to
            # api.openai.com and ignores baseURL when listing models.
            desired="$(LLM_KEY="$key" jq -cn --arg id "$PROVIDER_ID" \
                --arg url "$AGENTGATEWAY_URL/v1" --argjson models "$models" \
                '[{id: $id, name: "Agentgateway", provider: "openai-compatible",
                   apiKey: $ENV.LLM_KEY, baseURL: $url, selectedModels: $models}] as $p
                 | {aiEnabled: "true", mcpEnabled: "true", checkForUpdates: "false", llmProviders: ($p | tostring)}')"
            outcome="Enabled Trilium's AI assistant against agentgateway, and its MCP server"
        fi
    fi

    # Only write when something actually differs: every PUT is an entity change
    # Trilium syncs and shows in its options history.
    if printf '%s' "$current" | DESIRED="$desired" jq -e \
        '($ENV.DESIRED | fromjson) as $d
         | to_entries | map(select(.key as $k | $d | has($k))) | from_entries == $d' >/dev/null 2>&1; then
        log_debug "Trilium options already match"
        return 0
    fi

    printf '%s' "$desired" | docker_curl_stdin -X PUT \
        -H "Cookie: $cookies" \
        -H "x-csrf-token: $csrf_token" \
        -H 'Content-Type: application/json' \
        "$TRILIUM_URL/api/options" >/dev/null 2>&1 \
        || { log_warn "Trilium refused the options update"; return 1; }

    log "$outcome"
}

# --- The token agentgateway needs ---

# `POST /api/login/token` verifies the password itself and is not gated on SSO
# the way /login is, so this still works after enrolment - the same shape as
# Kavita's API key. Written where agentgateway-pre-start.sh looks for it.
mint_etapi_token() {
    local token_file="" password="" token=""

    token_file="$(trilium_etapi_token_file)"
    # Three outcomes: 0 minted, 2 already there, 1 could not - main() must tell
    # "nothing to do" from "the contract moved". A token pasted here by hand
    # counts as already there and is never overwritten.
    if [ -s "$token_file" ]; then
        return 2
    fi

    password="$(get_env_value PASSWORD)"
    [ -n "$password" ] || return 1

    # `.token`, not the `.authToken` the internal OpenAPI document advertises -
    # that spelling belongs to /etapi/auth/login. Both accepted. A 401 here just
    # means the owner chose their own password, which is not an error.
    token="$(TRILIUM_PASSWORD="$password" jq -cn '{password: $ENV.TRILIUM_PASSWORD, tokenName: "agentgateway-mcp"}' \
        | api_send_json_stdin POST "$TRILIUM_URL" "/api/login/token" 2>/dev/null \
        | jq -r '.token // .authToken // empty')"
    if [ -z "$token" ]; then
        log "No ETAPI token minted: Trilium's owner password is not PASSWORD."
        log "  Create one in Trilium (Options -> ETAPI) and write it to $token_file,"
        log "  then re-run this hook - agentgateway's MCP target reads it from there."
        return 1
    fi

    mkdir -p "$(dirname "$token_file")"
    safe_chmod 700 "$(dirname "$token_file")"
    printf '%s' "$token" | write_secret_file "$token_file" || return 1
    safe_chmod 600 "$token_file"
    fix_ownership "$(dirname "$token_file")"

    log "Minted the Trilium ETAPI token for agentgateway's MCP target"
    return 0
}

# Re-render agentgateway's env_file and recreate it, so the MCP target picks the
# token up now rather than at the next boot. Only called when the token was just
# minted: recreating it disconnects every open chat.
refresh_agentgateway() {
    container_is_running "pi-agentgateway" || return 0

    run_script agentgateway-pre-start.sh >/dev/null 2>&1 \
        || { log_warn "could not re-render agentgateway's environment"; return 0; }
    # up -d, not restart: env_file values are frozen at container creation.
    # --no-deps, as every other targeted recreate here: without it compose also
    # evaluates authelia, traefik and llama-cpp and blocks this post-start hook
    # on their healthchecks.
    compose up -d --no-deps agentgateway >/dev/null 2>&1 \
        || log_warn "could not recreate agentgateway with the new token"
}

main() {
    local session="" material="" csrf_cookie="" csrf_token="" owned=0 failed=0

    container_is_running "pi-trilium" || { log "Trilium is not running, skipping"; return 0; }

    wait_for_health "pi-trilium" || return 1

    claim_instance || return 1

    # Two independent halves: the options need a session, which exists only
    # before SSO is enrolled, while the token needs only the password. So an
    # enrolled instance can still get its MCP target wired.
    # `|| session=""`, not a bare assignment: under `set -e` a command
    # substitution that returns non-zero takes the whole script down, so the
    # declined path below - and the token half after it - were unreachable.
    session="$(trilium_open_session "$TRILIUM_URL" "$(get_env_value PASSWORD)")" || session=""
    if [ -n "$session" ]; then
        owned=1
        log "Signed in to Trilium as the owner (its password is PASSWORD)"
        material="$(trilium_csrf_material "$TRILIUM_URL" "$session")" || material=""
        if [ -n "$material" ]; then
            csrf_cookie="${material%%|*}"
            csrf_token="${material#*|}"
            # csrf_cookie already carries the session id, so it replaces it
            apply_options "$csrf_cookie" "$csrf_token" || failed=1
        else
            log_warn "could not obtain a CSRF token from Trilium"
            failed=1
        fi
    elif ! has_owner_password; then
        log_error "Trilium has no owner password, or did not say: without one, whoever opens it first can set it"
        return 1
    else
        # Normal once SSO is enrolled: nothing is broken, there is simply no way
        # in from a script any more. See docs/AI.md.
        log_debug "No password session (SSO enrolled, or an owner password this stack did not set)"
        log_debug "  Leaving Trilium's AI and MCP options alone; set them in Options -> AI."
    fi

    # Not `mint && refresh || case`: that also runs the handler when *refresh*
    # fails, on the wrong $?.
    if mint_etapi_token; then
        refresh_agentgateway
    else
        case "$?" in
            2) : ;;          # already there, nothing to do
            *) [ "$owned" -eq 0 ] || failed=1 ;;
        esac
    fi

    # Only for an instance that is ours: failing on one we do not own would
    # report every later start of a working setup as failed.
    if [ "$failed" -eq 1 ]; then
        log_error "Trilium is owned by this stack but could not be configured;"
        log "  run tests/trilium-api-contract.sh - the API this hook drives may have moved."
        return 1
    fi
}

main "$@"
