# Local and remote factory topology (observed)

This describes the operating topology on the Comic Pile workstation and the
remote factory paths it coordinates with. It is an inventory of what is
running, not a new policy or a second scheduler. The reusable GitHub workflows
and GitHub labels remain the production control plane.

## Local systemd user units

All local units are user units in `~/.config/systemd/user/` and are managed with
`systemctl --user`. Logs are in `journalctl --user -u UNIT`.

| Unit | Timer | Command | Store |
| --- | --- | --- | --- |
| `factory-store-sqld.service` | always on | `/home/josh/.turso/sqld --db-path /mnt/bigdata/factory-store/sqld/data.sqld --http-listen-addr 127.0.0.1:18090 --no-welcome` | authoring local factory libSQL database |
| `factory-store-proxy.service` | always on | `/usr/bin/python3 /mnt/bigdata/factory-store/auth_proxy.py` | bearer-auth proxy in front of local sqld |
| `factory-github-webhook.service` | always on | `/usr/bin/python3 /mnt/extra/josh/code/rotisserie/factory/.github/scripts/factory_github_webhook.py --port 18500 --repo JoshCLWren/comic-pile` | writes signed deliveries to `http://127.0.0.1:18090` |
| `coordinator-handout.service` | every 5 min | `/home/josh/.local/share/uv/tools/rotisserie/bin/python -I /mnt/extra/josh/local-factory/coordinator/handout.py --apply` | `FACTORY_TURSO_URL=http://127.0.0.1:18090` via `coordinator-handout.service.d/store.conf` |
| `coordinator-tick.service` | every 15 min | `/home/josh/.local/share/uv/tools/rotisserie/bin/python -I /mnt/extra/josh/local-factory/coordinator/tick.py --apply` | GitHub only (no factory database connection) |
| `coordinator-ask.service` | hourly | `/home/josh/.local/share/uv/tools/rotisserie/bin/python -I /mnt/extra/josh/local-factory/coordinator/ask.py --apply` | GitHub and model provider only (no factory database connection) |
| `rotisserie-factory-watchdog.service` | every 10 min | `/home/josh/.local/share/uv/tools/rotisserie/bin/python -u /mnt/extra/josh/code/rotisserie/factory/scripts/factory_watchdog.py --workdir /mnt/extra/josh/code/comic-pile --local-lane` | `FACTORY_TURSO_URL=http://127.0.0.1:18090` |
| `factory-github-catchup.service` | every 6 h, and manual | `/home/josh/.local/share/uv/tools/rotisserie/bin/python /mnt/extra/josh/code/rotisserie/factory/.github/scripts/factory_github_catchup.py catch-up --repo JoshCLWren/comic-pile --hook 729825236` | `FACTORY_TURSO_URL=http://127.0.0.1:18090` via drop-in |
| `factory-store-backup.service` | hourly | `/usr/bin/python3 -I /mnt/extra/josh/local-factory/store-backup.py` | snapshots local sqld data file |
| `factory-store-turso.service` | hourly | `/usr/bin/python3 -I /mnt/extra/josh/local-factory/store-turso-sync.py` | syncs local sqld to remote Turso and copies fallback rows back |
| `rotisserie-labels.service` | timer | `flock -w 300 %t/rotisserie-baste.lock /mnt/extra/josh/code/comic-pile/.venv/bin/baste labels --repair` | `FACTORY_TURSO_URL=http://127.0.0.1:18090` |
| `rotisserie-update.service` | timer | `/mnt/extra/josh/code/rotisserie/factory/install/update-baste.sh /mnt/extra/josh/code/comic-pile` | updates `baste`, adopter `.venv`, and factory overlay when Rotisserie `main` moves |

The Python interpreter for Rotisserie-dependent units is
`/home/josh/.local/share/uv/tools/rotisserie/bin/python` (CPython 3.14.7).
`/usr/bin/python3` on this host is 3.13.5 and cannot parse Python 3.14 syntax
(for example unparenthesized multiple exception types). The store/stdlib-only
helpers (`store-backup.py`, `store-turso-sync.py`, `auth_proxy.py`, and the
webhook receiver) currently run under `/usr/bin/python3` and were checked
compatible; changing them is not required for the coordinator units.

### Start, restart, and inspect

```sh
systemctl --user daemon-reload
systemctl --user restart coordinator-handout.service coordinator-tick.service \
  coordinator-ask.service rotisserie-factory-watchdog.service \
  factory-github-catchup.service
systemctl --user show UNIT.service -p Result -p ExecMainStatus -p ExecMainStartTimestamp
journalctl --user -u UNIT.service -n 30 --no-pager
```

The five repaired units were restarted on 2026-12-31 and each returned
`Result=success`, `ExecMainStatus=0`. `tick.py` dry-run reported no STOP file,
and `/mnt/extra/josh/local-factory/coordinator/STOP` did not reappear.

## Database authority and synchronization

GitHub is authoritative for issues, pull requests, commits, labels, reviews,
checks, merges, and deployment outcomes. The factory database is the trusted
claim/coordination ledger.

- **Local authority:** local `sqld` at `127.0.0.1:18090` reads and writes
  `/mnt/bigdata/factory-store/sqld/data.sqld/dbs/default/data`. All local
  coordinators and the webhook receiver use this endpoint.
