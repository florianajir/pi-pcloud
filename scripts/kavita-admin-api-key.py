#!/usr/bin/env python3
"""Print a Kavita admin's API key, or nothing. Usage: kavita-admin-api-key.py [container]

Read from kavita.db rather than the API because our own OIDC config sets
DisablePasswordAuthentication, so there is no credential a script could log in
with - and the one endpoint that works without a password
(/api/Plugin/authenticate) needs this very key. Copied out with docker cp
because the volume is not host-readable without root; the -wal file comes too,
or a key created since the last checkpoint would be missed.

Called through lib.sh's kavita_admin_api_key, which turns any failure into empty
output: the schema is not stable across Kavita majors, and a widget key is never
worth failing a boot over.
"""

import contextlib
import sqlite3
import sys
import tempfile
from pathlib import Path

from pilib import container_is_running, docker

# Kavita 0.9.x keeps API keys in AppUserAuthKey, not AspNetUsers.ApiKey (always NULL).
ADMIN_KEY_QUERY = """
    select k.Key from AppUserAuthKey k
    join AspNetUserRoles ur on ur.UserId = k.AppUserId
    join AspNetRoles r on r.Id = ur.RoleId
    where r.Name = 'Admin' and k.Name = 'opds'
    order by k.AppUserId limit 1
"""


def main() -> int:
    container = sys.argv[1] if len(sys.argv) > 1 else "pi-kavita"
    if not container_is_running(container):
        return 0
    with tempfile.TemporaryDirectory() as tmp:
        db = Path(tmp) / "kavita.db"
        if docker("cp", f"{container}:/config/kavita.db", str(db)).returncode != 0:
            return 0
        docker("cp", f"{container}:/config/kavita.db-wal", f"{db}-wal")
        with contextlib.closing(sqlite3.connect(f"file:{db}?mode=ro", uri=True)) as conn:
            row = conn.execute(ADMIN_KEY_QUERY).fetchone()
    if row and row[0]:
        print(row[0], end="")
    return 0


if __name__ == "__main__":
    sys.exit(main())
