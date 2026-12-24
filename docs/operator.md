# Local operator guide

The simulation commands operate on a repository-scoped local graph snapshot.
They need no network access and no daemon. The opt-in `execute` command also
runs one explicitly assigned trusted worker process. A separate check
controls that command. The check reads the execution configuration. See the
[worker process guide](worker-process.md) for its wire protocol, real-process
example, authority checks and recovery limits.

## Configuration

Configuration is TOML with `schema_version = 1`. The selected repository must
exactly match an entry in `repositories.allow`. Relative snapshot and state
paths resolve from the configuration file. They do not resolve from the
process work directory. Mutations default to disabled when
`local.mutations_enabled` is absent.

`examples/local/config.toml` is a complete credential-free example. Future
remote adapters must validate repository identity and credentials before an
effect. This local entrypoint neither accepts nor reads remote credentials.

### Worker inventory

An optional `[workers]` table declares the worker inventory. The inventory
comes from configuration. It is not a hard-coded ceiling. The default
work-in-progress limit for `plan` and `dogfood` is the number of `expected`
workers. A fleet size change is a configuration edit. It is not a code change
to a numeric maximum.

```toml
[workers]
expected = ["model:alpha", "model:beta", { namespace = "human", value = "lead" }]
scheduled = ["model:alpha"]
retired = ["model:gamma"]
```

Each entry is a `namespace:value` string or a `{ namespace, value }` table.
Neither the namespace nor the value may contain a colon. Both forms therefore
canonicalize to the same identity.

`expected` lists the active workers. It must
be non-empty when the table is present. `retired` records identities
outside rotation. It must be disjoint from `expected`. A later roster entry
cannot silently re-register a retired worker in the factory label system.

`scheduled` is a declared subset of `expected`. No command enforces it today.
It records the workers an operator intends for automatic dispatch. No command
consumes it today.

The WIP ceiling still derives from the full `expected` size. This mirrors the deferred `decide`/`shadow-project` parity boundary.
Duplicate identities within any list are rejected. When the table is absent,
the WIP limit falls back to a single concurrent worker. An explicit
`--wip-limit` value overrides that fallback. `--max-active` is the same flag
with a second spelling.

## Commands

All commands emit one versioned JSON object on standard output.

- `inspect` reports graph counts.
- `plan` selects executable work. It lists changes ready at the current commit. It
  reports the resolved `wip_limit`. The limit defaults to the configured
  worker inventory size. `--wip-limit` overrides the limit.
- `claim`, `run`, `review`, `complete`, and `recover` are mutating commands.
- `doctor` validates local state and reports operation metrics. `--bundle`
  writes a redacted diagnostic file.
- `execute --assignment FILE` plans one worker handoff. `--apply` also
  requires `[execution].enabled=true`, an active claim and a verified
  checkout.

Mutating commands are dry-run unless `--apply` is present. A dry-run writes a
schema-versioned operation record. It does not alter graph state. An apply
also requires `local.mutations_enabled = true`. Simulation state therefore
has two explicit checks.

Worker execution has its own independent check. The text
above describes that check.

## Simulated lifecycle

Copy the example to a disposable directory as shown in the README. Then run:

```bash
config="$demo_dir/config.toml"
uv run rotisserie --config "$config" claim 1 human:producer \
  --lease-id demo-lease --at 10 --expires-at 20 --apply
uv run rotisserie --config "$config" run 1 human:producer --at 11 --apply
uv run rotisserie --config "$config" review 20 demo-head human:reviewer --apply
uv run rotisserie --config "$config" complete 20 demo-head --apply
uv run rotisserie --config "$config" recover --at 20 --apply
uv run rotisserie --config "$config" doctor --bundle
```

The fixture has separate implementation work and ready-completion work. Each
application boundary therefore has its own exercise. A local dispatch does
not produce a real change, and the fixture does not claim one. `run` records
one bounded dispatch effect. It does not execute a worker.

## Durable output and exit codes

Local graph state has atomic replacement in `graph-state.json`. Append-only
`operations.jsonl` entries include schema version, timestamp, correlation ID,
command, dry-run status, and result. `doctor` derives counters from that
journal. It can also write `diagnostics.json`. The system redacts
credential-shaped keys and values from both records and bundles.

Exit codes are stable for schema version 1:

| Code | Meaning |
|---:|---|
| `0` | Inspection, plan, dry-run, applied operation, or no-op succeeded |
| `2` | CLI usage, configuration, input, or local-state validation failed |
| `3` | Coordination policy rejected the operation |
| `4` | A worker execution ended with a failure, timeout, cancellation, malformed output, or exhausted transient fallback |

Callers may supply `--correlation-id`. Otherwise the entrypoint generates a
UUID. Never put a credential in a correlation ID or any other CLI argument.
