#!/usr/bin/env python3
"""Post-start for Paperless-ngx: the dashboards' token, and an API token per
person for the family assistant.

Homepage's widget and Grafana's Storage row read /api/statistics/ with the
token of a `dashboards` account that has no password and the single permission
view_global_statistics: with it Paperless counts every document while the
account can open none (src/documents/permissions.py). Through Django's shell,
as no command creates an account with a permission: a release that renames
either fails here. The token goes to the file scripts/homepage-pre-start.sh
creates for both.

config/openclaw/plugins/paperless searches the documents with the token of the
person who asks, so Paperless's own permissions decide what they see: all of
them for an administrator, what an administrator granted for anyone else. The
accounts come from SSO and have no local password, so `POST /api/token/` cannot
issue one. Django's shell reads each account's token for the Django REST
framework authentication Paperless accepts, and creates it when there is none,
as `drf_create_token` does, but in one manage.py start for everyone rather than
one per person. It never replaces one: an app the person signed in with keeps
working, and a token they regenerate in Paperless reaches the assistant on the
next run.

manage.py takes about ten seconds on a Pi, so each stored token is tried first,
and Django starts only for those that are missing or refused.

An account exists only after its owner's first sign-in, so openclaw-paperless.timer also
runs this every morning. After openclaw-bootstrap.py, which caches the people,
in scripts/run-hooks.sh. Idempotent: a file already holding the token is left
alone.
"""

import json
import re
import subprocess

import pilib
from openclaw_lib import assistant_people, assistant_secret_dir, delete_departed_secrets, hand_to_gateway
from pilib import (
    die,
    directory_lock,
    log,
    log_debug,
    service_enabled,
)

CONTAINER = "pi-paperless"
# The image's s6 environment, which a bare `docker exec` lacks: without it
# Django finds no PAPERLESS_SECRET_KEY and refuses to start.
MANAGE = ["exec", "-w", "/usr/src/paperless/src", CONTAINER, "/command/with-contenv"]
MANAGE += ["s6-setuidgid", "paperless", "python3", "manage.py"]
TOKEN = re.compile(r"[0-9a-f]{40}")
# Eight minutes, as long as Docker gives it before calling it unhealthy: a new
# container first compiles its bytecode, which takes minutes on a busy Pi
# (https://github.com/paperless-ngx/paperless-ngx/pull/13819).
HEALTH_RETRIES = 240

STATS_USER = "dashboards"
# Refuses an account of that name that someone can sign in with, rather than
# taking it over: its permissions would be replaced and its token handed out.
STATS_SETUP = f"""
from allauth.socialaccount.models import SocialAccount
from django.contrib.auth.models import Permission, User
from rest_framework.authtoken.models import Token
user = User.objects.filter(username="{STATS_USER}").first()
if user is None:
    user = User.objects.create_user("{STATS_USER}")
elif user.has_usable_password() or user.is_staff or SocialAccount.objects.filter(user=user).exists():
    raise SystemExit("a Paperless account someone signs in with is already named {STATS_USER}")
permission = Permission.objects.get(content_type__app_label="paperless", codename="view_global_statistics")
user.user_permissions.set([permission])
print(Token.objects.get_or_create(user=user)[0].key)
"""

# Preceded by USERNAMES. An account that does not exist yet is left out.
ACCOUNT_TOKENS = """
import json
from django.contrib.auth.models import User
from rest_framework.authtoken.models import Token
users = User.objects.filter(username__in=USERNAMES)
print(json.dumps({user.username: Token.objects.get_or_create(user=user)[0].key for user in users}))
"""


def django_shell(code, purpose):
    """The last line the code printed: the shell prints a banner on stdout
    first, even when the code raised."""
    try:
        proc = pilib.docker(*MANAGE, "shell", "-c", code, timeout=180)
    except subprocess.TimeoutExpired:
        die(f"Paperless did not answer for {purpose} in time")
    lines = proc.stdout.strip().splitlines()
    if proc.returncode != 0 or not lines:
        reason = (proc.stderr.strip().splitlines() or ["no output"])[-1]
        die(f"could not set up {purpose} (exit {proc.returncode}): {reason}")
    return lines[-1]


