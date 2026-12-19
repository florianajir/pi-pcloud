#!/usr/bin/env python3
"""Which compose service scripts/uptime-kuma-bootstrap.py files each container
under: a container it cannot place gets no monitor."""

import sys
import tempfile
import types
from pathlib import Path

from testlib import check, finish, load_script

# Imported for the client only, and installed only in the bootstrap's image.
sys.modules.setdefault("socketio", types.ModuleType("socketio"))
bootstrap = load_script("uptime-kuma-bootstrap.py")

COMPOSE = """\
x-defaults: &defaults
  restart: unless-stopped
  lookalike:
    container_name: pi-lookalike

services:
  plain:
    container_name: pi-plain
  anchored: &anchored
    <<: *defaults
    container_name: pi-anchored
  commented:  # a note
    container_name: pi-commented  # another
  nameless:
    image: example/nameless:1

volumes:
  data:
"""


def main():
    with tempfile.TemporaryDirectory() as tmp:
        (Path(tmp) / "compose").mkdir()
        (Path(tmp) / "compose" / "compose-core.yaml").write_text(COMPOSE, encoding="utf-8")
        found = bootstrap.container_services_from_compose(tmp)
    check(found.get("pi-plain") == "plain", f"a plain service key: {found}")
    check(found.get("pi-anchored") == "anchored", f"a key carrying an anchor: {found}")
    check(found.get("pi-commented") == "commented", f"a key followed by a comment: {found}")
    check("pi-lookalike" not in found, f"a key under an x- block is no service: {found}")
    check(list(found) == ["pi-plain", "pi-anchored", "pi-commented"], f"in file order: {list(found)}")
    finish()


if __name__ == "__main__":
    main()
