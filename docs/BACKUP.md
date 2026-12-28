# Backups & restore

Backrest (restic) snapshots the stack's state every night to an S3 bucket, encrypted
and deduplicated, and keeps a second, local copy of the settings on the data disk. This page
covers what a snapshot holds, how the data that cannot be copied file by file is
handled, and how to rebuild the stack on new hardware.

## What is backed up

| | `s3-backup` | `usb-env` |
|---|---|---|
| **Defined in** | `config/backrest/config.json.template` | `scripts/backrest-pre-start.sh` |
| **Runs** | Nightly at 04:00 | Nightly at 02:00 |
| **Backs up** | `/userdata/`: every service volume listed below, the database dumps and SQLite copies, the settings | The settings alone: `.env`, `config/` and `compose.override.yaml` — see [The settings, twice](#the-settings-twice) |
| **Destination** | Your S3 bucket (repository `s3`) | `${DATA_LOCATION}/backrest/repos/env` (repository `usb`) |
| **Retention** | 7 daily, 4 weekly, 4 monthly | 30 daily, 12 weekly, 12 monthly |
| **Prune** | Sundays 03:00, leaving up to 25% unused space | Sundays 02:30, same |
| **Integrity check** | Monthly, re-reading 5% of the pack data | Monthly, re-reading all of it |
| **On failure** | High-priority push to ntfy `monitoring`; stale locks are released before every run | Same; a failed `.env` copy fails the run |

`s3-backup` holds: Immich, Nextcloud (data, config, themes), LLDAP, Vaultwarden, Uptime
Kuma, Authelia (config and secrets), the passwords of the Postgres roles that do not
share `PASSWORD`, Beszel, Open WebUI, Headscale (node keys, ACLs), Headplane, the Pi's
Tailscale node, n8n (its database and its workflows' `/files`), ntfy (users and ACLs),
Kavita, Pi-hole, Traefik's ACME certificates, qBittorrent, Prowlarr, Kapowarr, Lidarr
(the artists followed, not the music), Shelfmark, Audiobookshelf (`/config` and the
covers), Navidrome (accounts, playlists, play counts), Trackhop (each person's syncs,
settings and sign-ins), yubal (the playlists followed), digarr (the key that decrypts
the credentials in its database), FreshRSS, Trilium, Yuvomi (its nightly copies and the
key that opens them), changedetection.io, Paperless-ngx (originals, archive copies,
consumption queue), Forgejo (repositories and LFS objects: a branch pushed only here
exists nowhere else), Agentgateway, AIOStreams, AIOMetadata, Tuwunel (uploads and its
own database backup) and OpenClaw (workspaces, sessions, Matrix crypto state, and what
its hooks keep: the family room, each person's choices and tokens), and the weekly
check's records. The authoritative list is the `backrest` service's volumes in
`compose/compose-monitoring.yaml`: everything mounted under `/userdata/` is in the
snapshot.

**Excluded** (regenerable, or replaced by a consistent copy below): caches, previews,
thumbnails and model caches; logs, and every SQLite `-wal`/`-shm`; Pi-hole's query log,
list cache, `gravity.db` and its backups; Forgejo's indexes, queues, sessions and
archives; Paperless-ngx's search index, thumbnails and task schedule; Lidarr's artwork;
Trilium's own rotating copies; Yuvomi's live database; OpenClaw's installed plugin, sync
checkouts and knowledge-base export. `/userdata/tuwunel-backups/**` is re-included after
the `*.log` exclusion, because its RocksDB write-ahead logs carry that extension, and so
are n8n's `/files` and the files people keep in Nextcloud, where such a file is theirs.

**Not backed up at all:** the media libraries and downloads (`download/`, `comics/`,
`manga/` under `DATA_LOCATION`), the rest of Audiobookshelf's `/metadata` (caches), the
Postgres cluster's files (the dumps replace them), Tuwunel's live database (its own
backup is taken instead), Nextcloud's code, the Beszel agent's identity, and directories
holding only caches or re-downloadable data: model weights, Prometheus and Grafana,
Redis, SearXNG, StremThru, gluetun's server list, ntfy's recent messages, Backrest's own
history. ddns-updater's volume is set again from `.env`, and Dockhand's sign-in and ntfy
channel by its hook: what was added in its UI is lost. Secrets the start hooks generate
(`*-secrets/` and `redis/` under `DATA_LOCATION`) are written again on the next start;
for Vaultwarden, `/admin` then takes a new token. The authoritative list, with each
one's reason, is `NOT_BACKED_UP` in `tests/compose-invariants.py`.

**Configuration.** Set the `S3_*` and `BACKREST_*` variables
([Configuration](CONFIGURATION.md#backrest-restic-backups)). Without complete S3
credentials, the `s3` repository and the `s3-backup` plan are left out: nothing under
`/userdata` is backed up and no database dump runs, only `usb-env`.
`scripts/backrest-pre-start.sh` renders `config/backrest/config.json` from the template
**only when it does not exist yet**, so a later template change, or S3 credentials added
afterwards, reach an existing install only once that file is deleted and the hook re-run.
The database dump hooks are the exception: the hook adds a missing one on every start
([PostgreSQL dumps](#postgresql-dumps)).

### Beszel PocketBase snapshots

A second, independent layer for the monitoring history: SQLite snapshots on
`BESZEL_BACKUP_CRON` (`0 3 * * *` in `.env.dist`), keeping `BESZEL_BACKUP_MAX_KEEP`
(default 7), in S3 when configured, restorable from the Beszel admin UI.

## Databases

### PostgreSQL dumps

`scripts/db-backup.sh` runs as a pre-snapshot hook and writes a plain-SQL `pg_dump` of
each database as `<service>-sqlbkp_<timestamp>.bak`. On every start,
`scripts/backrest-pre-start.sh` adds one such hook to the `s3-backup` plan for every
database in `SERVICES` (`config/postgres/init-databases.sh`) that has none. Any hook
that runs `db-backup.sh <database>` counts, so one edited in the Backrest UI (another
shell, an extra argument, a different error policy) is kept as it is. A hook deleted in
the UI comes back on the next start; a dump stops for good only once its database is
removed from `SERVICES` and its hook deleted. A failed `nextcloud` or `vaultwarden` dump fails the run; a failure of the
others does not stop it.

| Database | Dumps under `DATA_LOCATION` | Kept |
|----------|-----------------------------|------|
| `nextcloud` | `nextcloud-config/backups/` | `NEXTCLOUD_SQL_BACKUP_KEEP` (default 7) |
| `authelia` | `authelia-config/backups/` | 7 |
| every other database in `SERVICES` | `<name>/backups/` | 7 |

They sit on the data disk as well as in the snapshot, so a lost root disk does not take
them.

Restore a dump **as the `postgres` superuser**: `config/postgres/init-databases.sh`
grants each schema's default privileges as `postgres`, so a service role replaying its
own dump is refused on the `ALTER DEFAULT PRIVILEGES` lines. Use the `psql` inside the
postgres container through `docker exec`: the superuser has no password, so only the
container's local socket lets it in ([why](SECURITY.md#the-shared-postgresql)). That
`psql` also reads the `\restrict` line the dumps open with, which needs 17.6 or newer.

### Consistent copies of the live SQLite databases

The plan mounts each service's data read-only, so restic alone would read a `.db` and
its `-wal` at different instants. `scripts/sqlite-backup.sh` runs as a pre-snapshot hook
and writes a `sqlite3 .backup` of each live database into `/userdata/sqlite-backups/`
(`DATA_LOCATION/backrest/sqlite` on the host) as `<name>.db`; `DATABASES` at the top of
the script is the list and maps each name to its file. OpenClaw has a database per agent
beside its own: each keeps its path, under `openclaw/`. **That copy is the one to restore
from.** The main `.db` files stay in the snapshot as a fallback for a night the hook
fails: read without its WAL, a main file is an older state, not a torn one.

Pi-hole's `gravity.db` is excluded: almost all of it is block lists that `pihole -g`
re-downloads, so the hook dumps only the configuration tables to
`sqlite-backups/pihole-gravity-config.sql`, which [step 7](#7-install) of the restore
replays.

### Yuvomi's own copies

Yuvomi's database is encrypted, so that hook cannot copy it. Yuvomi writes a copy itself,
every night at 02:00, to `DATA_LOCATION/yuvomi/backups` (7 kept), and the snapshot takes
those. To restore one, stop Yuvomi; in `DATA_LOCATION/yuvomi/data`, delete `yuvomi.db-wal`
and `yuvomi.db-shm` if they are there, and put the copy in place of `yuvomi.db`, owned by
uid 1000. It opens only with the key beside it, in `.secrets`. An administrator can also
restore a copy of up to 100 MB from Yuvomi's **Settings → Household → Backup and restore**.
Either way, if the copy is older than Yuvomi's
[links to the other services](ARCHITECTURE.md#the-household-organiser), delete
`DATA_LOCATION/yuvomi/connected.json` as well, and the next run makes them again.

The [bank import](ARCHITECTURE.md#bank-transactions-into-yuvomi) does not add again what it
had added since the copy, because n8n remembers it. Unpublish the workflow, import the
template anew with `since` the day after the last transaction left in Yuvomi, and authorize
the bank again. Restoring n8n's volume alone does the reverse: what was imported since that
backup is added twice.

### Tuwunel's RocksDB

restic reading a live RocksDB file by file would capture SST files a compaction is
deleting, which does not restore. Tuwunel takes the backup itself:
`tuwunel-backup.timer`, installed by `make install-system`, sends `SIGUSR2` to
`pi-tuwunel` at 03:45, and `TUWUNEL_ADMIN_SIGNAL_EXECUTE` turns that into
`server backup-database`, a RocksDB backup into the `tuwunel_backups` volume, keeping
two. The 04:00 snapshot takes that volume and `tuwunel_media` (the uploads), never the
live `tuwunel_data`. The timer skips itself while neither the `tuwunel` nor the
`openclaw` profile, both of which start Tuwunel, is on.

To restore, stop the server and run the binary once with `--restore-backup` against the
same volumes:

```bash
docker compose stop tuwunel
docker compose run --rm --no-deps tuwunel --restore-backup --maintenance --execute "server shutdown"
docker compose up -d tuwunel
```

`--restore-backup=<id>` picks another backup than the newest (`!admin server list-backups`
in the admin room lists them). Restore replaces the files in `tuwunel_data`, so keep a
copy of that volume if the one you are replacing may still be wanted.

## Three eyes on the same question

Backups fail in two ways, and one of them is silent:

- **Backrest → ntfy** pushes when a run *fails*.
- **Uptime Kuma `backup freshness`** alerts when a plan has not finished a run for
  30 hours, including one that never *started*
  ([Monitoring](MONITORING.md#what-is-actually-checked)).
- **`make doctor`** (and the `backups` chat topic) reads Backrest's operation log on demand.

## The settings, twice

`/userdata/pi-web-env` holds what a new checkout does not:

- **`.env`**, and `compose.override.yaml` when there is one.
  `scripts/backrest-env-snapshot.sh` copies them before each snapshot (on the host,
  `${DATA_LOCATION}/backrest/env-snapshot/`). A copy, not a bind mount: a single-file
  mount pins the inode, and `services.sh` and `rotate-password.sh` replace `.env` rather
  than rewrite it.
- **`config/`**, mounted there whole. Beside the files git tracks, it holds the ones you
  fill in (gluetun's VPN credentials, AIOMetadata's provider keys) and the ones the start
  hooks generate. The restored data needs some of the generated ones as they were:
  `SECRET_KEY` in `config/aiostreams/aiostreams.env` decrypts AIOStreams' stored
  configurations, and `config/openclaw/openclaw.env` has the password of the assistant's
  chat account.

Both plans take that directory, because the `s3` repository cannot hand `.env` back on its
own: its password, `BACKREST_S3_REPO_PASSWORD`, is inside the file you would be
restoring. The `usb` repository covers the likelier failure — the root filesystem is
gone, the data disk is fine — by keeping its password in cleartext on the same disk, in
`backrest/repos/env-repo-password` and again in the human-readable `env-RESTORE.txt`.
That is deliberate: the disk already holds every service's live data and a cleartext
`.env`, so a password kept elsewhere would buy no secrecy and make the repository
unreadable in the one case it exists for. Set `BACKREST_LOCAL_REPO_PASSWORD` in `.env`
to choose otherwise. `scripts/backrest-pre-start.sh` writes both files and adds the
`usb` repository and its plan to an existing `config.json` when they are missing.

### The recovery kit

Losing both the Pi and the data disk leaves only `s3`, and opening it takes five values
that live on the root filesystem: the repository URI, the region, both S3 keys and the
repository password. They are five values rather than the whole `.env` because `.env`
is *inside* the repository they open, and they change almost never, so they can live
on paper.

```bash
make recovery-kit
```

It reads them from `config/backrest/config.json` (the file Backrest feeds to restic),
prints nothing until they have opened the live repository from a throwaway container,
and writes to a `mktemp` file, never to stdout, so a terminal transcript never carries
them. The sheets also carry the restore commands used below.

You get two sheets to store in **two different places**: sheet A the S3 access, sheet B
the repository password. Neither reads the backup alone, but sheet A *can delete* it if
the key may delete objects and the bucket
[has no versioning](#when-the-pi-itself-is-compromised): the split protects
confidentiality, not availability. Never store them in Vaultwarden, which is itself
restored *from* this repository. The pairing code changes on every run, so after a
rotation reprint and replace **both** halves.

## The API holds the keys

Backrest's API returns the restic repository password and the S3 keys to any
*authenticated* caller, so its login is worth as much as the archive. The image
entrypoint (`config/backrest/auth-entrypoint.sh`) turns `BACKREST_AUTH_USER` and a
dedicated password, generated by `scripts/backrest-pre-start.sh` into
`config/backrest/backrest.env` rather than `PASSWORD`, into a bcrypt user on every start;
as long as `config.json` holds no login, Backrest does not start. Backrest is also off `frontend`, on the
`backup` network only Traefik and Homepage join
([Security](SECURITY.md#per-service-protection),
[Networking](NETWORKING.md#network-isolation)).

## When the Pi itself is compromised

Snapshots undo a mistake, not an intruder: the weekly prune needs a key that deletes
objects, and whoever takes the Pi has that key. Versioning closes the gap, provided the
key cannot delete versions: a deleted or overwritten object then stays recoverable for as
long as the bucket keeps its old versions.

Set these at the provider, in this order:

1. **Versioning** on the bucket.
2. **A lifecycle rule** on the whole bucket that expires *non-current* versions after 30
   days, and delete markers that have no non-current version left. Never expire *current*
   versions: that deletes the repository.
3. **A key of its own for the Pi**, not one of your account's, limited to the bucket
   actions below. Then [rotate to it](CONFIGURATION.md#s3-storage) and reprint
   [the recovery kit](#the-recovery-kit).

On Scaleway the key belongs to an IAM application holding `ObjectStorageBucketsRead`,
`ObjectStorageObjectsRead`, `ObjectStorageObjectsWrite` and `ObjectStorageObjectsDelete`.
That last set also allows deleting versions, so a bucket policy has to narrow it. The
policy refuses whatever it does not list, your own account included, hence the first
statement:

```json
{
  "Version": "2023-04-17",
  "Id": "pi-pcloud-backup",
  "Statement": [
    {
      "Sid": "owner",
      "Effect": "Allow",
      "Principal": { "SCW": "user_id:<USER_ID>" },
      "Action": "s3:*",
      "Resource": ["<S3_BUCKET>", "<S3_BUCKET>/*"]
    },
    {
      "Sid": "pi",
      "Effect": "Allow",
      "Principal": { "SCW": "application_id:<APPLICATION_ID>" },
      "Action": [
        "s3:GetBucketLocation",
        "s3:ListBucket",
        "s3:ListBucketMultipartUploads",
        "s3:GetObject",
        "s3:PutObject",
        "s3:DeleteObject",
        "s3:AbortMultipartUpload",
        "s3:ListMultipartUploadParts"
      ],
      "Resource": ["<S3_BUCKET>", "<S3_BUCKET>/*"]
    }
  ]
}
```

To go back to before an attack, copy the repository as it was, from another computer and
with your own key, then restore from the copy:

```bash
rclone copy <REMOTE>:<S3_BUCKET>/restic ./restic --s3-version-at "<YYYY-MM-DD HH:MM:SS>"
```

This does not cover the loss of the provider account itself, nor an attack noticed after
the old versions have expired.

## Before an uninstall

`make uninstall` deletes the databases, most named volumes and a few directories. With the
S3 credentials set, take a last snapshot of what they hold:

1. Run `sudo systemctl start tuwunel-backup.service`. The snapshot takes the chat from the
   last backup Tuwunel made, which otherwise dates from 03:45.
2. Run the `s3-backup` plan from Backrest's UI, and check that it succeeded.

To put it back on the same host, follow the restore below from step 4, and copy only what
the uninstall deleted. Before step 5, run step 3's `rsync` from
`/mnt/restore/userdata/pi-web-env/`: the uninstall deletes some of the files `config/`
holds.

## Restoring on new hardware

Rehearse this on spare hardware before you need it: a backup you have never restored is
a hypothesis. CI rehearses part of it on the stack it boots (`tests/backup-restore.py`):
Backrest runs `s3-backup` into a local repository, the snapshot is restored, its settings
are compared with the live ones, each PostgreSQL dump is replayed into a new cluster and
compared, and each SQLite copy is checked and put back. Your bucket, the named volumes,
Tuwunel's backup and a whole install on a blank host are not covered.

| You lost | You still have | Where things come from |
|----------|----------------|------------------------|
| The root disk | The data disk (`DATA_LOCATION` on a separate disk) | The settings from the `usb` repository; bind-mounted data is already in place; named volumes from S3 |
| Everything | The S3 bucket and the recovery kit | All of it from S3 |

With the default `DATA_LOCATION=./data`, the data lives on the root disk and only the
second row applies.

### 1. Reinstall the host

Raspberry Pi OS, Docker and the Compose plugin (the installer offers them), and restic
(`sudo apt-get install -y restic`). If the data disk survived, mount it where it was.

### 2. Get the settings back

From the data disk, as root, which owns the repository:

```bash
export RESTIC_PASSWORD="$(sudo cat <DATA_LOCATION>/backrest/repos/env-repo-password)"
sudo -E restic -r <DATA_LOCATION>/backrest/repos/env restore latest --target /tmp/r
# the files land in /tmp/r/userdata/pi-web-env
```

From S3: export the values on the recovery-kit sheets as they print them, then
`restic restore latest --target /tmp/r --include /userdata/pi-web-env`. The files land in
the same directory.

### 3. Clone the repository

Clone into a directory with the same name as before (`pi-pcloud` with the installer's
defaults), because Compose prefixes every named volume with it. Then copy the settings
over it, and put back the new checkout's version of the files git tracks:

```bash
sudo rsync -a --chown="$(id -u):$(id -g)" /tmp/r/userdata/pi-web-env/ <directory>/
git -C <directory> restore config
```

If the Pi's LAN address or network changed, update `HOST_LAN_*` and `PIHOLE_IP` now.

### 4. Restore the files

Restore the latest snapshot from S3 as root, so ownership comes back with the files. If
the data disk survived, export the values on the recovery-kit sheets first: they replace
the `usb` repository's password. Only the named volumes of step 6 are then needed: add an
`--include /userdata/<dir>` for each, and one for `/userdata/sqlite-backups`.

```bash
sudo -E restic restore latest --target /mnt/restore
```

Then replace each SQLite database in the restored tree with
[its consistent copy](#consistent-copies-of-the-live-sqlite-databases), before copying
anything out of it:

```bash
sudo sh <directory>/scripts/sqlite-backup.sh --put-back /mnt/restore
```

Unless the data disk survived, copy `/mnt/restore/userdata/<name>` back to
`<DATA_LOCATION>/<name>`, with these exceptions:

| In the snapshot | On the host |
|-----------------|-------------|
| `nextcloud-data` | `<DATA_LOCATION>/nextcloud` |
| `kapowarr-db` | `<DATA_LOCATION>/kapowarr/db` |
| `traefik-letsencrypt` | `<DATA_LOCATION>/traefik/letsencrypt` |
| `audiobookshelf` | `<DATA_LOCATION>/audiobookshelf/config` |
| `audiobookshelf-covers` | `<DATA_LOCATION>/audiobookshelf/metadata/items` |
| `postgres-roles` | `<DATA_LOCATION>/postgres-secrets/roles`, before Postgres first starts |
| `openclaw-data` | `<DATA_LOCATION>/openclaw`; `openclaw` is the volume of step 6 |
| `n8n-files` | `<DATA_LOCATION>/n8n`; `n8n` is the volume of step 6 |
| `pi-web-env`, `sqlite-backups` | not copied: the settings and the SQLite copies are already in place |
| the named volumes | step 6 |

The `backrest` service's volumes in `compose/compose-monitoring.yaml` are the
authoritative mapping. Copy with numeric ids, so a uid that means something else on the
new host is not rewritten:

```bash
sudo rsync -a --numeric-ids /mnt/restore/userdata/immich/ <DATA_LOCATION>/immich/
```

If you copied `yuvomi` back, put the newest of [its own copies](#yuvomis-own-copies) in
place now: the snapshot has no other database for it.

### 5. Restore the databases

Skip this step if the Postgres cluster's directory survived with the data disk. Otherwise
start Postgres alone. On an empty data directory it creates one empty database and role
per service (`config/postgres/init-databases.sh`), with the passwords from the restored
`.env` and `postgres-roles`:

```bash
docker compose up -d postgres
```

Then replay the newest dump of each database into it, before any service starts and
runs its own migrations on the empty schema:

```bash
docker compose exec -T postgres psql -U postgres -d immich \
  < <DATA_LOCATION>/immich/backups/immich-sqlbkp_<timestamp>.bak
```

Repeat for `nextcloud`, `authelia`, `lldap`, `open-webui`, `vaultwarden`, `freshrss`,
`forgejo`, `paperless` and `digarr`, from the directories in [PostgreSQL dumps](#postgresql-dumps).

### 6. Fill the named volumes

Before the first start too: a service that starts on an empty volume makes itself new
keys, accounts and a new database. The first command builds Backrest's image and creates
the volumes, without starting anything; the loop copies each restored directory into its
own:

```bash
cd <directory>
docker compose run --rm --no-deps --build --entrypoint true backrest

for pair in beszel:beszel_data open-webui-data:open_webui_data \
  headscale:headscale_data headplane:headplane_data tailscale:tailscale_state \
  n8n:n8n_data ntfy:ntfy_data kavita:kavita_config pihole:pihole_data \
  tuwunel-media:tuwunel_media tuwunel-backups:tuwunel_backups \
  openclaw:openclaw_state aiostreams:aiostreams_data aiometadata:aiometadata_data
do
  docker run --rm --entrypoint cp \
    -v "/mnt/restore/userdata/${pair%%:*}:/src:ro" -v "<directory>_${pair#*:}:/dst" \
    pi-backrest:local -a /src/. /dst/
done
```

The volumes' prefix is the name of the directory, not its path (`docker volume ls`). With
the chat or the assistant enabled, rebuild Tuwunel's database from its backup:

```bash
sudo sh scripts/tuwunel-pre-start.sh   # writes the secret file the container mounts
docker compose run --rm --no-deps tuwunel --restore-backup --maintenance --execute "server shutdown"
```

### 7. Install

```bash
make install
```

The hooks find the restored state rather than an empty one. Pi-hole alone starts on its
default lists, in a database it makes then. Put yours in their place and download them:

```bash
sudo cat /mnt/restore/userdata/sqlite-backups/pihole-gravity-config.sql |
  docker compose exec -T pihole pihole-FTL sqlite3 -bail -cmd '.timeout 30000' /etc/pihole/gravity.db
docker compose exec pihole pihole -g
```

### 8. Check

`make doctor` reports anything out of place, including any secret that no longer agrees
with its consumers. Then sign in through Authelia, open each service, and run
`make smoke`. Install again the apps you had added from Nextcloud's store: the snapshot
has their data, not their code.

## Taking one volume back

On a running stack, to undo an upgrade for example. As in [step 4](#4-restore-the-files),
restore the volume's directory and `/userdata/sqlite-backups`, and put the SQLite copies
back. Then stop the service that owns the volume, empty it, so that nothing newer stays
beside the restored files, run the loop of [step 6](#6-fill-the-named-volumes) for that
pair alone, and start the service again.

Two volumes need one more command. For `pihole_data`, replay the lists as in
[step 7](#7-install) once Pi-hole is healthy: the snapshot has no `gravity.db`. For
`tuwunel_backups`, rebuild the database with [the restore command](#tuwunels-rocksdb)
before starting Tuwunel.

Last, `make restart`: the hooks put back what the snapshot leaves out, such as the
assistant's plugins.
