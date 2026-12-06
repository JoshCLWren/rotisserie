# ADR 0001: One in-flight worker per provider/model pair

- Status: accepted
- Date: 2026-12-06
- Issue: [#435](https://github.com/JoshCLWren/rotisserie/issues/435)

## Context

The factory dispatches workers by provider source, but model selection happens
inside the model job after a worker has a lease. Two independent behaviours
combined to put more than one concurrent worker on the same provider/model
pair:

1. `factory_model_failover.select_next_fleet()` preferred `opencode-free`
   whenever that source was admitted, for every automatic worker. Workers
   leased to OpenRouter, Z.AI, NVIDIA, or Kilo could therefore run an OpenCode
   Go free model. Source-diverse dispatch was cosmetic, and OpenRouter never
   got a real chance to run.
2. The durable store had provider-level capacity (`factory_provider_reservation`)
   but no model-level reservation. Initial selection spread by worker slot, but
   in-lease failover chose independently and converged on the same model.

The result was visible in the last hour before this ADR: eight workers whose
latest runtime pair was `opencode-free / subq-savant-1.4-free`, and runs that
selected `opencode-free / beam-contributor` finishing on
`subq-savant-1.4-free` after failover. That produced provider throttling and
long quota cooldowns that looked arbitrary.

## Decision

At most one active worker may hold a given `(repository, provider source, model)`
pair. A worker may hold more than one pair only as an ordered, pre-reserved
failover list.

The trusted preparation job owns the reservation:

- It selects an ordered list of pairs from the eligible fleet, preferring the
  worker's assigned source.
- It atomically reserves each pair in `factory_model_reservation`, keyed by
  `(repo, source, model)`, tied to the existing claim UUID and lease TTL.
- It may reserve a source-wide slot (`model = '*'`) only when the source has no
  usable catalog in the trusted job. That serializes the source, which still
  satisfies the invariant.
- It fails closed when no pair can be reserved.

The model job receives the reserved list and may run only those pairs. It may
not select a new unreserved pair. In-lease failover consumes the next reserved
pair, then ends. The model job never receives the store token.

The trusted preparation job mints the short-lived OpenCode Go catalog token
through the existing OIDC exchange so it can read the same catalog the model
job reads. That token stays inside the trusted job: it is never a job output,
never a model-job environment value, and is not written to an artifact. This is
the only new OIDC grant; the entry workflow already grants OIDC to the model
job for the agent's own OpenCode session.

Reservations renew and release with the claim. An expired reservation is
replaceable. A model job that never starts leaves only the claim's normal
lease expiry.

`opencode-free` remains the OpenCode Go free-model lane. The existing
`opencode-go` and `opencode` catalog providers, the OpenCode Go OIDC exchange,
and the current free-model eligibility rules are unchanged. OpenCode is simply
no longer a universal default for other workers.

## Consequences

- Concurrent workers cannot stack on one model and self-inflict rate limits.
- OpenRouter, Z.AI, NVIDIA, and Kilo workers can actually run their own
  provider's models.
- Failover is bounded by the reserved list. A worker that exhausts its list
  ends the run instead of selecting an unreserved pair.
- A source with no trusted catalog is serialized until a catalog adapter is
  added. This is safe, but slower than per-pair reservation.
- The store grows by one small row per active pair, released with the claim.

## Alternatives considered

- **Provider concurrency limit of one.** Guarantees the invariant but serializes
  every model at a provider, including distinct models that can run safely in
  parallel.
- **Give the model job the store token.** Removes the trusted-preparation work,
  but weakens the existing boundary that the agent never holds the store
  credential.
- **Deterministic worker lanes.** Cheap, but not a hard guarantee: cooldowns and
  failover change the eligible set, and independent workers can still collide.
- **GitHub Actions concurrency groups per pair.** Queues a second worker instead
  of selecting another pair, and a job cannot change its concurrency group
  after it starts.
- **Keep selection in the model job and reconcile later.** The race is exactly
  the window before the attempt is recorded, so this cannot enforce the
  invariant.

## References

- `factory/.github/scripts/factory_model_failover.py`
- `factory/.github/scripts/factory_opencode_go.py`
- `factory/.github/scripts/factory_turso_leases.py`
- `factory/.github/scripts/factory-state.sqlite.sql`
- `factory/docs/FACTORY_STATE_STORE.md`
