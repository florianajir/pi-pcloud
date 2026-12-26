"""Paperless-ngx's container and Django shell, for the scripts that need what
Paperless has no command or API for: an account's token, above all."""

import re
import subprocess

import pilib
from pilib import die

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

# Preceded by EMAIL.
ACCOUNT_TOKEN = """
from django.contrib.auth.models import User
from rest_framework.authtoken.models import Token
user = User.objects.filter(email__iexact=EMAIL, is_active=True).first()
print(Token.objects.get_or_create(user=user)[0].key if user else "no account")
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


def account_token(email, purpose):
    """The API token of the account with this address, or "" when it has yet to
    sign in. The one it has already, so that nothing using it stops working."""
    token = django_shell(f"EMAIL = {email!r}\n{ACCOUNT_TOKEN}", purpose)
    if token == "no account":
        return ""
    if not TOKEN.fullmatch(token):
        # Never the line itself: it may hold the token.
        die(f"Paperless's shell printed no token for {purpose}: has its token model changed?")
    return token
