#!/usr/bin/env python3
"""Pre-start: the bind-source directories of the selected services, created
before `docker compose up` would create them root-owned, where a container that
runs as a uid of its own cannot write.

Read from the compose render, so a service's data directory needs no hook of its
own. Only directories under the project or DATA_LOCATION, and only binds compose
itself may create: a file a hook generates is bound with `create_host_path:
false`, which makes `up` refuse to start without it instead of mounting an empty
directory in its place, and is skipped here.

A directory belongs to the uid:gid the services writing into it declare (their
`user:`, else PUID/PGID), through a read-write bind of it or of a directory above
it, and to the project owner when none declares one. A missing one is created
that way. An existing bind source such a writer declares is handed to it when it
belongs to anyone else: the directory itself, never what is in it, since a chown
moves a file's ctime and restic then reads the whole file again.

The first pre-start hook (scripts/run-hooks.sh), so the hooks after it write into
directories that exist. Idempotent.
"""

import json
import os
import re
import sys
from pathlib import Path, PurePosixPath
from typing import NamedTuple

from pilib import (
    PROJECT_DIR,
    compose,
    die,
    fix_ownership,
    log,
    log_debug,
    log_error,
    log_warn,
    resolve_data_location_path,
)

USER_SPEC = re.compile(r"(\d+):(\d+)")

Owner = tuple[int, int]


class Bind(NamedTuple):
    service: str
    source: PurePosixPath
    writes: bool
    creatable: bool
    owner: Owner | None


def declared_owner(service: dict) -> Owner | None:
    match = USER_SPEC.fullmatch(str(service.get("user") or ""))
    if match:
        return int(match[1]), int(match[2])
    environment = service.get("environment") or {}
    uid, gid = str(environment.get("PUID") or ""), str(environment.get("PGID") or "")
    if uid.isdigit() and gid.isdigit():
        return int(uid), int(gid)
    return None


def bind_mounts(services: dict) -> list[Bind]:
    binds = []
    for name, service in services.items():
        owner = declared_owner(service)
        for volume in service.get("volumes") or []:
            if volume.get("type") != "bind" or not volume.get("source"):
                continue
            binds.append(
                Bind(
                    service=name,
                    source=PurePosixPath(volume["source"]),
                    writes=not volume.get("read_only", False),
                    creatable=(volume.get("bind") or {}).get("create_host_path", True) is not False,
                    owner=owner,
                )
            )
    return binds


def writers(binds: list[Bind], path: PurePosixPath) -> dict[Owner, list[str]]:
    """The owners the services able to write into `path` declare, each with the
    names of those services."""
    found = {}
    for bind in binds:
        if bind.writes and bind.owner and (bind.source == path or bind.source in path.parents):
            names = found.setdefault(bind.owner, [])
            if bind.service not in names:
                names.append(bind.service)
    return found


def owner_of(binds: list[Bind], path: PurePosixPath) -> tuple[Owner | None, list[str]]:
    owners = writers(binds, path)
    if len(owners) == 1:
        return next(iter(owners.items()))
    return None, []


def owner_conflicts(binds: list[Bind]) -> list[str]:
    messages = []
    for source in sorted({bind.source for bind in binds if bind.creatable}):
        owners = writers(binds, source)
        if len(owners) > 1:
            named = "; ".join(f"{', '.join(names)} as {uid}:{gid}" for (uid, gid), names in owners.items())
            messages.append(f"{source} is written by {named}")
    return messages


def under(path: PurePosixPath, roots: set[PurePosixPath]) -> bool:
    return any(root in path.parents for root in roots)


def directories(binds: list[Bind], roots: set[PurePosixPath]) -> list[PurePosixPath]:
    """The bind sources compose would create, strictly below a root, parents
    first. A path some service binds as a file is never one of them."""
    files = {bind.source for bind in binds if not bind.creatable}
    found = {bind.source for bind in binds if bind.creatable and under(bind.source, roots)} - files
    return sorted(found, key=lambda path: (len(path.parts), str(path)))


def hand_over(path: Path, owner: Owner, names: list[str]) -> None:
    try:
        os.chown(path, *owner)
    except OSError:
        log_warn(f"could not hand {path} to {owner[0]}:{owner[1]} (needs root): {', '.join(names)} cannot write there")


def create(binds: list[Bind], path: Path, roots: set[PurePosixPath]) -> None:
    """mkdir -p, giving every directory it makes the owner above - none to one
    outside the roots, which is not the stack's."""
    missing = []
    current = path
    while not current.exists():
        missing.append(current)
        current = current.parent
    for directory in reversed(missing):
        directory.mkdir()
        if directory not in roots and not under(directory, roots):
            continue
        owner, names = owner_of(binds, directory)
        if owner:
            log(f"Created {directory} for {', '.join(names)} ({owner[0]}:{owner[1]})")
            hand_over(directory, owner, names)
        else:
            log(f"Created {directory}")
            fix_ownership(directory)


def ensure(binds: list[Bind], roots: set[PurePosixPath]) -> bool:
    for message in owner_conflicts(binds):
        log_warn(f"{message}: no owner suits them all, so none is applied")
    ok = True
    for source in directories(binds, roots):
        path = Path(source)
        try:
            if not path.exists():
                create(binds, path, roots)
                continue
            owner, names = owner_of(binds, source)
            if owner and path.is_dir() and not path.is_symlink():
                stat = path.stat()
                if (stat.st_uid, stat.st_gid) != owner:
                    log(f"Handing {path} to {', '.join(names)} ({owner[0]}:{owner[1]})")
                    hand_over(path, owner, names)
        except OSError as error:
            log_error(f"{path}: {error.strerror}")
            ok = False
    return ok


def roots_of(*paths: Path) -> set[PurePosixPath]:
    """Each root as written and resolved: compose resolves the project directory
    through its symlinks, and takes an absolute DATA_LOCATION as written."""
    return {PurePosixPath(form) for path in paths for form in (path, path.resolve())}


def main() -> None:
    render = compose("config", "--format", "json")
    if render.returncode != 0:
        die("docker compose could not render the project (`docker compose config --quiet` says why)")
    services = json.loads(render.stdout).get("services") or {}
    selected = os.environ.get("SELECTED_SERVICES", "").split()
    if selected:
        services = {name: spec for name, spec in services.items() if name in selected}

    if not ensure(bind_mounts(services), roots_of(PROJECT_DIR, resolve_data_location_path())):
        sys.exit(1)
    log_debug(f"Bind sources of {len(services)} services in place")


if __name__ == "__main__":
    main()
