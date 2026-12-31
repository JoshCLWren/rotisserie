# Local and remote factory topology (observed)

This describes the operating topology on the Comic Pile workstation and the
remote factory paths it coordinates with. It is an inventory of what is
running, not a new policy or a second scheduler. The reusable GitHub workflows
and GitHub labels remain the production control plane.

## Everything executable lives in Rotisserie

No local factory script is maintained only on one computer. The committed
sources are:

- `factory/local/coordinator/{ask,handout,tick}.py` — local low-AI coordinator
  passes.
- `factory/local/store/{backup,turso_sync,auth_proxy}.py` — local sqld backup,
  remote Turso sync, and bearer-auth proxy.
- `factory/scripts/factory_watchdog.py`, `factory/scripts/factory_local_health.py`
  and `factory/scripts/run-factory-watchdog.sh` — out-of-band watchdog, local
  unit/schema health checks, and its interpreter-independent shell launcher.
- `factory/.github/scripts/factory_github_webhook.py` and
  `factory/.github/scripts/factory_github_catchup.py` — webhook receiver and
  bounded catch-up.
- `factory/install/services.sh` — installs/regenerates every local systemd user
  unit and timer from the committed paths.
- `factory/install/update-baste.sh` — forces the Rotisserie checkout to latest
  `origin/main`, reinstalls the single uv tool, and refreshes adopter overlays.

Machine-specific state and data stay outside version control:
`FACTORY_LOCAL_STATE_DIR` (coordinator `state.json`, `handout.json`,
`asked.json`, `status.md`, `hold-until-seen.txt`), the sqld data directory,
backup/mirror files, tokens, and service credentials.

## Local systemd user units

All local units are user units in `~/.config/systemd/user/` and are managed with
`systemctl --user`. Logs are in `journalctl --user -u UNIT`. Re-run
`factory/install/services.sh ADOPTER_DIR` after moving a checkout or changing
data paths.

| Unit | Timer | Command (committed source) | Store/config |
| --- | --- | --- | --- |
| `factory-store-sqld.service` | always on | `$STORE_SQLD_BIN --db-path $STORE_SQLD_DIR --http-listen-addr 127.0.0.1:18090 --no-welcome` | local factory libSQL database |
| `factory-store-proxy.service` | always on | `<tool-python> factory/local/store/auth_proxy.py` | bearer-auth proxy; `STORE_PROXY_TOKEN_FILE`, `STORE_PROXY_PORT` |
| `factory-github-webhook.service` | always on | `<tool-python> factory/.github/scripts/factory_github_webhook.py --port 18500 --repo OWNER/REPO` | writes signed deliveries to `http://127.0.0.1:18090` |
| `coordinator-handout.service` | every 5 min | `<tool-python> -I factory/local/coordinator/handout.py --apply` | `FACTORY_TURSO_URL=http://127.0.0.1:18090`, `FACTORY_LOCAL_STATE_DIR` |
| `coordinator-tick.service` | every 15 min | `<tool-python> -I factory/local/coordinator/tick.py --apply` | GitHub only; `FACTORY_LOCAL_STATE_DIR` |
| `coordinator-ask.service` | hourly | `<tool-python> -I factory/local/coordinator/ask.py --apply` | GitHub/model only; `FACTORY_LOCAL_STATE_DIR` |
| `rotisserie-factory-watchdog.service` | every 10 min | `factory/scripts/run-factory-watchdog.sh --workdir ADOPTER --local-lane` | checks local units + store schema + Actions heartbeat; `FACTORY_TURSO_URL` |
| `factory-github-catchup.service` | every 6 h/manual | `<tool-python> factory/.github/scripts/factory_github_catchup.py catch-up --repo OWNER/REPO --hook ID` | `FACTORY_TURSO_URL`; durable cursor in `factory_cursor` |
| `factory-store-backup.service` | hourly | `<tool-python> -I factory/local/store/backup.py` | gzip snapshots under `STORE_BACKUP_DIR` |
| `factory-store-turso.service` | hourly | `<tool-python> -I factory/local/store/turso_sync.py` | sync local sqld to remote Turso; copies fallback rows back |
| `rotisserie-labels.service` | timer | `flock -w 300 %t/rotisserie-baste.lock <tool-baste> labels --repair` | `FACTORY_TURSO_URL=http://127.0.0.1:18090` |
| `rotisserie-update.service` | timer | `factory/install/update-baste.sh ADOPTER` | forces checkout to `origin/main`, updates tool/overlay |

