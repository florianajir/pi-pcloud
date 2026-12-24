#!/usr/bin/env python3
"""Pre-start for Paperless-ngx: the five values it reads through PAPERLESS_*_FILE.

  secret_key                   Django's signing key, generated once. Not derived
                               from PASSWORD: all a new one costs is a sign-in.
  db_password                  the paperless role's own password
                               (OWN_PASSWORD_SERVICES), copied from the file
                               postgres-pre-start.sh writes.
  redis_url                    the shared valkey, which needs a password, on a
                               database of its own: the Celery broker's keys
                               carry no prefix.
  socialaccount_providers.json django-allauth's provider list, which embeds the
                               Authelia client secret.
  ocr_language                 the Tesseract languages, from DEFAULT_LANGUAGE
                               plus English. Not a secret: a file because Compose
                               cannot turn fr-FR into fra.

Each is a copy rather than the source file because the image's init keeps a
trailing newline in the value, and the sources end with one. They live in a
0700 directory only Paperless mounts. The image reads them once, at start, so a
changed file restarts a running container.

A pre-start hook (scripts/run-hooks.sh), after redis-pre-start.sh,
authelia-pre-start.sh and postgres-pre-start.sh, which mint what it copies.
Idempotent.
"""

import json
import secrets

from pilib import (
    container_is_running,
    die,
    docker,
    fix_ownership,
    get_env_value,
    get_oidc_secret,
    log,
    log_debug,
    log_warn,
    read_if_exists,
    read_stripped,
    resolve_data_location_path,
    safe_chmod,
    write_file_atomic,
)

CONTAINER = "pi-paperless"
REDIS_DATABASE = 2
# The callback path's middle segment: config/authelia/configuration.yml.template
# registers https://docs.<HOST_NAME>/accounts/oidc/authelia/login/callback/.
PROVIDER_ID = "authelia"
# DEFAULT_LANGUAGE's primary subtag -> the Tesseract model the image ships for it.
TESSERACT_LANGUAGES = {"en": "eng", "fr": "fra", "de": "deu", "it": "ita", "es": "spa"}


def providers_json(host_name: str, client_secret: str) -> str:
    return json.dumps(
        {
            "openid_connect": {
                "SCOPE": ["openid", "profile", "email", "groups"],
                "OAUTH_PKCE_ENABLED": True,
                "APPS": [
                    {
                        "provider_id": PROVIDER_ID,
                        "name": "Authelia",
                        "client_id": "paperless",
                        "secret": client_secret,
                        "settings": {
                            "server_url": f"https://auth.{host_name}",
                            "token_auth_method": "client_secret_basic",
                        },
                    }
                ],
            }
        },
        sort_keys=True,
    )


def ocr_language(default_language: str) -> str:
    primary = default_language.replace("_", "-").split("-")[0].lower()
    model = TESSERACT_LANGUAGES.get(primary or "en")
    if model is None:
        log_warn(f"no Tesseract model shipped for DEFAULT_LANGUAGE={default_language}; Paperless OCRs in English only")
        return "eng"
    return "eng" if model == "eng" else f"{model}+eng"


def desired_values(data_dir, rendered_dir) -> dict:
    """Each file's content, or None when its source cannot be read: the file
    already rendered is then kept, and a missing one is fatal."""
    redis_password = read_stripped(data_dir / "redis" / "redis-password")
    db_password = read_stripped(data_dir / "postgres-secrets" / "roles" / "paperless")
    try:
        providers = providers_json(get_env_value("HOST_NAME") or "pi.lan", get_oidc_secret("paperless"))
    except LookupError:
        providers = None
    return {
        "secret_key": (read_if_exists(rendered_dir / "secret_key") or "").strip() or secrets.token_hex(32),
        "db_password": db_password or None,
        # Hex, so nothing in it needs percent-encoding.
        "redis_url": f"redis://:{redis_password}@redis:6379/{REDIS_DATABASE}" if redis_password else None,
        "socialaccount_providers.json": providers,
        "ocr_language": ocr_language(get_env_value("DEFAULT_LANGUAGE")),
    }


def main() -> None:
    data_dir = resolve_data_location_path()
    # Not called secrets_dir: CodeQL would read the path as a secret, and errors log it.
    rendered_dir = data_dir / "paperless-secrets"
    rendered_dir.mkdir(parents=True, exist_ok=True)
    safe_chmod(0o700, rendered_dir)

    changed = []
    for name, content in desired_values(data_dir, rendered_dir).items():
        path = rendered_dir / name
        if content is None:
            if not read_stripped(path):
                die(f"cannot render Paperless {name}: its source is missing or unreadable")
            log_warn(f"could not read the source of {name}; keeping the copy already rendered")
            continue
        if read_stripped(path) == content:
            continue
        # mkstemp: created 0600.
        write_file_atomic(path, content)
        changed.append(name)
    fix_ownership(rendered_dir)

    if not changed:
        log_debug("Paperless secrets already in place")
        return
    log(f"Rendered Paperless {', '.join(changed)}")
    if container_is_running(CONTAINER):
        if docker("restart", CONTAINER).returncode != 0:
            die(f"could not restart {CONTAINER} to apply the new {', '.join(changed)}")
        log(f"Restarted {CONTAINER} to apply them")


if __name__ == "__main__":
    main()
