# Bridge status telemetry

Passive bridge health telemetry for factory coordinators and watchdogs.

## What it reads

`factory/scripts/factory_bridge_status.py` reads a bridge status snapshot (JSON)
and compares each bridge tab against the deployed bridge source on disk. It does
not probe a tab and does not send a control message.

Accepted snapshot shapes:

- a list of bridge rows
- an object containing `bridge_tabs`, `bridges`, `bridgeTabs`, or
  `bridgeStatus`/`bridge_status`

Each row may carry:

- `name` / `bridge` / `tab` / `id`
- `loadedSource` (or `loaded_source` / `sourceText`) — source text actually
  running in the tab; preferred identity input
- `loadedHash` (or `loaded_hash`) — precomputed loaded hash fallback
- `lastTickAt` / `last_tick_at` — last bridge tick timestamp (ISO-8601)
- `tickAgeSeconds` / `tick_age_seconds` — measured age already carried by the
  snapshot
- `deployedHash` / `deployedPath` — optional per-row deployed reference

`loaderTs` may be null; tick age is derived from the last-tick timestamp or a
carried measured age, never from loader timestamps.

## Identity

Loaded identity is SHA-256 of the source text actually running in the tab. The
version is the first 12 hex characters of that hash. The deployed hash is
SHA-256 of the deployed bridge source file on disk.

## Publishing (in-repo builder)

The running bridge tab/status writer is outside this repo. In-repo producers
should build rows with `build_bridge_snapshot_row(...)` and the snapshot
document with `build_bridge_snapshot(...)` from
`factory/scripts/factory_bridge_status.py`. The builder derives `loadedHash` and
`loadedVersion` from the loaded source text actually running (or accepts a
precomputed loaded hash) so the passive reader can compare it to the deployed
source without probing a tab. The resulting snapshot is the same JSON shape
consumed by `factory-status.py --bridge-status` and
`factory_watchdog.py --bridge-status`.

## Alert thresholds

Visible `ALERT` lines are emitted when:

- tick age is older than 5 minutes (`> 300s`), or tick age is unknown
- loaded hash does not match the deployed hash on disk
- either loaded hash or deployed hash is missing

Unknown or missing signals alert; they never render as healthy.

## Surfaces

- `factory/scripts/factory-status.py --bridge-status PATH --deployed-source PATH`
  shows bridge telemetry, thresholds, and alert lines. When a dashboard/public
  snapshot already contains bridge rows, they are reported passively. The
  verdict is prefixed with `BRIDGE ALERT` when alerts exist.
- `factory/scripts/factory_watchdog.py --bridge-status PATH --deployed-source PATH`
  prints thresholds, bridge summaries, and alert lines every watchdog round.

## Example

```sh
python3 factory/scripts/factory-status.py \
  --repo JoshCLWren/rotisserie \
  --bridge-status /tmp/bridge-status.json \
  --deployed-source /path/to/deployed/bridge.js
```
