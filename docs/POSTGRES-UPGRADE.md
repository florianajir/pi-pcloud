# PostgreSQL major upgrades

Every Postgres-backed service shares one cluster, each with a role and a database of its own (`SERVICES` in `config/postgres/init-databases.sh`). A major version bump moves them all at once, or none.

It is a **dump and restore**, not `pg_upgrade`: the `ghcr.io/immich-app/postgres` image ships one major's binaries, and `pg_upgrade` needs both. The restore also rebuilds the vchord indexes at the new extension version, which Immich asks for after any vchord change anyway.

`make pg-upgrade` (`scripts/pg-major-upgrade.sh`) does the migration. This page is the procedure around it: what to check first, and what to look at afterwards.

## Never start the stack on the new compose file first

The data directory moves with the major (below), so a start on the new checkout finds nothing at the new path and initialises an empty cluster, in which `config/postgres/init-databases.sh` creates every role and every database, *empty*. Every service then connects — to nothing: Nextcloud reports itself uninstalled, Immich re-runs its migrations, and both start writing. The old data is intact, but you now have two divergent clusters to merge instead of one to migrate.

Between checking out the new compose file and the end of `make pg-upgrade`, run only the commands on this page: not `make start`, `make restart`, `make update` or `make update-images`. If the host reboots mid-procedure, `pi-pcloud.service` starts the stack on its own: run the migration before anything else.

## Why the data path changes

The image keeps `PGDATA` at `/var/lib/postgresql/<major>/docker` and refuses to start with anything mounted at `/var/lib/postgresql/data`, so the mount point is the parent and the host path carries the major:

```yaml
- ${POSTGRES_DATA_LOCATION:-${DATA_LOCATION:-./data}}/postgres18:/var/lib/postgresql
```

A new major lands in a new directory beside the current one, and the upgrade **never writes to the old cluster**. That is the rollback: reverting the image and volume lines in `compose/compose-core.yaml` puts you back where you started.

`POSTGRES_DATA_LOCATION` is empty on a default install, which puts the cluster under `DATA_LOCATION`. The commands below read both from `.env`, since neither is set in your shell.

## Pre-flight

1. **Confirm the target image supports every service.** Immich is the binding constraint: its release notes give the supported Postgres range and the required vchord range, and it refuses to start outside them. The other services follow Postgres's own support window.

2. **Check the target ships vchord.** The dump's `CREATE EXTENSION` lines carry no version, so the restore installs vchord at the new image's `default_version`; no `ALTER EXTENSION` is needed during the cutover.

   ```sh
   docker run --rm --entrypoint sh <target-image> \
     -c 'cat /usr/share/postgresql/*/extension/vchord.control'
   ```

   `vchord.control` sets `superuser = true`, so the `immich` role, deliberately not a superuser, cannot install or update it. `scripts/postgres-bootstrap.sh` runs `ALTER EXTENSION ... UPDATE` as `postgres` on every start, which keeps vchord bumps *within* a major hands-off. For the same reason Immich's own `pg_dumpall` backup is off in `config/immich-server/config.yaml`; leave it off.

3. **Bump the Backrest client in the same change.** `config/backrest/Dockerfile` pins `postgresqlNN-client`, which `scripts/db-backup.sh` dumps with. A client older than the server refuses to dump, so an unbumped Backrest fails every nightly snapshot from the first night after the cutover.

4. **Check free space.** The script refuses to start without 3× the cluster size when the dumps (on `DATA_LOCATION`) and the new cluster share a filesystem, or 2× on each when `POSTGRES_DATA_LOCATION` puts them on different ones.

5. **Rehearse.** `ENV_FILE=<scratch.env> sh scripts/pg-major-upgrade.sh --to <image> --rehearse` runs the whole dump, restore and verification against the live cluster **without stopping anything**, Postgres included, and refuses `--apply`. Make the scratch file a copy of `.env` with `DATA_LOCATION` and `POSTGRES_DATA_LOCATION` pointed at spare disk, and delete the scratch cluster it leaves there afterwards.

6. **Take a backup you did not generate for this.** Run the Backrest plan so its `db-backup.sh` hooks write per-database dumps off-site, independent of the upgrade's own working files.

## The cutover

Run everything from the repository root with the stack **up**: the script dumps from the live cluster and stops what it needs to itself.

