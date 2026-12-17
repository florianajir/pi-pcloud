# The Socket.IO client scripts/uptime-kuma-bootstrap.py drives Uptime Kuma with:
# its monitors and notifications have no other API. That hook builds and runs
# it, as no service does, so the packages come from the layer cache rather than
# from PyPI at every start.
FROM python:3.15.3-slim

COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir --disable-pip-version-check --root-user-action=ignore -r /tmp/requirements.txt
