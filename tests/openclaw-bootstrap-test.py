#!/usr/bin/env python3
"""openclaw-bootstrap.py when the memory indexes cannot be rebuilt: the gateway
comes back and every other step still runs, then the script fails. CI's stack
boot depends on that status to refuse an image whose memory command changed."""

import subprocess
import tempfile
from pathlib import Path

from testlib import check, exit_and_stderr, finish, load_script

bootstrap = load_script("openclaw-bootstrap.py")


def run_main(reindex_status):
    """main() with a memory scope that changed: (exit status, the steps taken)."""
    steps = []

    def step(name, result=None):
        return lambda *_args, **_kwargs: steps.append(name) or result

    def docker(*args):
        steps.append(f"docker {args[0]}")
        return subprocess.CompletedProcess(args, 0, "", "")

    with tempfile.TemporaryDirectory() as work:
        stubs = {
            "data_dir": lambda: Path(work),
            "docker": docker,
            "stop_gateway": step("stop", True),
            "run_reindex": step("reindex", subprocess.CompletedProcess([], reindex_status, "", "refused")),
            "memory_scope": lambda: "scope",
            "get_env_value": lambda _key: "test.local",
            "assistant_matrix_password": lambda: "unused",
            "assistant_people": list,
            "fix_ownership": lambda _path: None,
            "ensure_household_rules": step("rules"),
            "ensure_nextcloud_app_passwords": step("nextcloud"),
            "ensure_assistant_rooms": step("rooms"),
            **{
                name: lambda *_args: False
                for name in ("ensure_plugins", "ensure_bot_account", "sync_from_lldap", "ensure_family_room")
            },
            "runs_stale_config": lambda: False,
        }
        for name, stub in stubs.items():
            setattr(bootstrap, name, stub)
        bootstrap.pilib.wait_for_container = bootstrap.pilib.wait_for_health = lambda *_args: True
        status, _ = exit_and_stderr(bootstrap.main)
        return status, steps, (Path(work) / bootstrap.MEMORY_SCOPE_FILE).exists()


def main():
    everything = ["stop", "reindex", "docker start", "rules", "nextcloud", "rooms"]
    status, steps, recorded = run_main(reindex_status=0)
    check(status == 0 and recorded, f"a rebuilt index is recorded and succeeds: exit {status}, recorded {recorded}")
    check(steps == everything, f"the steps around a rebuild: {steps}")
    status, steps, recorded = run_main(reindex_status=1)
    check(status == 1, f"a refused rebuild fails the bootstrap: exit {status}")
    check(not recorded, "a refused rebuild leaves the scope unrecorded, so the next start retries")
    check(steps == everything, f"a refused rebuild skips no other step: {steps}")
    finish()


if __name__ == "__main__":
    main()
