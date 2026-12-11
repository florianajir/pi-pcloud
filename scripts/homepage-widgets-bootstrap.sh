#!/bin/sh
# Bootstrap Homepage service widgets: extracts/creates the API keys that
# gethomepage.dev's built-in widgets need, and writes them as single-line
# secret files under config/homepage/secrets/, which scripts/homepage-pre-start.sh
# creates. Every widget secret lives there, including the one nobody can mint
# (Immich), so there is a single place to look and no env_file for Homepage at
# all. That directory is already
# visible inside the homepage container at /app/config/secrets (it's a
# subpath of the existing ./config/homepage:/app/config mount), and is
# referenced from compose/compose-monitoring.yaml via HOMEPAGE_FILE_* env vars, which Homepage
# substitutes as {{HOMEPAGE_FILE_x}} in widget labels.
#
# Runs last in the post-start chain (after Prowlarr/Headscale are already
# bootstrapped by their own scripts). Idempotent: only (re)writes a secret
# file if the value changed, and only restarts homepage if something did.

set -eu

. "$(dirname "$0")/lib.sh"

SECRETS_DIR="$PROJECT_DIR/config/homepage/secrets"
CHANGED=0

# Write $2 to file $1 if different from its current content. Sets CHANGED=1 on
# write. In place, keeping the 0644 scripts/homepage-pre-start.sh gave it: the
# containers that bind-mount the file follow its inode.
write_secret() {
    file="$1"
    value="$2"
    current=""

    [ -n "$value" ] || return 1

    if [ -f "$file" ]; then
        current="$(tr -d '\r\n' < "$file")"
    fi

    if [ "$current" = "$value" ]; then
        return 0
    fi

    printf '%s' "$value" > "$file"
    CHANGED=1
}

# --- Prowlarr: read the API key already generated in its config.xml ---
sync_prowlarr_key() {
    if ! container_is_running "pi-prowlarr"; then
        log_warn "pi-prowlarr not running; skipping Prowlarr widget key"
        return 0
    fi

    key=$(docker exec pi-prowlarr sh -c "grep -oE '<ApiKey>[^<]+</ApiKey>' /config/config.xml" 2>/dev/null \
        | sed -e 's|<ApiKey>||' -e 's|</ApiKey>||' | tr -d '\r\n')

    if [ -z "$key" ]; then
        log_warn "Could not read Prowlarr API key from config.xml"
        return 1
    fi

    write_secret "$SECRETS_DIR/prowlarr_api_key" "$key"
    log_debug "Prowlarr API key ready for Homepage widget"
}

# --- Headscale: dedicated API key (can't be re-read once created, so only
# make one the first time) + the tailscale client's node ID (can change if
# the node re-registers, so refresh it every run). ---
sync_headscale() {
    if ! container_is_running "pi-headscale"; then
        log_warn "pi-headscale not running; skipping Headscale widget key"
        return 0
    fi

    key_file="$SECRETS_DIR/headscale_api_key"
    key=""
    [ -f "$key_file" ] && key="$(tr -d '\r\n' < "$key_file")"

    if [ -z "$key" ]; then
        log "Creating dedicated Headscale API key for the Homepage widget (expires in 1 year)..."
        key="$(create_headscale_api_key)"
        if [ -z "$key" ]; then
            log_warn "Failed to create Headscale API key for Homepage widget"
        else
            write_secret "$key_file" "$key"
            log_debug "Headscale API key ready for Homepage widget"
        fi
    fi

    node_id=$(docker exec pi-headscale headscale nodes list --output json 2>/dev/null \
        | jq -r '.[] | select(.name=="tailscale") | .id' | head -1)
    if [ -n "$node_id" ]; then
        write_secret "$SECRETS_DIR/headscale_node_id" "$node_id"
        log_debug "Headscale node ID ($node_id) ready for Homepage widget"
    else
        log_warn "Could not find Headscale node 'tailscale' to read its node ID"
    fi
}

