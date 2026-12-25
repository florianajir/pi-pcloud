#!/usr/bin/env python3
"""The post-start hooks that need their service answering fail when it runs without
getting healthy, and leave a stopped one alone."""

import tempfile
from pathlib import Path

from testlib import check, exit_and_stderr, finish, load_script

NAMES = (
    "immich-server-bootstrap.py", "paperless-bootstrap.py", "n8n-bootstrap.py", "nextcloud-groups-bootstrap.py",
)  # fmt: skip
HOOKS = {name: load_script(name) for name in NAMES}


def main():
    immich = HOOKS["immich-server-bootstrap.py"]
    pilib = immich.pilib
    # Whatever is not stubbed must not reach a stack running on this host.
    pilib.docker = None
    pilib.container_env_value = lambda *_args: "set"
    pilib.wait_for_health = lambda *_args: False
    with tempfile.TemporaryDirectory() as key_dir:
        immich.service_enabled = lambda _service: True
        immich.assistant_people = lambda: [{"agent": "alice", "email": "alice@example.com"}]
        immich.assistant_secret_dir = lambda _plugin: Path(key_dir)
        for name, hook in HOOKS.items():
            pilib.container_is_running = lambda _name: True
            status, messages = exit_and_stderr(hook.main)
            check(
                status == 1 and f"ERROR: {hook.CONTAINER} is not healthy" in messages,
                f"{name} fails, naming the container that is not healthy: {status} {messages}",
            )
            pilib.container_is_running = lambda _name: False
            status, messages = exit_and_stderr(hook.main)
            check((status, messages) == (0, ""), f"{name} leaves a stopped container alone: {status} {messages}")
    finish()


if __name__ == "__main__":
    main()