There is one Python runtime for these services: the uv tool interpreter at
`$(uv tool dir)/rotisserie/bin/python` (currently CPython 3.14.7). Adopter
`.venv` copies are not used by the local services. `/usr/bin/python3` on this
host is 3.13.5 and cannot parse the Python 3.14 syntax used by the factory
scripts.

### Install, start, restart, inspect

```sh
FACTORY_LOCAL_STATE_DIR=/mnt/extra/josh/local-factory/coordinator \
FACTORY_TURSO_URL=http://127.0.0.1:18090 \
  factory/install/services.sh /mnt/extra/josh/code/comic-pile
systemctl --user daemon-reload
systemctl --user restart coordinator-handout.service coordinator-tick.service \
  coordinator-ask.service rotisserie-factory-watchdog.service \
  factory-github-catchup.service
systemctl --user show UNIT.service -p Result -p ExecMainStatus -p ExecMainStartTimestamp
journalctl --user -u UNIT.service -n 30 --no-pager
```

The repaired units were restarted on 2026-12-31 and each returned
`Result=success`, `ExecMainStatus=0`. `tick.py` dry-run reported no STOP file,
and `/mnt/extra/josh/local-factory/coordinator/STOP` did not reappear.

## Database authority and synchronization

GitHub is authoritative for issues, pull requests, commits, labels, reviews,
checks, merges, and deployment outcomes. The factory database is the trusted
claim/coordination ledger.

- **Local authority:** local `sqld` at `127.0.0.1:18090` reads and writes
  `/mnt/bigdata/factory-store/sqld/data.sqld/dbs/default/data`. All local
  coordinators and the webhook receiver use this endpoint.
- **Remote replica:** `factory-store-turso.service` snapshots the local `sqld`
  data file, compares it to `STORE_MIRROR`
  (`/mnt/extra/josh/local-factory/store-backups/turso-mirror.sqlite`), and sends
  changed rows to Turso. `factory_github_delivery` is local-only. If cloud jobs
  wrote a `factory_fallback` row, the sync first copies those Turso rows back
  into the local store, then clears the marker.
- **Cloud workflows:** reusable GitHub Actions jobs receive the store through
  `.github/actions/factory-store` (a 0600 token file removed at job end). Model
  jobs never receive the store token. Trusted assignment validation reads the
  exact stored claim and emits a trusted lease verdict; trusted post-session
  cleanup re-reads the active claim and target rows before accepting a result.
- **Backups:** `factory-store-backup.service` writes hourly gzip snapshots to
  `STORE_BACKUP_DIR` and keeps `STORE_BACKUP_KEEP` (default 24). It verifies
  `PRAGMA quick_check` before renaming the partial file. The local sync mirror
  is `STORE_MIRROR`.
- **Schema validation:** `factory_turso_schema.py status` checks expected columns
  as well as table/index names and the stored version, so missing columns are
  reported even when `_schema_version` is current. `factory-watchdog
  --local-health` runs that check and inspects every local unit, so schema and
  sync failures are surfaced rather than sitting silently in the journal.

## Recovery procedures

### Local sqld store

1. Pause writers:
   `systemctl --user stop factory-store-turso.timer factory-store-turso.service
   factory-store-backup.timer coordinator-handout.timer
   rotisserie-factory-watchdog.timer` (stop in-flight services individually).
