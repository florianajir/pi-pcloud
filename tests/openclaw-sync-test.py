#!/usr/bin/env python3
"""openclaw-sync.py's exit status: with --strict, 0 only when the volume holds
all that was edited in Forgejo, which services.sh prune removes next. Without
it, 0 all the same: to the timer, a Forgejo that is down is no failure."""

import json
import signal
import subprocess
import tempfile
import time
from pathlib import Path

from testlib import check, exit_and_stderr, finish, load_script

sync = load_script("openclaw-sync.py")
PEOPLE = json.dumps([{"agent": "alice", "name": "Alice"}])


def run(*flags, down="", healthy=True, owner="owner", provisioned=False, people=PEOPLE, refused=(), waits=0):
    """main() while <down> is not running and docker refuses the commands with a
    word of <refused>, which may be any part of a script: (exit status, what it
    wrote to stderr)."""

    def docker(*args, **_kwargs):
        code = int(any(word in args or (" " in word and word in " ".join(args)) for word in refused))
        return subprocess.CompletedProcess(args, code, "c0ffee" if "rev-parse" in args else "", "")

    with tempfile.TemporaryDirectory() as work:
        data_dir = Path(work, "openclaw")
        data_dir.mkdir()
        (data_dir / "people.json").write_text(people)
        if provisioned:
            (data_dir / "forgejo-provisioned").write_text("owner\n")
        stubs = {
            "assistant_data_dir": lambda: data_dir,
            "wait_for_other_passes": lambda _data_dir: time.sleep(waits),
            "gateway_image_and_volume": lambda _container: ("image", "volume"),
            "get_env_value": lambda _key: "test.local",
            "ensure_forgejo": lambda *_args: owner,
            "review_quarantined_memory": lambda *_args: None,
            "docker": docker,
        }
        for name, stub in stubs.items():
            setattr(sync, name, stub)
        sync.pilib.container_is_running = lambda name: name != down
        sync.pilib.container_is_healthy = lambda _name: healthy
        sync.sys.argv = ["openclaw-sync.py", *flags]

        def main():
            raise SystemExit(sync.main())

        try:
            return exit_and_stderr(main)
        finally:
            signal.alarm(0)


def main():
    left_behind = {
        "OpenClaw is down": {"down": sync.CONTAINER},
        "Forgejo is down": {"down": sync.FORGEJO},
        "Forgejo is not healthy": {"healthy": False},
        "a person's branch conflicts": {"refused": ("merge-base", "merge")},
        "Forgejo refuses the push": {"refused": ("push",)},
        "an empty workspace's branch cannot be fetched": {
            "refused": ("rev-parse", "+refs/heads/alice:refs/remotes/origin/alice")
        },
        "the knowledge base cannot be fetched": {"refused": ("--prune",)},
        "the knowledge base cannot be exported": {"refused": ("archive -o",)},
        "the repositories' owner is no longer known": {"owner": "", "provisioned": True},
    }
    for name, state in left_behind.items():
        status, messages = run("--strict", **state)
        check(status == 1, f"--strict fails when {name}: {status} {messages}")
        status, messages = run(**state)
        check(status == 0, f"without it, a pass succeeds when {name}: {status} {messages}")

    for name, state in {"a whole pass": {}, "a Forgejo with nothing to bring back": {"owner": ""}}.items():
        status, messages = run("--strict", **state)
        check(status == 0, f"--strict succeeds on {name}: {status} {messages}")

    for flags in ((), ("--strict",)):
        status, messages = run(*flags, people="[{")
        check(status == 1 and "people.json" in messages, f"a damaged list of people fails{flags}: {status} {messages}")

    sync.STRICT_SECONDS = 1
    status, messages = run("--strict", waits=10)
    check(status == 1 and "more than 1 s" in messages, f"--strict gives up in time: {status} {messages}")
    finish()


if __name__ == "__main__":
    main()