```sh
# 1. The new compose file, without starting anything.
git checkout <branch>

# 2. A globals dump the script does not take: it restores roles from
#    `pg_dumpall --roles-only`, which omits tablespaces and per-database
#    settings. This stack has none; the file proves it. It holds the role
#    password hashes, hence the umask.
(umask 077; docker exec pi-postgres pg_dumpall -U postgres --globals-only \
  > ~/pg-globals-$(date +%F).sql)

# 3. The cluster as it is now, to compare against afterwards.
docker exec pi-postgres psql -U postgres -Atc \
  "SELECT rolname, rolsuper FROM pg_roles WHERE rolcanlogin ORDER BY rolname;"
docker exec pi-postgres psql -U postgres -Atc 'SHOW server_version;'

# 4. The migration, with the image read from compose/compose-core.yaml so the two cannot drift.
make pg-upgrade to=$(grep -m1 'image: ghcr.io/immich-app/postgres:' compose/compose-core.yaml | awk '{print $2}')
```

`make pg-upgrade` then, in order: pulls the target image; **stops only the Postgres-backed services**, plus Backrest so no scheduled dump fires mid-window; dumps the roles and every database; counts every row of every table; stops Postgres; restores into a throwaway container on the new data directory; runs `ANALYZE` per database; **re-counts every table and compares the two lists whole**; and only then writes `compose/compose-core.yaml`. The counts are exact `count(*)`, not the `n_live_tup` estimate, which can be stale on small tables and would read as data loss on a perfect migration.

Pi-hole, Unbound, Headscale and Tailscale use no Postgres and keep running, so tailnet devices resolve and route throughout. The window costs the stopped services and SSO logins, since Authelia is down. The writers stop *before* the dump, so nothing written meanwhile is missing from the new cluster.

**If it fails**, the counts differ, or you interrupt it (a dropped SSH session included), the script starts the old cluster again, waits for it to answer, then starts the services it had stopped, and exits non-zero. A service that was not running before stays stopped. If one does not start, it prints the commands to run by hand. Two things are left to you:

- The checked-out compose file still names the new cluster, so `git checkout main` (or revert its image and volume lines) before any start, update or reboot.
- The unfinished `postgres<major>` directory stays for inspection, and the script refuses to run while it exists: move it aside before trying again. The dumps stay too, in `postgres-upgrade-<old>-to-<new>` under `DATA_LOCATION`. They hold every database in clear; the next attempt overwrites them, and deletes them once it succeeds.

```sh
# 5. Rebuild Backrest's pg client, then bring the stack back on the new cluster.
#    Not `make start`: it does nothing while pi-pcloud.service is active.
#    update-images rebuilds the local images and reruns the start sequence
#    without stopping the DNS/VPN path.
make update-images
```

### What the restore does not carry over

`pg_dumpall --roles-only` reproduces the source's role attributes, **`SUPERUSER` included**, and `init-databases.sh` cannot correct them: it runs only on a fresh `PGDATA`, which a restored cluster never is. `scripts/postgres-bootstrap.sh` asserts on every start that `immich` is not a superuser; verify it did:

```sh
docker exec pi-postgres psql -U postgres -Atc \
  "SELECT rolsuper FROM pg_roles WHERE rolname = 'immich';"   # must be f
```

`t` means the hook did not run or was refused: `journalctl -u pi-pcloud.service` shows an error naming what it could not repair. The fix is `ALTER ROLE immich WITH NOSUPERUSER;` as `postgres`.

