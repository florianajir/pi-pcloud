#!/bin/sh
set -eu

. "$(dirname "$0")/lib.sh"

OUTPUT_FILE="${PROJECT_DIR}/config/ntfy/ntfy.env"
# Built by compose from config/backrest/Dockerfile, which installs apache2-utils.
BCRYPT_IMAGE="${BCRYPT_IMAGE:-pi-backrest:local}"

# Every account that publishes to ntfy, as <user>|<topic>|<hooks>|<token label>.
# Each user gets a password, its bcrypt hash and write access to its topic only.
#
# One topic per reading mode, so each can be muted, scheduled or given its own
# do-not-disturb rule on the phone:
#   monitoring - service health
#   downloads  - grabs and completed downloads (prowlarr: indexer health only)
#   security   - failed logins and regulation bans
#   watches    - a watched page changed: a price drop at any hour is not a
#                service that broke
# <hooks> names the run-hooks.sh scripts, comma-separated, that copy the
# credential where its publisher reads it (its database, its API, an env file of
# its own): rotate-secret.sh re-runs exactly those after a rotation, and
# recreates the services loading a changed env file. A <token label> also
# gives the user an access token, for a publisher that signs in with one -
# Shelfmark's and changedetection.io's travel in an Apprise URL's userinfo,
# where base64 would need percent-encoding.
NTFY_PUBLISHERS='
backrest|monitoring||
beszel|monitoring|beszel-agent-bootstrap.py|
dockhand|monitoring|dockhand-oidc-bootstrap.sh|
uptime-kuma|monitoring|uptime-kuma-bootstrap.sh|Uptime Kuma notification token
prowlarr|downloads|prowlarr-bootstrap.sh|
qbittorrent|downloads|qbittorrent-bootstrap.sh|qBittorrent download notifications
authelia|security||
shelfmark|downloads|shelfmark-pre-start.sh|Shelfmark download notifications
changedetection|watches|changedetection-bootstrap.sh|changedetection.io page-change notifications
update-check|monitoring||
'

# Keys the scripts of these publishers read their topic from, as <key>=<user>;
# a new reader takes NTFY_<TOPIC>_TOPIC instead. backrest-post-hook.sh reads
# BACKREST_NTFY_TOPIC inside the backrest container, through its env_file.
TOPIC_KEYS='NTFY_AUTHELIA_TOPIC=authelia NTFY_BESZEL_TOPIC=beszel NTFY_DOCKHAND_TOPIC=dockhand BACKREST_NTFY_TOPIC=backrest'

# uptime-kuma -> UPTIME_KUMA, the stem of the user's keys.
key_of() {
    printf '%s' "$1" | tr '[:lower:]-' '[:upper:]_'
}

# The table, parsed once: PUBLISHERS lists <user>:<KEY>, and TOPIC_<KEY> and
# LABEL_<KEY> hold the rest of each row.
read_publishers() {
    local user="" topic="" label="" key=""
    PUBLISHERS=""
    while IFS='|' read -r user topic _ label; do
        [ -n "$user" ] || continue
        key="$(key_of "$user")"
        PUBLISHERS="${PUBLISHERS:+$PUBLISHERS }$user:$key"
        eval "TOPIC_$key=\$topic LABEL_$key=\$label"
    done <<EOF
$NTFY_PUBLISHERS
EOF
}

# The value of the shell variable named $1, always one built from key_of.
var() {
    eval "printf '%s' \"\${$1}\""
}

# A value already in the file, with escape_compose_env_value undone.
stored() {
    read_env_value_from_file "$OUTPUT_FILE" "$1" | sed 's/[$][$]/$/g'
}

env_line() {
    printf '%s=%s\n' "$1" "$(escape_compose_env_value "$2")"
}

generate_password() {
    if command -v openssl >/dev/null 2>&1; then
        openssl rand -base64 24 | tr -d '\r\n'
        return
    fi

    head -c 24 /dev/urandom | base64 | tr -d '\r\n'
}

