# External integration for a repository using Rotisserie

Issue #10 introduces Rotisserie's first external repository using Rotisserie. The
integration proceeds by observation before mutation: both systems evaluate the
same acquired host snapshot, their normalized decisions are compared, and every
difference must be understood before a bounded canary can be approved.

## Boundary inventory

The first repository using Rotisserie retains product policy and host translation:

- Factory labels, stages, priority labels, branch conventions, and closing-keyword parsing;
- worker-number labels, local-worker identity, and legacy claim activity markers;
- no-diff retry windows and repair or migration lanes specific to a repository using Rotisserie;
- model/provider routes, health rules, prompts, skills, and agent commands;
- GitHub workflow triggers, repository variables, credentials, and rollback controls.

Rotisserie owns portable coordination behavior:

- explicit work dependencies and implementation relationships;
- deterministic eligibility and ranking over a graph snapshot;
- claims, duplicate-work suppression, capacity, and automatic pause/throttle;
- producer/reviewer separation and exact-revision review and CI evidence;
- completion readiness, expired-claim recovery, and human-only boundaries;
- versioned decision evidence and divergence reports.

A repository using Rotisserie must translate its live state through an external adapter and consume only
Rotisserie's versioned package or CLI boundary; it must not import Rotisserie
internals or receive a Rotisserie credential.

## Shadow report contract

A repository using Rotisserie first translates one acquired host view into Rotisserie's versioned
`GraphSnapshot` shape. Rotisserie can then produce its side of the comparison
without the repository using Rotisserie reimplementing scheduling policy:

```bash
rotisserie --config operator.toml decide \
  --snapshot adopter-graph.json \
  --revision adopter-snapshot-2026-09-28T120000Z \
  --at 1790596800 > rotisserie-decision-evidence.json
```

`decide` evaluates eligibility, ranking, active ownership, review of the current commit,
completion readiness, and expired-claim recovery. Its decision snapshot
explicitly declares all six dimensions even when a dimension has no subjects,
so empty recovery or ranking queues still count as observed coverage. The
opaque revision must identify the same acquired host view used by the legacy
baseline. The command hashes the exact graph input, records a non-mutating
operation, rejects graph identities outside the configured repository, and
does not initialize mutable graph state or contact the host.

`rotisserie.application.DecisionSnapshot` is schema version 1. A repository using Rotisserie emits
one snapshot for the legacy baseline and uses `decide` for Rotisserie. Each observation
uses a stable subject identifier and one of six required dimensions:
eligibility, ranking, ownership, review, completion, or recovery. Outcomes and
reasons are strings normalized by the repository using Rotisserie; ranking observations also carry a
zero-based rank.

`compare_decisions` returns a schema-versioned `ShadowReport`. It reports
missing observations and every outcome, reason, and rank mismatch in stable
dimension/subject order. A report with `matches: true` contains no divergence.
Only dimensions declared by both inputs count as observed coverage. Comparison
fails closed unless both inputs name the same graph revision. That
revision is retained in the report so results cannot be mistaken for evidence
about a different host snapshot. Reports also retain their observed decision
dimensions so later cutover policy can reject incomplete parity evidence.

A repository using Rotisserie can compare two normalized snapshot files through the stable CLI:

```bash
rotisserie --config operator.toml shadow \
  --baseline adopter-decisions.json \
  --candidate rotisserie-decisions.json
```

Exactly one input may be `-` to stream it over standard input. The command does
not initialize local graph state or acquire host data. It records only the two
input digests, the normalized report, and `remote_mutation: false` in the local
operation journal. A match exits 0; explained divergence exits 3; malformed
input or a revision mismatch exits 2.

For the normal integration path, the repository using Rotisserie can avoid materializing an
intermediate Rotisserie decision file. `shadow-project` projects the supplied
graph and compares it with the legacy baseline in one read-only operation:

```bash
rotisserie --config operator.toml shadow-project \
  --baseline adopter-decisions.json \
  --snapshot adopter-graph.json \
  --revision adopter-snapshot-2026-09-28T120000Z \
  --at 1790596800
```

