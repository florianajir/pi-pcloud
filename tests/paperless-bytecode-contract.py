"""An update of Paperless never runs the previous version's compiled code, which the
paperless_pycache volume keeps from one image to the next.

Python reuses a compiled file when its source has the date and the size recorded in it.
Some sources keep their size between two versions (version.py does), so an image that
gave its files a constant date (SOURCE_DATE_EPOCH=0, a wheel's 1980) would make the
volume unsafe.

Runs inside the started container, and changes nothing there:
  docker compose exec -T paperless python3 - < tests/paperless-bytecode-contract.py
"""

import datetime
import sys
from importlib.util import cache_from_source, source_from_cache
from pathlib import Path

VERSION = "/usr/src/paperless/src/paperless/version.py"
# Before any release this can run against, after the constants in use.
OLDEST = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC).timestamp()

cache = Path(sys.pycache_prefix or "/nonexistent")
if not (cache.is_mount() and Path(cache_from_source(VERSION)).is_file()):
    sys.exit(f"FAIL the image does not compile its code into a volume (PYTHONPYCACHEPREFIX: {sys.pycache_prefix})")

failures = []
for path in [cache, *cache.rglob("*")]:
    # The init runs Python as root: what the app could write here, it would run as root.
    if path.stat().st_uid != 0 or path.stat().st_mode & 0o022:
        failures.append(f"{path} can be written by another user than root")
    if path.suffix == ".pyc":
        source = Path(source_from_cache(path))
        if source.is_file() and source.stat().st_mtime < OLDEST:
            failures.append(f"{source} carries a constant date: an update could run the previous version's code")

print(f"paperless-bytecode-contract: {len(failures)} failures")
for failure in failures[:10]:
    print(f"  FAIL {failure}")
sys.exit(1 if failures else 0)