# Resolved in the calling shell, not in a $(...) that would forget it, and only
# when needed: a start whose hashes all verify and whose tokens all exist needs
# no ntfy image at all.
NTFY_IMAGE=""
need_ntfy_image() {
    [ -z "$NTFY_IMAGE" ] || return 0
    NTFY_IMAGE="$(compose_service_image ntfy)" || exit 1
}

hash_password() {
    printf '%s\n%s\n' "$1" "$1" |
        docker run -i --rm --entrypoint sh "$NTFY_IMAGE" -lc 'ntfy user hash'
}

generate_token() {
    docker run --rm --entrypoint sh "$NTFY_IMAGE" -c 'ntfy token generate'
}

# Sets NTFY_<KEY>_PASSWORD, and NTFY_<KEY>_TOKEN for a user with a token label,
# from the file, minting what is missing.
# Usage: load_credentials <user> <KEY>
load_credentials() {
    local user="$1" key="$2" value=""

    value="$(stored "NTFY_${key}_PASSWORD")"
    if [ -z "$value" ]; then
        value="$(generate_password)"
        log "Generated NTFY_${key}_PASSWORD for the $user ntfy user"
    fi
    eval "NTFY_${key}_PASSWORD=\$value"

    [ -n "$(var "LABEL_${key}")" ] || return 0
    value="$(stored "NTFY_${key}_TOKEN")"
    if [ -z "$value" ]; then
        need_ntfy_image
        value="$(generate_token)" && [ -n "$value" ] || die "could not generate a token for the $user ntfy user"
        log "Generated NTFY_${key}_TOKEN for the $user ntfy user"
    fi
    eval "NTFY_${key}_TOKEN=\$value"
}

# bcrypt salts are random, so re-hashing rewrites NTFY_AUTH_USERS every run and a
# changed env_file value makes compose recreate pi-ntfy on every boot. Reuse a
# stored hash while it still verifies. htpasswd is the only bcrypt verifier this
# stack has (config/backrest/auth-entrypoint.sh uses it too); if the image is
# missing, verification fails and we re-hash.
#
# One container checks every user, since each `docker run` costs ~4 s on a Pi.
# Stored hash and plaintext alternate on stdin (neither can hold a newline), and
# a `y` or `n` per key of HASHED_KEYS comes back in the same order.
verify_stored_hashes() {
    local key="" hash=""
    for key in $HASHED_KEYS; do
        hash="$(var "STORED_${key}_HASH")"
        case "$hash" in '$2'*) ;; *) hash='!' ;; esac
        printf '%s\n%s\n' "$hash" "$(var "NTFY_${key}_PASSWORD")"
    done | docker run -i --rm --entrypoint sh "$BCRYPT_IMAGE" -c '
        while IFS= read -r stored && IFS= read -r plain; do
            printf "u:%s\n" "$stored" > /tmp/verify
            if printf "%s\n" "$plain" | htpasswd -vi /tmp/verify u >/dev/null 2>&1; then
                echo y
            else
                echo n
            fi
        done
    ' 2>/dev/null
}

# Sets NTFY_<KEY>_HASH for each of HASHED_KEYS: the stored hash where it
# verified, a fresh one otherwise.
resolve_hashes() {
    local key="" verdicts="" hash=""
    verdicts="$(verify_stored_hashes)" || verdicts=""
    # shellcheck disable=SC2086 # one y/n word per key, split on purpose
    set -- $verdicts
    for key in $HASHED_KEYS; do
        if [ "${1:-n}" = y ]; then
            hash="$(var "STORED_${key}_HASH")"
        else
            need_ntfy_image
            hash="$(hash_password "$(var "NTFY_${key}_PASSWORD")")" && [ -n "$hash" ] ||
                die "could not hash the password behind NTFY_${key}_HASH"
        fi
        eval "NTFY_${key}_HASH=\$hash"
        [ "$#" -eq 0 ] || shift
    done
}