- **Remote replica:** `factory-store-turso.service` takes a consistent SQLite
  snapshot of the local `sqld` data file, compares it to the local mirror
  `/mnt/extra/josh/local-factory/store-backups/turso-mirror.sqlite`, and sends
  only changed rows to Turso at
  `https://rotisserie-factory-joshclwren.aws-us-east-1.turso.io/v2/pipeline`.
  `factory_github_delivery` is local-only. If cloud jobs wrote a
  `factory_fallback` row, the sync first copies those Turso rows back into the
  local store and then clears the marker.
- **Cloud workflows:** reusable GitHub Actions jobs receive the store through
  `.github/actions/factory-store` (a 0600 token file removed at job end). Model
  jobs never receive the store token. Trusted assignment validation reads the
  exact stored claim and emits a trusted lease verdict; trusted post-session
  cleanup re-reads the active claim and target rows before accepting a result.
- **Backups:** `factory-store-backup.service` writes hourly gzip snapshots to
  `/mnt/extra/josh/local-factory/store-backups/store-YYYYMMDDHHMM.sqlite.gz`
  and keeps the newest 24. `store-backup.py` verifies `PRAGMA quick_check`
  before renaming the partial file. The local sync mirror is
  `turso-mirror.sqlite`.

## Recovery procedures

### Local sqld store

1. Pause writers that can create claims or deliveries:
   `systemctl --user stop factory-store-turso.timer factory-store-turso.service
   factory-store-backup.timer coordinator-handout.timer
   rotisserie-factory-watchdog.timer`
   (stop individual services if a timer run is in flight).
2. Verify the newest backup:
   `gzip -t /mnt/extra/josh/local-factory/store-backups/store-<stamp>.sqlite.gz`.
3. Stop `factory-store-sqld.service`, keep the corrupted data file aside, and
   restore by decompressing the verified snapshot into the sqld data path
   (or load a Turso `.dump` into a fresh file when the local snapshot is also
   lost).
4. Start `factory-store-sqld.service`, verify with
   `curl`/`baste schema` or a read-only SQLite check of `_schema_version` and
   `_schema_upgrade`, then restart timers and run one
   `factory-github-catchup.service` manual pass to replay missed webhooks.

### Remote Turso / cloud state

1. Check `journalctl --user -u factory-store-turso.service` for the last sync.
2. If sync reports changed table definitions, resolve the schema difference
   before pushing rows; do not copy over a mismatched table shape.
3. To rebuild Turso from the local mirror/authority: load a verified backup or
   rerun `factory-store-turso.service` after fixing the mirror. A Turso `.dump`
   can be loaded into a fresh SQLite file to reconstruct a local mirror when
   `turso-mirror.sqlite` is lost.
4. Run `factory-github-catchup.service` manually after recovery if webhook
   deliveries were missed; its cursor is in `factory_cursor` under
   `github-hook-catchup:729825236`.

### Merge coordinator STOP file

`coordinator-tick.py` creates
`/mnt/extra/josh/local-factory/coordinator/STOP` only for its own merge-stop
conditions (red `main`, or repeated long test waits). Inspect
`state.json`/journal before deleting it. After deletion, run `tick.py` without
`--apply` to confirm it reports no STOP and does not immediately recreate it
from an unresolved `main` failure. On 2026-12-31 the stale STOP was removed,
dry-run was clear, and the restart did not recreate it.

## Why two failures escaped automatic detection

1. **Python 3.13 vs 3.14 syntax.** The hand-written systemd units pinned
   `/usr/bin/python3` (3.13.5), while the scripts had adopted Python 3.14
   syntax (`except A, B:` without parentheses). `update-baste.sh` updates the
   `uv` tool and adopter overlay but does not rewrite user systemd units, and
   the watchdog only checks the GitHub Actions heartbeat, not local service
   interpreters or `systemctl --user` unit health. The timer retried the
   failing units silently into the journal; because the watchdog itself also
   failed on the same interpreter, it did not report the outage. The unit
   files now point at Rotisserie's 3.14 tool interpreter and were restarted.
2. **Store schema drift.** `ensure_schema` gates the schema file on
   `_schema_version >= SCHEMA_VERSION`, and the schema uses
   `CREATE TABLE IF NOT EXISTS` with no column-evolution statements. A store
   that already recorded version 15 therefore skipped the schema statements
   even when an existing board table lacked newly referenced columns
   (`factory_board_item.verdict_source`, `factory_board_outcome.worker`,
   `factory_board_ask.found_none`). `factory_turso_schema.status()` checks
   only expected table/index names and the stored version, not columns; the
   hourly sync exits on changed table definitions but nothing alerting watches
   that one-shot service. The missing columns were added additively after
   verifying backups, and the mirror/local store were resynced.

## Related documents

- [FACTORY_STATE_STORE.md](../factory/docs/FACTORY_STATE_STORE.md)
- [FACTORY_OUT_OF_BAND_WATCHDOG.md](../factory/docs/FACTORY_OUT_OF_BAND_WATCHDOG.md)
- [factory-architecture.md](factory-architecture.md)