The baseline must name the requested revision. The durable evidence includes
the exact baseline and graph digests, the projected Rotisserie decisions, and
the complete shadow report. Exactly one input may be streamed on standard
input, allowing the repository using Rotisserie to keep an acquired host view out of durable local
storage. The command enforces configured repository scope, uses the same exit
statuses as `shadow`, and never acquires credentials or mutates local graph or
remote host state.

This contract performs no acquisition or mutation. Snapshot acquisition,
repository using Rotisserie translation, report storage, credential scope, and later canary
controls belong to the repository using Rotisserie integration. Mutation remains prohibited until
shadow reports explain all divergence, rollback is tested, and an operator
explicitly approves a bounded lane.

## Staged cutover policy

`rotisserie.application.adoption_decision` is the provider-neutral cutover
boundary. A repository using Rotisserie supplies distinct matching shadow reports, a non-empty
lane scope, versioned evidence that rollback was tested, and explicit operator
approval.
The policy holds closed if evidence is insufficient, replayed, incomplete, or
divergent. Expansion additionally requires an observed canary. The required
number of matching runs is configurable rather than hidden in repository using Rotisserie code.

Rollback-drill and canary-observation evidence is bound to the exact lane and
a control revision owned by the repository using Rotisserie. A rollback drill must show an active canary
or expanded lane returning to legacy; a canary observation must show the lane
remaining in canary. Evidence for a different lane or control revision cannot
authorize a transition. The rollback switch takes precedence over missing or
failed parity evidence so an adapter can always leave a canary or expanded
lane. The returned decision is schema-versioned and machine-readable, but it
performs no mutation. The first repository using Rotisserie continues to own the physical switch,
credential scope, live evidence acquisition, and enforcement of the returned
lane at its mutation boundary.

The same policy is available without importing Rotisserie internals:

```bash
rotisserie --config operator.toml adopt \
  --report parity-1.json --report parity-2.json \
  --evidence rollback-drill.json --control-revision controls-2026-09-28 \
  --lane issue-intake --subject label:ready \
  --minimum-matching-runs 2 --operator-approved
```

`rollback-drill.json` uses the public adoption-evidence schema:

```json
{"schema_version":1,"kind":"rollback_drill","lane":{"name":"issue-intake","subjects":["label:ready"]},"control_revision":"controls-2026-09-28","from_stage":"canary","to_stage":"legacy"}
```

`adopt` reads versioned shadow reports, records their digests and the decision,
and exits 3 when policy holds the transition. Its schema-version-2 decision
records both the current stage reported by the repository using Rotisserie and the authorized next stage.
Entering a canary is valid only from `legacy`; expansion requires
`--current-stage canary` plus observed canary evidence. A rollback from
`canary` or `expanded` needs no reports or approvals and returns to `legacy`:

```bash
rotisserie --config operator.toml adopt \
  --lane issue-intake --subject label:ready \
  --control-revision controls-2026-09-28 \
  --current-stage canary --rollback-requested
```

Redundant or out-of-order transitions hold closed. The command never enforces
the decision or performs a remote mutation; the first repository using Rotisserie must map the bounded lane,
reported stage, and action onto its own independently scoped switch and reject
the result if the host-side stage changed after evaluation.

For CLI-only repositories using Rotisserie, an authorized `adopt` result includes that same
schema-version-1 command as `evidence.transition`. Held decisions emit a null
transition. This lets a repository using Rotisserie apply the exact public compare-and-swap contract
without importing Rotisserie internals or reconstructing an operation key.

A repository using Rotisserie that imports the public package can pass an authorized decision to
`prepare_adoption_transition`. The returned schema-version-1 command binds the
lane and stage change to the exact control revision owned by the repository using Rotisserie, and includes
a deterministic operation key for retry suppression. The repository using Rotisserie adapter must
apply it as a compare-and-swap: both `control_revision` and `expected_stage`
must still match before changing only the named lane to `target_stage`. A hold
decision cannot produce a transition. The command contains no credential or
host mutation mechanism; those remain in the repository using Rotisserie's independently scoped
adapter.

## Live parity observations