# --- Kavita: the widget authenticates with an API key, not a login ---
# Kavita's OIDC config sets DisablePasswordAuthentication, so /api/Account/login
# refuses every password; only apiKey logins are exempt. Homepage sends widget.key
# as apiKey when no username/password is configured.
sync_kavita_key() {
    if ! container_is_running "pi-kavita"; then
        log_warn "pi-kavita not running; skipping Kavita widget key"
        return 0
    fi

    key="$(kavita_admin_api_key)"

    if [ -z "$key" ]; then
        # Expected before anyone has registered the first Kavita admin.
        log_warn "no Kavita admin API key found yet; skipping Kavita widget key"
        return 0
    fi

    write_secret "$SECRETS_DIR/kavita_api_key" "$key"
    log_debug "Kavita API key ready for Homepage widget"
}

# --- Audiobookshelf: mint a dedicated API key ---
# Audiobookshelf returns a new key's value once, at creation, and stores only the
# record afterwards - so the secret file is the only copy and the key on the
# server is the only way to tell whether that copy is still valid. Both have to
# agree: a key with no file cannot be recovered, and a file with no key is dead.
ABS_KEY_NAME="homepage"

sync_audiobookshelf_key() {
    abs_url="http://pi-audiobookshelf"
    file="$SECRETS_DIR/audiobookshelf_api_key"

    if ! container_is_running "pi-audiobookshelf"; then
        log_warn "pi-audiobookshelf not running; skipping Audiobookshelf widget key"
        return 0
    fi

    # Almost always the API key scripts/audiobookshelf-bootstrap.sh stored, since
    # that hook runs earlier in the chain and switches local logins off - the
    # password fallback only covers the one run where it has not got there yet.
    token="$(audiobookshelf_token "$abs_url" || true)"
    if [ -z "$token" ]; then
        # Expected until scripts/audiobookshelf-bootstrap.sh has created the root account.
        log_warn "could not authenticate to Audiobookshelf; skipping its widget key"
        return 0
    fi

    keys="$(docker_curl -H "Authorization: Bearer $token" "$abs_url/api/api-keys" 2>/dev/null)" || {
        log_warn "could not list Audiobookshelf API keys; skipping"
        return 0
    }
    existing_id="$(printf '%s' "$keys" | jq -r --arg n "$ABS_KEY_NAME" \
        'first(.apiKeys[]? | select(.name == $n) | .id) // empty')"

    if [ -n "$existing_id" ] && [ -s "$file" ]; then
        log_debug "Audiobookshelf API key already present for the Homepage widget"
        return 0
    fi

    # Either half is missing, so the pair is unusable: drop the orphan record and
    # mint a matching one. Deleting is what makes this safe to repeat - without
    # it every run would add another "homepage" key nobody holds.
    if [ -n "$existing_id" ]; then
        docker_curl -X DELETE -H "Authorization: Bearer $token" \
            "$abs_url/api/api-keys/$existing_id" >/dev/null 2>&1 \
            || log_warn "could not remove the stale Audiobookshelf API key"
    fi

    user_id="$(docker_curl -H "Authorization: Bearer $token" "$abs_url/api/me" 2>/dev/null \
        | jq -r '.id // empty')"
    [ -n "$user_id" ] || { log_warn "could not read the Audiobookshelf user id; skipping"; return 0; }

    # isActive must be sent explicitly: the API stores !!req.body.isActive, so an
    # omitted field creates a key that authenticates nothing.
    key="$(jq -cn --arg n "$ABS_KEY_NAME" --arg u "$user_id" \
            '{name: $n, userId: $u, isActive: true}' \
        | docker_curl_stdin -X POST -H "Authorization: Bearer $token" \
            -H 'Content-Type: application/json' "$abs_url/api/api-keys" 2>/dev/null \
        | jq -r '.apiKey.apiKey // empty')"

    if [ -z "$key" ]; then
        log_warn "could not create an Audiobookshelf API key"
        return 0
    fi

    write_secret "$file" "$key"
    log_debug "Audiobookshelf API key ready for Homepage widget"
}

