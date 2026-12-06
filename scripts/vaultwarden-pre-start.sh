#!/bin/sh
set -eu

# Generates the Vaultwarden /admin credential: a random token plus the Argon2id
# PHC digest that is all the container ever sees.
#
# Vaultwarden accepts a plaintext ADMIN_TOKEN but logs a NOTICE about it on every
# start, and wants a PHC string instead. Hashing has to happen out here because
# neither tool that can produce one takes the secret on stdin: `vaultwarden hash`
# reads from /dev/tty, and Authelia's CLI requires --password on argv.
#
# The token is deliberately NOT derived from PASSWORD. The forward-auth in front
# of /admin checks the SSO password, so a token equal to it would leave the
# second factor as the only other key to the panel. Like the OIDC client
# secrets and the ntfy passwords, rotate-password.sh leaves it alone.

. "$(dirname "$0")/lib.sh"

# Only used to borrow its `crypto hash` CLI; keep in step with compose/compose-cloud.yaml.
AUTHELIA_IMAGE="${AUTHELIA_IMAGE:-authelia/authelia:4.39.20}"

# Not under authelia-config/: Authelia mounts that whole directory, and nothing
# here is for any container but Vaultwarden.
SECRETS_DIR="$(resolve_data_location_path)/vaultwarden-secrets"
TOKEN_FILE="$SECRETS_DIR/vaultwarden_admin_token"
HASH_FILE="$SECRETS_DIR/vaultwarden_admin_token_hash"
URL_FILE="$SECRETS_DIR/database_url"
SSO_SECRET_FILE="$SECRETS_DIR/sso_client_secret"
ROLE_PASSWORD_FILE="$(postgres_role_password_dir)/vaultwarden"
VAULT_DIR="$(resolve_data_location_path)/vaultwarden"

# The uid compose pins the container to. Deliberately not fix_ownership's
# project owner: where the two differ, the container can open neither its data
# nor its secrets.
CONTAINER_UID=1000
CONTAINER_GID=1000

# The token lands in the container's argv for as long as the hash takes (~1s).
# That is unavoidable with this CLI, and acceptable only because the value is a
# freshly generated per-service token rather than PASSWORD.
hash_argon2() {
    docker run --rm --entrypoint authelia "$AUTHELIA_IMAGE" \
        crypto hash generate argon2 --no-confirm --password "$1" 2>/dev/null |
        sed -n 's/^Digest: //p'
}

[ -s "$ROLE_PASSWORD_FILE" ] ||
    die "no Postgres password for the vaultwarden role in $ROLE_PASSWORD_FILE (postgres-pre-start.sh writes it)"
mkdir -p "$SECRETS_DIR" "$VAULT_DIR"
safe_chmod 700 "$SECRETS_DIR"

# A regenerated token invalidates any existing digest, so the two are kept in
# step here rather than each being tested for existence independently.
_token_is_new=0
if [ ! -s "$TOKEN_FILE" ]; then
    generate_secret >"$TOKEN_FILE"
    safe_chmod 600 "$TOKEN_FILE"
    _token_is_new=1
    log "Generated Vaultwarden admin token"
fi

if [ ! -s "$HASH_FILE" ] || [ "$_token_is_new" = "1" ]; then
    _token="$(cat "$TOKEN_FILE")"
    [ -n "$_token" ] || die "Vaultwarden admin token file is empty: $TOKEN_FILE"

    _digest="$(hash_argon2 "$_token")"
    case "$_digest" in
        '$argon2id$'*) ;;
        *) die "Could not generate an Argon2id digest for the Vaultwarden admin token (is $AUTHELIA_IMAGE pullable?)" ;;
    esac

    printf '%s\n' "$_digest" >"$HASH_FILE"
    safe_chmod 600 "$HASH_FILE"
    log "Generated Vaultwarden admin token hash"
fi

render_postgres_url postgresql vaultwarden "$URL_FILE" 600

# A copy: Authelia's entrypoint chowns authelia-config/ to root on every start,
# which leaves the original a 0600 file uid 1000 cannot open.
_sso_secret="$(get_oidc_secret vaultwarden)" ||
    die "no OIDC client secret for vaultwarden (authelia-pre-start.sh writes it)"
if [ "$(cat "$SSO_SECRET_FILE" 2>/dev/null || true)" != "$_sso_secret" ]; then
    printf '%s\n' "$_sso_secret" | write_secret_file "$SSO_SECRET_FILE" ||
        die "could not write $SSO_SECRET_FILE"
    safe_chmod 600 "$SSO_SECRET_FILE"
    log "Copied the Vaultwarden OIDC client secret"
fi
fix_ownership "$SECRETS_DIR"

# What the container opens goes to its uid. A warning, not a failure: a non-root
# run cannot chown, and CI's runner opens the files with `chmod -R a+rX`
# instead. The data directory alone: Docker would create a missing bind source
# root-owned, and what Vaultwarden writes inside is its own already.
for _path in "$HASH_FILE" "$URL_FILE" "$SSO_SECRET_FILE" "$VAULT_DIR"; do
    [ "$(stat -c '%u:%g' "$_path")" != "$CONTAINER_UID:$CONTAINER_GID" ] || continue
    chown "$CONTAINER_UID:$CONTAINER_GID" "$_path" 2>/dev/null ||
        log_warn "could not chown $_path to $CONTAINER_UID:$CONTAINER_GID; Vaultwarden cannot open it"
done
