#!/usr/bin/env python3
"""Every env file lib.sh's ensure_env_secrets writes is gitignored, and so is
the <file>.bak.<timestamp> copy it leaves before dropping a key: both hold
plaintext secrets that `git add -A` would otherwise commit."""

import re
import subprocess

from testlib import ROOT, check, finish

CALL = re.compile(r'^\s*ensure_env_secrets\s+"([^"]+)"', re.M)
ASSIGN = re.compile(r'^\s*(?:local\s+)?([A-Z_][A-Z0-9_]*)="([^"]*)"', re.M)
REF = re.compile(r"\$\{([A-Z_][A-Z0-9_]*)(?::-([^}]*))?\}|\$([A-Z_][A-Z0-9_]*)")


def resolve(value, assignments):
    """Expand $VAR, ${VAR} and ${VAR:-default}, with PROJECT_DIR as the repository
    root and DATA_LOCATION at its default, inside it."""
    value = value.replace("$(resolve_data_location_path)", "data")
    for _ in range(5):

        def expand(match):
            name = match.group(1) or match.group(3)
            if name == "PROJECT_DIR":
                return ""
            if match.group(2) is not None:
                return match.group(2)
            return assignments.get(name, match.group(0))

        value = REF.sub(expand, value)
    return value


def ignored(path):
    return subprocess.run(["git", "-C", str(ROOT), "check-ignore", "--no-index", "-q", path]).returncode == 0


def main():
    lib_assignments = dict(ASSIGN.findall((ROOT / "scripts/lib.sh").read_text()))
    found = 0
    for script in sorted((ROOT / "scripts").glob("*.sh")):
        if script.name == "lib.sh":
            continue
        text = script.read_text()
        assignments = {**lib_assignments, **dict(ASSIGN.findall(text))}
        for raw in CALL.findall(text):
            found += 1
            path = resolve(raw, assignments).lstrip("/")
            check("$" not in path, f"{script.name}: could not resolve {raw}")
            check(ignored(path), f"{script.name}: {path} is not gitignored")
            check(ignored(f"{path}.bak.20260101-000000"), f"{script.name}: {path}.bak.* is not gitignored")
    check(found > 0, "found no ensure_env_secrets caller")
    finish()


if __name__ == "__main__":
    main()
