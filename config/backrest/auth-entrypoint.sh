#!/bin/sh
# Writes BACKREST_AUTH_USER and BACKREST_AUTH_PASSWORD into config.json as a
# bcrypt user, then hands off to the image's own entrypoint, or refuses to start
# while config.json holds no login: the API returns the restic password and the S3
# keys. Not in backrest-pre-start.sh, because the host has no bcrypt tool.
set -eu
umask 077

CONFIG="${BACKREST_CONFIG:-/config/backrest/config.json}"

log() { echo "[backrest-auth] $*" >&2; }

# No file, no auth key, "disabled": true and an empty users list all mean no login.
has_login() {
  [ "$(jq '(.auth.disabled // false) == false and ((.auth.users // []) | length) > 0' \
    "$CONFIG" 2>/dev/null)" = true ]
}

bootstrap_auth() {
  if [ -z "${BACKREST_AUTH_USER:-}" ] || [ -z "${BACKREST_AUTH_PASSWORD:-}" ]; then
    log "BACKREST_AUTH_USER or BACKREST_AUTH_PASSWORD is unset; leaving auth unchanged"
    return 0
  fi

  # Skip the rewrite when the stored hash already matches, so a restart does
  # not churn config.json (and its modno) on every boot. Look the user up by
  # name rather than at users[0]: extra users added through the UI are kept
  # (see the patch below), so ours is not necessarily first.
  current="$(jq -r --arg u "$BACKREST_AUTH_USER" \
    'first(.auth.users[]? | select(.name == $u) | .passwordBcrypt) // empty' \
    "$CONFIG" 2>/dev/null | base64 -d 2>/dev/null || true)"
  disabled="$(jq -r '.auth.disabled // false' "$CONFIG" 2>/dev/null || echo true)"
  if [ "$disabled" = "false" ] && [ -n "$current" ]; then
    verify="$(mktemp)"
    printf '%s:%s\n' "$BACKREST_AUTH_USER" "$current" > "$verify"
    # -i: on the command line, the host's process table would show the password.
    if printf '%s\n' "$BACKREST_AUTH_PASSWORD" | htpasswd -vi "$verify" "$BACKREST_AUTH_USER" >/dev/null 2>&1; then
      rm -f "$verify"
      log "auth already up to date for user '$BACKREST_AUTH_USER'"
      return 0
    fi
    rm -f "$verify"
  fi

  # htpasswd emits the $2y$ marker; Go's bcrypt only accepts $2a$/$2b$. The
  # digest itself is identical, so rewriting the marker is safe.
  hash="$(printf '%s\n' "$BACKREST_AUTH_PASSWORD" | htpasswd -niBC 10 "" | cut -d: -f2 | sed 's/^\$2y\$/\$2b\$/')"
  case "$hash" in
    '$2b$'*) ;;
    *) log "unexpected bcrypt output; leaving auth unchanged"; return 0 ;;
  esac

  # passwordBcrypt is a protobuf `bytes` field, so its JSON form is base64.
  encoded="$(printf '%s' "$hash" | base64 -w0)"

  # Update our user in place and leave every other entry alone: assigning the
  # whole .auth object would silently delete any extra user added through the
  # Backrest UI on the next container start. cat, not mv: config.json keeps its
  # owner and mode.
  tmp="$(mktemp)"
  if PASSWORD_BCRYPT="$encoded" jq --arg u "$BACKREST_AUTH_USER" \
       '.auth = (.auth // {})
        | .auth.disabled = false
        | .auth.users = (
            (.auth.users // []) as $users
            | if ($users | map(.name) | index($u)) then
                $users | map(if .name == $u then .passwordBcrypt = $ENV.PASSWORD_BCRYPT else . end)
              else
                $users + [{"name": $u, "passwordBcrypt": $ENV.PASSWORD_BCRYPT}]
              end
          )' \
       "$CONFIG" > "$tmp" && [ -s "$tmp" ] && cat "$tmp" > "$CONFIG"; then
    log "auth enabled for user '$BACKREST_AUTH_USER'"
  else
    log "failed to patch auth into $CONFIG"
  fi
  rm -f "$tmp"
}

# A failure here is not the end: an earlier login keeps the backups running.
bootstrap_auth || log "auth bootstrap failed"

has_login || {
  log "FATAL: $CONFIG defines no login, so Backrest does not start."
  log "       \`make start\` generates its password in config/backrest/backrest.env."
  exit 1
}

exec /docker-entrypoint "$@"
