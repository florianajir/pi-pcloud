# The Socket.IO client scripts/uptime-kuma-bootstrap.py drives Uptime Kuma with:
# its monitors and notifications have no other API. That hook runs it, as no
# service does, and builds it only when a file of this directory changes.
FROM python:3.15.3-slim

COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir --disable-pip-version-check --root-user-action=ignore -r /tmp/requirements.txt
