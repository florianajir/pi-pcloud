#!/usr/bin/env python3
"""scripts/bind-sources.py against a fixture render and a throwaway tree: which
directories it creates, whom it gives each to, what it leaves alone, and that a
second run changes nothing. No docker: the render is handed to it.

Owners other than the runner's own cannot be applied without root, so the
ownership the plan computes is checked on the plan for those, on disk for the
runner's own uid, and through a recorded os.chown for an existing install."""

import contextlib
import importlib.util
import io
import json
import os
import sys
import tempfile
from pathlib import Path, PurePosixPath
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
spec = importlib.util.spec_from_file_location("bind_sources", ROOT / "scripts" / "bind-sources.py")
step = importlib.util.module_from_spec(spec)
spec.loader.exec_module(step)

failures = []
passed = 0


def check(condition, message):
    global passed
    if condition:
        passed += 1
    else:
        failures.append(message)
        print(f"  FAIL {message}")


def bind(source, read_only=False, creatable=True):
    volume = {"type": "bind", "source": str(source), "target": "/x", "read_only": read_only}
    if not creatable:
        volume["bind"] = {"create_host_path": False}
    return volume


def render(data, project, me):
    """A render shaped like `docker compose config --format json`."""
    return {
        "services": {
            # Declares a user: the directory it writes, and what it writes below
            # through another service's bind, are its own.
            "writer": {"user": "4242:4343", "volumes": [bind(data / "shared")]},
            "nested": {"volumes": [bind(data / "shared" / "inbox", read_only=True)]},
            # A writer with no user of its own keeps the directory it writes from
            # a declared writer above it.
            "backup": {"volumes": [bind(data / "shared" / "dumps")]},
            # PUID/PGID, the linuxserver spelling, count as a declared user.
            "mine": {"environment": {"PUID": str(me[0]), "PGID": str(me[1])}, "volumes": [bind(data / "mine")]},
            # A read-only bind gives no claim on the directory.
            "reader": {"user": "5555:5555", "volumes": [bind(data / "plain" / "deep", read_only=True)]},
            # A file a hook generates, and the same path bound short elsewhere.
            "secret": {"volumes": [bind(data / "generated.conf", creatable=False)]},
            "secret-again": {"volumes": [bind(data / "generated.conf")]},
            "config": {"volumes": [bind(project / "config" / "app")]},
            "outside": {"volumes": [bind("/proc"), bind(data.parent / "elsewhere")]},
            "volume-only": {"volumes": [{"type": "volume", "source": "named", "target": "/v"}]},
        }
    }


def run(config, project, data):
    """main() against the fixture render; returns (exit code, stderr)."""
    step.compose = lambda *args: SimpleNamespace(returncode=0, stdout=json.dumps(config))
    step.PROJECT_DIR = project
    step.resolve_data_location_path = lambda: data
    stderr = io.StringIO()
    code = 0
    with contextlib.redirect_stderr(stderr):
        try:
            step.main()
        except SystemExit as error:
            code = error.code or 0
    return code, stderr.getvalue()