render() {
    local entry="" user="" key="" topic="" label="" token=""
    local users="" access="" tokens="" topics=""

    printf '# Managed by scripts/ntfy-pre-start.sh\n'
    for entry in $PUBLISHERS; do
        user="${entry%%:*}"
        key="${entry#*:}"
        eval "topic=\$TOPIC_$key label=\$LABEL_$key"
        env_line "NTFY_${key}_PASSWORD" "$(var "NTFY_${key}_PASSWORD")"
        users="$users,$user:$(var "NTFY_${key}_HASH"):user"
        access="${access:+$access,}$user:$topic:rw"
        case " $topics " in *" $topic "*) ;; *) topics="${topics:+$topics }$topic" ;; esac
        [ -n "$label" ] || continue
        token="$(var "NTFY_${key}_TOKEN")"
        env_line "NTFY_${key}_TOKEN" "$token"
        tokens="${tokens:+$tokens,}$user:$token:$label"
    done
    for topic in $topics; do
        env_line "NTFY_$(key_of "$topic")_TOPIC" "$topic"
    done
    for entry in $TOPIC_KEYS; do
        user="${entry#*=}"
        case " $PUBLISHERS " in
            *" $user:"*) ;;
            *) die "TOPIC_KEYS names $user, which is no ntfy publisher" ;;
        esac
        env_line "${entry%%=*}" "$(var "TOPIC_$(key_of "$user")")"
    done
    for key in $HASHED_KEYS; do
        env_line "NTFY_${key}_HASH" "$(var "NTFY_${key}_HASH")"
    done
    env_line NTFY_AUTH_USERS "$ADMIN_USER_NAME:$NTFY_ADMIN_HASH:admin$users"
    env_line NTFY_AUTH_ACCESS "$access"
    env_line NTFY_AUTH_TOKENS "$tokens"
    env_line UPTIME_KUMA_ADMIN_PASSWORD "$UPTIME_KUMA_ADMIN_PASSWORD"
}

main() {
    local entry="" key="" rendered=""

    [ -f "$ENV_FILE" ] || die ".env not found at $ENV_FILE"
    ADMIN_USER_NAME="$(get_env_value ADMIN_USER)"
    [ -n "$ADMIN_USER_NAME" ] || die "ADMIN_USER is not set in .env"
    # The admin account is ADMIN_USER, signing in with PASSWORD.
    NTFY_ADMIN_PASSWORD="$(get_env_value PASSWORD)"
    [ -n "$NTFY_ADMIN_PASSWORD" ] || die "PASSWORD is not set in .env"

    read_publishers
    HASHED_KEYS="ADMIN"
    for entry in $PUBLISHERS; do
        load_credentials "${entry%%:*}" "${entry#*:}"
        HASHED_KEYS="$HASHED_KEYS ${entry#*:}"
    done
    for key in $HASHED_KEYS; do
        eval "STORED_${key}_HASH=\$(stored NTFY_${key}_HASH)"
    done

    UPTIME_KUMA_ADMIN_PASSWORD="$(stored UPTIME_KUMA_ADMIN_PASSWORD)"
    if [ -z "$UPTIME_KUMA_ADMIN_PASSWORD" ]; then
        UPTIME_KUMA_ADMIN_PASSWORD="$(generate_password)"
        log "Generated UPTIME_KUMA_ADMIN_PASSWORD for the uptime-kuma admin account"
    fi

    log_debug "Resolving bcrypt hashes for ntfy predefined users"
    resolve_hashes

    rendered="$(render)"
    mkdir -p "$(dirname "$OUTPUT_FILE")"
    if [ -f "$OUTPUT_FILE" ] && [ "$rendered" = "$(cat "$OUTPUT_FILE")" ]; then
        log_debug "$OUTPUT_FILE already up to date"
    else
        printf '%s\n' "$rendered" | write_secret_file "$OUTPUT_FILE" || die "could not write $OUTPUT_FILE"
        log "Rendered ntfy env to $OUTPUT_FILE"
    fi
    # write_secret_file replaces the inode, so a root-run start would otherwise
    # leave a file the login user cannot read (shelfmark-pre-start reads the
    # shelfmark token out of it).
    fix_ownership "$OUTPUT_FILE"
}

main "$@"