The new cluster also gives the superuser `POSTGRES_PASSWORD` as a password, which the same hook removes ([why](SECURITY.md#the-shared-postgresql)). This must read `t`, and the fix is `ALTER ROLE postgres WITH PASSWORD NULL;`:

```sh
docker exec pi-postgres psql -U postgres -Atc \
  "SELECT rolpassword IS NULL FROM pg_authid WHERE rolname = 'postgres';"
```

The hook also creates the role and database of any service the source cluster lacked. It only ever creates, so a password rotated since is left alone.

A cluster restored some other way, from a Backrest dump for instance, needs the extension check too; anything listed needs `ALTER EXTENSION <name> UPDATE;` as `postgres`, which the hook does on its next run:

```sh
docker exec pi-postgres psql -U postgres -d immich -Atc \
  "SELECT name, installed_version, default_version FROM pg_available_extensions
   WHERE installed_version IS NOT NULL AND installed_version IS DISTINCT FROM default_version;"
```

## Post-cutover verification

In order: each check exercises a different failure, and the first two gate the rest.

| # | Check | How | A failure means |
|---|-------|-----|-----------------|
| 1 | Server version | `docker exec pi-postgres psql -U postgres -Atc 'SHOW server_version;'` | The container came up on the old cluster: check the mount in `compose/compose-core.yaml` |
| 2 | Every container healthy | `docker compose ps`, nothing restarting | A service cannot authenticate, or found an empty schema |
| 3 | **Authelia + LLDAP login** | Sign in at `https://auth.<HOST_NAME>` | Their data did not restore; everything else is behind this |
| 4 | **Immich upload** | Upload a photo, then check its thumbnail and that search finds it | Write path and the vchord index: a broken `clip_index` shows as empty search results, not as an error |
| 5 | **Vaultwarden** | Unlock the vault and open an entry | Its migrations did not run cleanly against restored data |
| 6 | **Nextcloud** | `docker exec -u www-data pi-nextcloud php occ status`, then `docker exec -u www-data pi-nextcloud php occ db:add-missing-indices` | Expect `installed: true` and no index added; a role password other than `NC_dbpassword` shows here first |
| 7 | **Open WebUI** | Open a past conversation, not just the login page | It reads an empty database instead of the restored history |
| 8 | Backups | Run the Backrest plan by hand; every `db-backup.sh` hook must succeed | Backrest still has the old client: step 5 did not rebuild it |
| 9 | Row counts | Already compared by the script; `--keep-dumps` keeps `counts.before` and `counts.after` for a second look | — |

Once all nine pass, delete the old cluster. It is the rollback and cannot be regenerated, so keep it until you are sure:

```sh
old=18   # the major you upgraded from
data=$(sed -n 's/^DATA_LOCATION=//p' .env)
pgdata=$(sed -n 's/^POSTGRES_DATA_LOCATION=//p' .env)
sudo rm -rf "${pgdata:-${data:-./data}}/postgres$old"
```

## Rollback

This is for a cutover that completed; [one that failed](#the-cutover) has already gone back by itself. The old cluster was never written to, so rollback is complete:

```sh
make stop
git checkout main             # or revert the image and volume lines in compose/compose-core.yaml
docker compose build backrest # back to the old client major
make start
```

Anything written to the new cluster since the cutover is lost, which is the reason to run the verification promptly. Move the new `postgres<major>` directory aside before trying again: the script refuses to run while it exists.

## Moving the cluster to another disk

Unrelated to major versions: `POSTGRES_DATA_LOCATION` chooses the disk the cluster sits on, `DATA_LOCATION` by default. Set it when `DATA_LOCATION` is a large external or rotational disk ([Architecture → Where the data is](ARCHITECTURE.md#where-the-data-is)). There is no script for this one-off, and the copy must keep numeric ownership exactly.

```sh
# 1. Stop everything: the cluster must not run while it is copied.
make stop

# 2. Copy with numeric ids: PGDATA is 999:0, mode 0700, inside the container,
#    and -a without --numeric-ids rewrites a uid whose name differs on the host.
#    postgres18 is the directory in compose/compose-core.yaml's volume line.
data=$(sed -n 's/^DATA_LOCATION=//p' .env)
sudo mkdir -p /new/disk
sudo rsync -aHAX --numeric-ids --info=progress2 \
  "${data:-./data}/postgres18" /new/disk/

# 3. Point the stack at it and start. POSTGRES_DATA_LOCATION is a root: the
#    cluster lands in <POSTGRES_DATA_LOCATION>/postgres<major>.
$EDITOR .env                 # POSTGRES_DATA_LOCATION=/new/disk
make start

# 4. Prove the server runs on the new disk. Only the mount shows it:
#    `SHOW data_directory` is the path inside the container, the same either way.
docker inspect pi-postgres --format \
  '{{range .Mounts}}{{.Source}} -> {{.Destination}}{{"\n"}}{{end}}'

# 5. And that the data came along, rather than a fresh cluster initialised on
#    an empty directory.
docker exec pi-postgres psql -U postgres -Atc \
  'SELECT datname, pg_size_pretty(pg_database_size(datname)) FROM pg_database
    WHERE NOT datistemplate ORDER BY 1;'
```

Then sign in through Authelia, which proves Postgres, Redis and LLDAP together, and open one Immich photo.

Keep the old directory until you are satisfied; deleting it is the last step, not part of the move. While it exists, rollback is emptying `POSTGRES_DATA_LOCATION` in `.env` and running `make restart`.

On a rotational destination, set `DB_STORAGE_TYPE: HDD` on the postgres service in `compose/compose-core.yaml`: the image defaults to `SSD` and tunes `effective_io_concurrency` and `random_page_cost` for flash.