The first repository using Rotisserie's read-only capture was exercised on 2026-09-28 against fetched
upstream commit `cbea5e1ee3bff4cd76f4a7dc64d48f796b80e5f4`. The captured host view
contained 44 work nodes, three linked changes, 26 checks on the current commit, one semantic
review, and no active claims. Its source digest was
`d1bf88323897d965f005a7acd56e5bbea2257136fc213ada7cd09900c37a75e5`.

The atomic `shadow-project` run supplied the first repository using Rotisserie's observed completion backlog of
eight and configured limit of eight as explicit projection inputs. It compared 94
observations across all six required dimensions with zero divergences. The normalized
baseline digest was
`808f039d78cd863fecbbf2f41ba9595b58cfefb2e05d559fb0d9679bde7103bf`; the
graph snapshot digest was
`4c21c44b4c17bdbf9d41780f1058070129084520c4f0c9f5295edb21b440b3e4`.
No host payload, credential, or mutation plan is retained here.

Repositories using Rotisserie may also supply `--active-changes` and `--wip-limit`. This preserves
automatic pause/throttle on the production side when a host pauses admitting fresh issues because its active change
count has reached a configured limit, even when its completion backlog is not full.

This first observation did not authorize cutover. A distinct matching run, bounded
lane definition, a rollback drill owned by the repository using Rotisserie, and explicit transition approval were
still required before a canary could be entered.

A second read-only observation was captured on 2026-09-28 from a commit in the repository using Rotisserie
`657fe86d9a4af8f914ec8f36412368deb3027e70`. The capture again contained 44
work nodes, three linked changes, 26 checks on the current commit, one semantic review, and no
active claims. Its source digest was
`e03cb2f7181302bc067c1f64d71c21be1c00d3811e9e5b21648ef06e083289ba`.

The second atomic `shadow-project` run compared 94 observations across all six
required dimensions with zero divergences. The normalized baseline digest was
`20f5adaaf5ce2370e6b3ee2cdebd1076b031d2544f3feca4a9ebd1b85ee64c0a`; the
graph snapshot digest was
`4c21c44b4c17bdbf9d41780f1058070129084520c4f0c9f5295edb21b440b3e4`.
No host payload, credential, or mutation plan is retained in the repository.

The two distinct matching runs satisfy the configured parity-count prerequisite.
Commit `88fa4f3fa0bdcfb697133d37de3c88560b3e570b` in the repository using Rotisserie added the owned,
bounded `issue-intake` control. Its tests exercise canary entry, exact-stage and
exact-revision compare-and-swap rejection, and immediate rollback while preserving
the original Factory.

After an explicit canary entry and a zero-divergence observation at a revision in the repository using Rotisserie
(`6fdf11f92f16006a89f750a3085eaebaff361825`), a commit in the repository using Rotisserie
`87748a26485e97f3c061addb0c69b402bae591b1` advanced that bounded lane to
`expanded`. PR #2958 in the repository using Rotisserie then merged the runtime enforcement at commit
`a110f31b295e0f992ee0bf02466ac244d817ffb3`: the centralized assignment path
constructs a repository-scoped graph snapshot from its live controller view,
invokes only the public `rotisserie decide` CLI, and filters fresh issue candidates
to the returned eligible set before any claim mutation. Missing or malformed
control or decision evidence holds admission of fresh issues closed; PR completion remains on
the path owned by the repository using Rotisserie, and changing the control back to `legacy` is the immediate
rollback.

Post-merge dispatcher run
`36633600180`
checked out that merge commit, installed Rotisserie from the exact pinned commit
`0067e8c49cb3a3142a04f6c56f19795a1e81ad3c`, and completed successfully. The
expanded boundary for admitting new issues was evaluated during centralized assignment without an
unavailable/fail-closed error. All four emitted assignments were existing pull
requests (`#2951`, `#2960`, `#2953`, and `#2960`); the run emitted no issue
assignment or fresh issue claim. This is the first observed expanded-stage runtime
execution and completes the bounded Phase 9 adoption contract without removing the
original Factory.

## Hosted operator endpoints

The [hosted single-run status boundary](hosted-run-status.md) documents which
read contract Rotisserie owns and the staging/rollback check before replacing a
repository using Rotisserie route. That read does not change the issue-intake cutover or authorize
any OAuth, dispatch or production configuration change.