# --- Paperless-ngx: the token of an account that can only count documents ---
# Every real account comes from OIDC. This one has no password and a single
# permission, view_global_statistics, with which /api/statistics/ counts every
# document while the account can open none (src/documents/permissions.py).
# manage.py takes ten seconds on a Pi, so only when the stored token fails.
PAPERLESS_STATS_USER="dashboards"
PAPERLESS_STATS_SETUP="
from django.contrib.auth.models import Permission, User
from rest_framework.authtoken.models import Token
user = User.objects.filter(username='$PAPERLESS_STATS_USER').first() or User.objects.create_user('$PAPERLESS_STATS_USER')
user.user_permissions.set([Permission.objects.get(content_type__app_label='paperless', codename='view_global_statistics')])
print(Token.objects.get_or_create(user=user)[0].key)
"

sync_paperless_key() {
    file="$SECRETS_DIR/paperless_api_key"
    container_is_running "pi-paperless" || return 0

    key="$(tr -d '\r\n' < "$file")"
    if [ -n "$key" ] && docker_curl -o /dev/null -H "Authorization: Token $key" \
        "http://pi-paperless:8000/api/statistics/" >/dev/null 2>&1; then
        log_debug "Paperless-ngx token already in place for the Homepage widget"
        return 0
    fi

    key="$(docker exec -w /usr/src/paperless/src pi-paperless /command/with-contenv \
        s6-setuidgid paperless python3 manage.py shell -c "$PAPERLESS_STATS_SETUP" 2>/dev/null | tail -n1)"
    # Matched, not just non-empty: the shell prints a banner on stdout, even
    # when the setup raised.
    if ! printf '%s' "$key" | grep -qxE '[0-9a-f]{40}'; then
        log_warn "could not set up Paperless-ngx's '$PAPERLESS_STATS_USER' account; skipping its widget key"
        return 0
    fi

    write_secret "$file" "$key"
    log "Paperless-ngx token ready for the Homepage widget ('$PAPERLESS_STATS_USER' account)"
}

# --- changedetection.io: copy out the token its datastore generated ---
# Nothing mints this one. The widget's /api/v1/watch call obeys
# `api_access_token` even though no password is set on the instance.
sync_changedetection_key() {
    container_is_running "pi-changedetection" || return 0

    # Only once the container is up, so a disabled changedetection costs
    # nothing: the wait is for its first start committing the datastore.
    if ! wait_for_cmd 15 2 changedetection_has_api_key; then
        log_warn "no changedetection.io API token yet; skipping its widget key"
        return 0
    fi

    key="$(changedetection_api_key)"

    write_secret "$SECRETS_DIR/changedetection_api_key" "$key"
    log_debug "changedetection.io API key ready for Homepage widget"
}

# --- Backrest: mirror the API password generated by backrest-pre-start.sh ---
# Not read from .env: the Backrest API is the one credential that is worth the
# backups themselves, so it is per-service rather than ${PASSWORD}. Homepage is the
# only other holder, and the widget needs the plaintext.
sync_backrest_password() {
    src="$PROJECT_DIR/config/backrest/backrest.env"

    if [ ! -f "$src" ]; then
        log_warn "$src not found; skipping Backrest widget password"
        return 0
    fi

    password="$(read_env_value_from_file "$src" BACKREST_AUTH_PASSWORD)"

    if [ -z "$password" ]; then
        log_warn "BACKREST_AUTH_PASSWORD is empty in $src"
        return 1
    fi

    write_secret "$SECRETS_DIR/backrest_password" "$password"
    log_debug "Backrest API password ready for Homepage widget"
}

main() {
    log_debug "=== Homepage Widgets Bootstrap ==="

    wait_for_container "pi-homepage" 60 2 || log_warn "pi-homepage did not appear in time"

    sync_prowlarr_key || true
    sync_headscale || true
    sync_kavita_key || true
    sync_audiobookshelf_key || true
    sync_paperless_key || true
    sync_changedetection_key || true
    sync_backrest_password || true

    fix_ownership "$SECRETS_DIR"

    if [ "$CHANGED" -eq 1 ] && container_is_running "pi-homepage"; then
        log "Secret(s) changed; restarting Homepage to pick them up..."
        docker restart pi-homepage >/dev/null 2>&1 || log_warn "Failed to restart Homepage"
    fi

    log_debug "Homepage widgets bootstrap completed"
}

main "$@"