def account_tokens(people):
    """{username: token} of the people who have signed in to Paperless."""
    # repr() of a list of str is a Python literal whatever the names hold.
    usernames = repr([person["id"] for person in people])
    line = django_shell(f"USERNAMES = {usernames}\n{ACCOUNT_TOKENS}", "the assistant's tokens")
    try:
        tokens = json.loads(line)
    except json.JSONDecodeError:
        tokens = None
    valid = isinstance(tokens, dict) and all(isinstance(t, str) and TOKEN.fullmatch(t) for t in tokens.values())
    if not valid:
        # Never the line itself: it holds the tokens.
        die("Paperless's shell printed no token map for the assistant: has its token model changed?")
    return tokens


def token_is_theirs(person, token):
    """Whether Paperless takes the token, and for this person's account. It
    refuses this page to an account nobody has given a permission yet, whose
    token is then read again through Django."""
    if not token:
        return False
    try:
        settings = pilib.docker_curl_json(
            "-H", f"Authorization: Token {token}", "http://paperless:8000/api/ui_settings/"
        )
        return settings["user"]["username"] == person["id"]
    except (pilib.CurlError, KeyError, TypeError):
        return False


def write_token(person, token_file, token):
    if pilib.read_stripped(token_file) == token:
        log_debug(f"{person['agent']}'s Paperless token is in place")
        return
    pilib.write_file_atomic(token_file, token)
    # Already 0600: write_file_atomic writes through mkstemp.
    hand_to_gateway(token_file, f"{person['agent']}'s Paperless token")
    log(f"Gave the assistant {person['agent']}'s Paperless token")


def stats_token_answers(token):
    # By service name: Paperless answers 400 to a host outside PAPERLESS_ALLOWED_HOSTS.
    try:
        pilib.docker_curl(
            "-o", "/dev/null", "-H", f"Authorization: Token {token}", "http://paperless:8000/api/statistics/"
        )
    except pilib.CurlError:
        return False
    return True


def ensure_stats_token():
    token_file = pilib.PROJECT_DIR / "config" / "homepage" / "secrets" / "paperless_api_key"
    try:
        current = token_file.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        die(f"{token_file} is missing; scripts/homepage-pre-start.sh creates it")
    if current and stats_token_answers(current):
        log_debug(f"the '{STATS_USER}' account's token is in place")
        return
    token = django_shell(STATS_SETUP, f"the '{STATS_USER}' account")
    if not TOKEN.fullmatch(token):
        die(f"Paperless's shell printed no token for the '{STATS_USER}' account")
    if not stats_token_answers(token):
        die(f"/api/statistics/ refuses the '{STATS_USER}' account's token")
    # In place: Grafana bind-mounts this file and reads it as its own uid, so
    # it keeps the inode and the 0644 homepage-pre-start.sh gave it.
    with open(token_file, "w", encoding="utf-8") as handle:
        handle.write(token)
    pilib.fix_ownership(token_file)
    log(f"Stored the '{STATS_USER}' account's token for Homepage and Grafana")


def main():
    if not pilib.container_is_running(CONTAINER):
        log_debug(f"{CONTAINER} is not running; no Paperless token to hand over")
        return
    if not pilib.wait_for_health(CONTAINER, HEALTH_RETRIES):
        die(f"{CONTAINER} is not healthy; no Paperless token was checked or handed over")
    ensure_stats_token()
    if not service_enabled("openclaw"):
        log_debug("the assistant is off; no Paperless token to hand over")
        return
    people = assistant_people()
    token_dir = assistant_secret_dir("paperless")
    if not people or token_dir is None:
        log_debug("no one to give a Paperless token, or the token directory is not readable by this user")
        return
    # A timer's run that lands on a start's would otherwise write the same file twice.
    with directory_lock(token_dir):
        delete_departed_secrets(token_dir, people, "Paperless token")
        waiting = [p for p in people if not token_is_theirs(p, pilib.read_stripped(token_dir / p["agent"]))]
        if not waiting:
            log_debug("everyone's Paperless token is in place")
            return
        tokens = account_tokens(waiting)
        for person in waiting:
            token = tokens.get(person["id"])
            if token is None:
                log_debug(f"{person['agent']} has no Paperless account yet")
                continue
            write_token(person, token_dir / person["agent"], token)


if __name__ == "__main__":
    main()