with tempfile.TemporaryDirectory() as tmp:
    tmp = Path(tmp)
    project, data = tmp / "project", tmp / "data"
    project.mkdir()
    me = (os.getuid(), os.getgid())
    config = render(data, project, me)
    binds = step.bind_mounts(config["services"])
    roots = step.roots_of(project, data)

    # --- the plan ---------------------------------------------------------------
    print("the plan")

    def owner(path):
        return step.owner_of(binds, PurePosixPath(path))[0]

    check(owner(data / "shared") == (4242, 4343), "a declared user owns the directory it writes")
    check(owner(data / "shared" / "inbox") == (4242, 4343), "and one below it that another service binds")
    check(owner(data / "mine") == me, "PUID/PGID declare a user too")
    check(owner(data / "plain" / "deep") is None, "a read-only bind claims nothing")
    check(owner(project / "config" / "app") is None, "a service with no user claims nothing")
    check(owner(data / "shared" / "dumps") is None, "but keeps what it writes from a declared writer above it")
    planned = step.directories(binds, roots)
    check(PurePosixPath(data / "generated.conf") not in planned, "a create_host_path: false path is never a directory")
    check(PurePosixPath("/proc") not in planned, "nothing outside the project or DATA_LOCATION")
    check(PurePosixPath(data.parent / "elsewhere") not in planned, "not even next to DATA_LOCATION")
    check(step.owner_conflicts(binds) == [], "one writer per directory is no conflict")
    clash = [*binds, step.Bind("other", PurePosixPath(data / "shared" / "inbox"), "/x", True, True, (33, 33))]
    conflicts = step.owner_conflicts(clash)
    check(len(conflicts) == 1 and "writer as 4242:4343" in conflicts[0] and "other as 33:33" in conflicts[0],
          f"two users writing one directory are reported, both named: {conflicts}")  # fmt: skip
    check(step.owner_of(clash, PurePosixPath(data / "shared" / "inbox"))[0] is None, "and neither is applied")

    # --- a run on disk ---------------------------------------------------------
    print("a run")
    config["services"]["writer"].pop("user")
    code, logged = run(config, project, data)
    check(code == 0, f"the first run succeeds (exit {code}): {logged}")
    for path in ("shared", "shared/inbox", "shared/dumps", "mine", "plain/deep"):
        made = data / path
        check(made.is_dir(), f"{path} is created as a directory")
        check(made.exists() and made.stat().st_uid == me[0], f"{path} belongs to the runner, not root")
    check((project / "config" / "app").is_dir(), "a directory under the project is created too")
    check(not (data / "generated.conf").exists(), "a generated file's path is left for its hook")
    check(not (data.parent / "elsewhere").exists(), "a path outside the roots is left to compose")
    check("Created" in logged, "what it created is logged")

    code, logged = run(config, project, data)
    check(code == 0, f"the second run succeeds (exit {code})")
    check(logged == "", f"and has nothing to do or say: {logged!r}")

    # --- an existing install ------------------------------------------------------
    # os.chown recorded rather than run, so the hand-over is checked without root.
    print("an existing install")
    installed = tmp / "installed"
    for path in ("taken/inside", "taken/dumps", "mine"):
        (installed / path).mkdir(parents=True)
    (installed / "taken" / "file").write_text("x")
    existing = {
        "services": {
            "taker": {"user": "4242:4343", "volumes": [bind(installed / "taken")]},
            "backup": {"volumes": [bind(installed / "taken" / "dumps")]},
            "keeper": {"user": f"{me[0]}:{me[1]}", "volumes": [bind(installed / "mine")]},
        }
    }
    chowned = []
    real_chown = os.chown
    os.chown = lambda path, uid, gid: chowned.append(Path(path))
    try:
        code, logged = run(existing, project, installed)
    finally:
        os.chown = real_chown
    taken = installed / "taken"
    check(code == 0, f"a run over existing directories succeeds (exit {code}): {logged}")
    check(chowned == [taken], f"only the declared writer's own directory is handed over: {chowned}")
    check(taken / "inside" not in chowned and taken / "file" not in chowned, "by itself, never what is in it")
    check(taken / "dumps" not in chowned, "nor one a writer with no user binds itself")
    check(installed / "mine" not in chowned, "nor one that already belongs to its writer")
    check(f"Handing {taken}" in logged, "and the hand-over is logged")

    # A directory it cannot create is a failure, not a warning.
    (data / "locked").mkdir()
    (data / "locked").chmod(0o500)
    config["services"]["blocked"] = {"volumes": [bind(data / "locked" / "inside")]}
    code, logged = run(config, project, data)
    (data / "locked").chmod(0o700)
    if me[0] != 0:
        check(code == 1, f"an uncreatable directory fails the hook (exit {code})")
        check("locked/inside" in logged, "and names the path")

print(f"bind-sources: {passed} passed, {len(failures)} failed")
sys.exit(1 if failures else 0)