2. Verify the newest backup:
   `gzip -t /mnt/extra/josh/local-factory/store-backups/store-<stamp>.sqlite.gz`.
3. Stop `factory-store-sqld.service`, preserve the corrupted data file, and
   decompress the verified snapshot into the sqld data path (or load a Turso
   `.dump` into a fresh file when the local snapshot is also lost).
4. Start `factory-store-sqld.service`, verify with `baste schema` or a read-only
   check of `_schema_version`, `_schema_upgrade`, and `missing_columns`, then
   restart timers and run one `factory-github-catchup.service` manual pass.

### Remote Turso / cloud state

1. Check `journalctl --user -u factory-store-turso.service` and the watchdog's
   `LOCAL_UNHEALTHY` output.
2. If sync reports changed table definitions, resolve the schema difference
   before pushing rows; do not copy over a mismatched table shape.
3. Rebuild remote state from the verified local authority/mirror by rerunning
   `factory-store-turso.service` after fixing the mirror, or load a Turso
   `.dump` into a fresh SQLite file to reconstruct a mirror.
4. Run `factory-github-catchup.service` manually after recovery; its cursor is
   in `factory_cursor` under `github-hook-catchup:729825236`.

### New machine / lost workstation

1. Clone `JoshCLWren/rotisserie` and the adopter repository.
2. Install the uv tool from the checkout:
   `uv tool install /path/to/rotisserie`.
3. Restore the local store backup/mirror files and secrets (store tokens,
   webhook secret) to the configured paths, or start from a verified backup and
   let normal sync/github catch-up rebuild remote state.
4. Run `factory/install/services.sh <adopter>` with the desired
   `FACTORY_LOCAL_STATE_DIR` and `FACTORY_TURSO_URL`; run
   `factory/scripts/install-factory-watchdog.sh --enable-local-lane <adopter>`
   (or let services.sh install the watchdog unit). Enable linger.
5. Run `systemctl --user start rotisserie-update.service` once to install the
   current tool/overlay, then verify `baste --version`, `baste doctor`,
   `systemctl --user list-units --failed`, and `journalctl --user -u
   rotisserie-factory-watchdog.service`.

### Merge coordinator STOP file

`coordinator-tick.py` creates `FACTORY_LOCAL_STATE_DIR/STOP` only for its own
merge-stop conditions (red `main`, or repeated long test waits). Inspect
`state.json`/journal before deleting it. After deletion, run `tick.py` without
`--apply` to confirm it reports no STOP and does not immediately recreate it
from an unresolved `main` failure.

## Why two failures escaped automatic detection

1. **Python 3.13 vs 3.14 syntax.** The hand-written units pinned
   `/usr/bin/python3` (3.13.5), while the scripts used Python 3.14 syntax.
   `update-baste.sh` updated the tool/overlay but not the units, and the
   watchdog only checked GitHub Actions heartbeat, not local units. The units
   now use the uv tool Python, `services.sh` is the single source for all
   local units, and `run-factory-watchdog.sh` checks the interpreter/units even
   if the Python watchdog cannot start.
2. **Store schema drift.** `ensure_schema` gates the schema file on
   `_schema_version >= SCHEMA_VERSION`, and `CREATE TABLE IF NOT EXISTS` never
   adds columns to an existing table. `factory_turso_schema.status()` checked
   only table/index names and stored version. It now compares expected columns
   as well (derived from the schema in memory), reports `missing_columns`, and
   can no longer report `ok` for a drifted table at a current version. The
   watchdog checks schema status and local unit failures.

## Related documents

- [FACTORY_STATE_STORE.md](../factory/docs/FACTORY_STATE_STORE.md)
- [FACTORY_OUT_OF_BAND_WATCHDOG.md](../factory/docs/FACTORY_OUT_OF_BAND_WATCHDOG.md)
- [factory-architecture.md](factory-architecture.md)
