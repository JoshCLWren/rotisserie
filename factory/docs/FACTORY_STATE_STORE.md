# Factory execution and coordination state

GitHub is authoritative for issues, PRs, labels, ownership at mutation boundaries,
commit SHAs, reviews, CI, merges and closure. The factory database never
authorizes a merge. The factory database is a libSQL (Turso) database on the free plan.
Only trusted control-plane jobs receive its URL and a token file (the
`factory-store` action); model jobs receive no factory database credential. Jobs that only
read get `FACTORY_TURSO_READ_TOKEN`. The factory no longer uses Neon; the
repository using Rotisserie application database is separate and unaffected.

## Check recorded GitHub state

The receiver keeps signed deliveries for seven days. A quiet issue can predate
that window. After initial setup or downtime, run the following commands from
`factory/` with the trusted store configuration and the receiver's repository
name. Refresh within seven days so that changes remain available.

```sh
python .github/scripts/factory_github_catchup.py catch-up --repo OWNER/REPO
python .github/scripts/factory_github_catchup.py compare --repo OWNER/REPO
```

Catch-up upgrades the store to the current schema and atomically replaces one
`factory_github_snapshot` row for the repository after the full read succeeds.
The snapshot records open item numbers, states, labels and GitHub update times.
The scan records its start and finish times and the delivery IDs already present
in its first second. Compare ignores pre-scan deliveries and older GitHub
update times. Conflicting states with the same GitHub timestamp have no known
order. Nor does an open delivery dated within the scan establish whether
pagination passed an omitted item before or after it reopened. For ambiguous
items, compare exits 1 and asks the operator to run catch-up again. A subsequent
quiet scan establishes a new baseline without per-item API calls.
Add `--hook ID` only to request GitHub redelivery as well.
That option lists delivery history and sends a request for each missed message.

Compare reads the snapshot and overlays deliveries from the start of the scan,
using GitHub update times to ignore old replays. It makes no writes. Each
command reads the GitHub issues list once, with up to 100 issues and PRs per
page. Compare exits 1 for differences, including missing items. Changes during
pagination or deliveries still in flight can cause temporary differences.
This check covers open membership and labels only. It grants no authority to
merge or to infer CI or review status.

## Execution handoff

The dispatcher discovers candidates once in its trusted Actions job. Small
assignments travel directly through workflow inputs: worker, target kind/number,
stage, linked issue, branch, exact PR SHA and original claim UUID. Reusable
trusted preparation acquires the worker workflow lock, verifies the live,
unexpired transactional claim and GitHub target/stage, and exports bounded
model-health information through job outputs. The model job reads its assigned
target, rejects stage/head drift, and checks the checkout SHA. Fork routing
rejects head drift too. It does not reconstruct the queue.

Before handing a PR assignment to Entry, the trusted dispatcher attests its
PR number, current commit and stage on the existing assignment event, in a single
factory database transaction that proceeds only while the live claim is still
the current claim. Replaying identical context is
safe; changing the recorded generation is refused. Pre-session review-abort
automatic pauses join claim-clearing events to this original claim identity. Legacy claim-clearings
without exact assignment evidence remain historical records but cannot suppress
a current head. This does not change provider or worker automatic pause.

The dispatcher sends a claim's complete GitHub label set only once. Replaying
it after an uncertain response could erase a concurrent owner's labels. If
the acknowledgement is lost, only a live read of the exact target with the
intended label set, no hold, and the original active UUID covering the full
target set permits handoff. A negative read after the CLI's JSON parse error
can clear an otherwise untouched claim. A timeout, unreadable result,
changed scope, or partly projected pair retains its bounded claim for
reconciliation; no model is launched from that uncertainty. Permission
errors still fail loudly. Ordinary reads and unrelated writes keep their
existing retry policy.

Cleanup receives the original claim UUID. A stale completion cannot discover
and clear a newer UUID; an old cleanup whose claim UUID is no longer the
current claim fails closed. Input-driven
workers never perform broad startup/EXIT ownership scans. Explicit publication
handoffs and trusted cleanup preserve the existing checkpoint and non-draft PR
behavior. Controller deployments preserve active sessions; normal liveness and
claim expiration recover interruptions.

The trusted outcome collector also appends separate `checkpoint_evidence`
events for saved, published and validated work. The event identity includes
the source run, original checkpoint SHA, milestone and (where applicable) PR.
Retries can add newly verified milestones without changing the original
terminal execution event. A resumed branch's later commits do not replace
the source checkpoint SHA. These records are not proof of merge or production
deployment; those require separate authoritative GitHub evidence.

Entry persists its trusted classified outcome before sending a completion run
ID to the signal-only completion bridge. The bridge performs one Actions
workflow dispatch with no checkout, factory database connection, demand/registry discovery,
model selection or claim mutation. The duplicate refill workflow and five-minute
completion-demand scan are removed. The canonical hourly dispatcher timer
recovers missed events; productive roster cycles retain their bounded successor.
Migration-lane reconciliation retains its dedicated event workflow.

## One worker per provider/model pair

Trusted preparation reserves the provider/model pairs a worker may run before
the model job starts (`factory_model_reservation`). The row is keyed by
`(repo, source, model)`, tied to the claim UUID and renewed/cleared with the
claim. The model job receives the ordered list as a job output; it never reads
or writes the factory database and may run only those pairs. Failover during a claim consumes
the next reserved pair and then ends.

Selection prefers the worker's assigned source. OpenCode is no longer a
universal default for every worker: `opencode-free` remains the OpenCode Go
free-model lane and is a fallback, not a first choice for OpenRouter, Z.AI,
NVIDIA, or Kilo. When the trusted job cannot read a source catalog it reserves
a source-wide reservation (`model = '*'`), which serializes that source and therefore
still satisfies the pair invariant.

## Discovery is per job

`factory_discovery.py` stores only the current trusted job's scheduling memory
under `RUNNER_TEMP`. It is neither a database nor an artifact cache: no TTL,
refresh claim, compression, cross-run synchronization or latest-artifact lookup
exists. The runner deletes these files when its job ends. Repo/kind isolation
prevents accidental inventory reuse. Jev and auxiliary migration/no-progress
recovery consume the same inventory; sensitive target reads stay live.

A triggering event for a PR passes `pr:<number>` to the dispatcher, which reads that PR and its
linked issue instead of listing the repository. A triggering event for an issue passes its exact
issue. A new issue still requires one open-PR inventory to establish absence of
an existing canonical PR safely; an issue webhook alone cannot prove that
absence. Recovery/roster cycles discover the bounded open issue/PR inventories
once. Worker ownership uses a targeted live label query independent of this
candidate view, so narrowing discovery cannot conceal another active target.
Aged-PR historical discovery runs only on the hourly recovery event.

The generic REST cache, target projection writer, webhook synchronization,
projection reconciliation and compression transport are deleted. The REST shim
only adapts CLI response shapes and reads this job's explicit inventory; generic
API calls and all individual targets/checks/reviews/mutations remain live.

When review backlog pressure admits an urgent overflow issue, the worker and
external claim paths share one transactional reserve per repository. The
acquisition checks for an existing overflow claim and claims on observed urgent
issues. The claim marker lives on the claim anchor. After handoff, the open
urgent PR occupies the reserve in queue policy, including drafts and partial PRs.
Targeted issue dispatch reads the repository issue inventory so it sees the
same reserve as scheduled dispatch.

## Storage mapping

| Responsibility | Factory database table | Notes |
| --- | --- | --- |
| Worker, target, slot, operation and external claims | `factory_lease` | Typed `kind`; acquired in one write batch, renewed only after live run verification, cleared by original UUID; an expired external claim still holds its target for 2 hours |
| Worker, model, provider and credit-pool automatic pauses | `factory_backoff` | Fibonacci streaks grow inside the upsert; quota and throttle refusals write reset-timed automatic pauses |
| Health reset marker | `factory_repo_state.health_reset_at` | |
| Model health and retirement | `factory_model_health` | |
| Operator provider limits | `factory_provider_budget` | Only `concurrency_limit` and `daily_limit`; the daily cap counts today's `worker_assigned` events |
| Provider capacity | `factory_provider_reservation` | Written in the same batch as the claim |
| Provider/model pair reservations | `factory_model_reservation` | Trusted preparation reserves an ordered pair list before the model job starts; tied to the claim, renewed and cleared with it. `model = '*'` serializes a source whose catalog the trusted job cannot read |
| Current-commit PR retry | `factory_pr_stage_retry` | A new SHA is immediately eligible |
| Delivery ranking counters | `factory_worker_metrics` | |
| Runtime projection idempotence | `factory_runtime_event_keys` | A duplicate completion changes nothing |
| Lifecycle, assignment and attempt history | `factory_state_events` | `event_id` is UNIQUE; lifecycle events expire after 30 days, raw model attempts after 120 days into daily counts |
| Model attempt retention | `factory_model_attempt_daily` | |
| Resumable read cursors | `factory_cursor` | One row per name, added in schema version 3. `attempt-history` keeps the last retry-history read time and only its trusted markers, so the next dispatch job reads one delta page (a full read every 6 hours). `outcome-reconcile` lets one dispatcher job per 15 minutes backfill Entry outcomes. `gh-usage:dispatch` and `gh-usage:merge` keep the last 12 jobs' GitHub request counts and the workflow token budget for `baste recap` and `baste limits`. |
| Factory crashes | `factory_crash` | One row per uncaught exception in a factory entry point (`fatal = 1`) or per item a pass isolated after a GitHub failure (`fatal = 0`), added in schema version 4. `factory_crash.py` writes it with a fingerprint (exception type, script, function, line), a short scrubbed message, the scrubbed traceback (at most 16 KB, innermost frames kept) and the run. `prune` deletes rows older than 14 days. The status page publishes the last day's groups without tracebacks; `baste crashes --show` reads one traceback in a trusted job. |
| Item workflow stage | `factory_item_stage` | One row per item, added in schema version 11. `factory_turso_stage.record_stage` writes a `recorded` stage in one statement only while the caller's claim holds the item; `baste labels --backfill-stage` accepts one observed stage or confirmed absence for complete, open, managed factory items. It skips conflicting stages, duplicate observations, and incomplete, blocked, done or manual-only items. The store primitive `backfill_inferred` writes these observations as `inferred`, never replaces a recorded row, and does not make inferred stages authoritative. No factory controller records stage yet, so labels remain the live stage for factory transitions. `baste labels --projection` reads it |
| Dependency links | `factory_dep` | One row per link between two items of a repository, added in schema version 5. `src` blocks `dst`, or `src` is the parent of `dst`; `related`, `duplicates` and `supersedes` never hold work. Rows with origin `body` mirror the `Blocked by #N` and `Depends on #N` lines of open issues and are replaced each dispatcher pass by `factory_deps.reconcile`, which writes only a change. Rows with origin `factory` come from `factory_deps.add(repo, src, dst, kind)`, whose single write refuses a link that would close a cycle; the same reconcile clears (with a `dependency_released` event in `factory_state_events`) a factory `blocks` link whose waiting issue's hydrated body no longer declares it when both items share a stored parent (a split sibling link) or the prerequisite is closed in the snapshot, and never for a claimed waiting issue. Rows with origin `operator` are explicit operator decisions added with `add(..., origin="operator")` (superseding body/factory rows for the same edge, never downgraded by a factory write); reconcile never clears them — only `remove(..., origin="operator")` deletes one, audited with a `dependency_released` event (reason `operator-removed`). An unqualified `remove` deletes only body/factory rows. Schema version 10 widened the origin check to include `operator`. `factory_deps.remove`, `read_links` and `blockers(repo, item, open_numbers=...)` complete the API. |
| Closed-issue memories | `factory_memory` | One row per closed issue, added in schema version 6. `factory_memory.remember_closure` writes it when the serialized pass that works through all ready PRs closes the issue: a summary of at most 1,200 characters (merged PR title and body, last review; prose only), the PR numbers and the changed files. A periodic check-and-cleanup pass that revisits the PR reads the row first and skips the GitHub read. The trusted `validate_assignment` job reads related rows for an issue worker (`factory_memory.py context`). `prune` keeps one line per row older than 30 days and keeps the file list. |

Not carried from Neon: the discovery and projection key families
(`factory-github-get-v1`, `factory-projection-v1`, open issue and PR lists),
`factory_reconciliation_cursor` (0 rows, no writer) and
`factory_check_projection` (writer retired; only the old prune touched it).
The migration tool (`factory_turso_migrate.py`) copies the live tables and
reports the skipped families as counts.

Claims and provider reservations must survive independent workflows because
Actions artifacts, outputs and concurrency groups cannot atomically reserve a
worker, all linked targets and provider capacity. A write batch covers only
claim/renew/clear, never a model session or a GitHub call. GitHub ownership
is rechecked before label changes; CI/review/merge gates for the current commit remain live.

The status job's bounded `factory_state_operations.py prune` step deletes this
repository's lifecycle events older than 30 days and rolls raw model attempts
older than 120 days into daily counts, at most 1,000 rows per batch and five
batches per run. It cannot delete claim, automatic pause or provider state.

## Automatic pauses: real failures, quota and throttle

A model's own failure grows a streak per worker and per exact source/model
pair (`factory_track_record_cooldown.py`). Each class has its own curve:

| Class | Outcomes | Wait after 1 / 3 / 5 / 9 strikes | Cap |
| --- | --- | --- | --- |
| Task | `work_failure` (also no-change and review verdicts), `agent_timeout` | 0 / 10 / 20 / 30 min | 30 min |
| Fault | `provider_failure`, `environment_failure`, `unknown_failure`, `control_plane_failure` | 5 / 10 / 25 / 120 min (Fibonacci) | 2 h |
| Unavailable | `model_unavailable` | 15 / 60 / 240 / 360 min | 6 h |
| Long | `model_policy_violation`, `model_retired_410` | 6 h | 6 h |

Task outcomes say the task was hard, not that the model is broken; item loops
belong to the per-item loop breaker. Only strikes from the last six hours
count, and a success clears the streak. A proven model (clearly above the
fleet rate over seven days) waits nothing for its first two task strikes and
half of every other curve. For `model_unavailable`, a model with a recent
success is not automatically paused by its first strike and never for more than 15
minutes. Readers clamp every stored row to its class cap, so rows written
under the old 24-hour curve end without a reset. Each model streak row stores
the run id and the error text that caused it.

A quota, throttle or empty-balance refusal is provider capacity, not a model
fault. It never grows a streak. `factory_quota_reset.py` decides one automatic pause:

| Refusal | Automatic pause ends | Blocks |
| --- | --- | --- |
| Daily quota | The provider's next daily reset | Whole account, or the pair where limits are per model |
| Monthly quota | First instant of the next UTC month | Whole account |
| Empty credit balance ("Insufficient balance", "Add usage credits", "out of credits") | Recheck after 24 hours | Priced models of that source only (`@credit_pool` exclusion) |
| Throttle (HTTP 429 without a daily limit) | The provider's wait hint, else 5 minutes (at most 1 hour) | Same as the source's scope |
| Oversized request (input above a per-minute token limit) | No automatic pause | Nothing |

Reset policies per source (`RESET_POLICIES`):

- `openrouter-free`: daily, account, next UTC midnight. The OpenRouter limits
  page counts free-model requests "per UTC day". The trusted probe reads
  `GET /api/v1/key` (`free_model_daily_requests.remaining`) without inference.
- `groq-free`: daily, per model. Refusal text such as "try again in 1m26.4s"
  sets the time.
- `gemini-free`: daily, per model, next midnight in America/Los_Angeles (the
  Gemini rate-limit page; unverified from this repository).
- `experiential-free`: daily, per model, next UTC midnight. The provider
  refusal states the daily free limit and reset for the exact model, so only
  that pair cools.
- `runcrate-free`: daily, account. The free weekly allowance resets Monday
  00:00 UTC; being automatically paused at the next UTC midnight is conservative.
- `tokenharbor-free`: daily, account. The free allowance is a rolling 7-day
  window; the factory is automatically paused at the next UTC midnight.
- `routeway-free`: daily, account. Only `:free` model ids are eligible.
- `requesty-free`: daily, account. The free tier is 200 requests/day on
  zero-price models.
- `cheapllm-free`: daily, account. The free beta publishes one model id.
- `meta`: daily, account. Muse Ember promo lane pinned to `muse-ember-1.1`; one shared team rate/spend ceiling, enforced by the provider. Eight concurrent workers by checked-in default (`SOURCE_CONCURRENCY_DEFAULTS`), tunable via the operator `factory_provider_budget.concurrency_limit` row.
- `mistral`, `ollama-cloud`, `cohere-eval`: monthly, account.
- Every other source: no documented reset, so the conservative default is the
  next UTC midnight, account scope.

Where the automatic pause lives:

- account: `factory-provider-backoff-v1:<repo>:source:<source>`. The dispatcher
  filter and `export-fleet-failover-sources` skip the source until it expires.
- pool: `factory-credit-pool-v1:<repo>:source:<source>`, exported to the runner
  as `"@credit_pool": [sources]` in `export-model-exclusions`. Selection drops
  only the models whose catalog row publishes a positive price.
- model: `factory_model_health` status `cooling` for the exact pair.

A later refusal never shortens an active account or pool automatic pause. On the
model health row, a capacity refusal never inherits an end from a different
cause. The row ends at the later of the new end and the older row's end
clamped to its own cause's current cap, and `last_outcome` names the cause
that owns that end. An older `model_unavailable` row counts for at most 15
minutes on a kept model. A real longer quota or throttle end is kept. Readers
of `factory_model_health` (dispatcher exclusions, forced runs, `baste
automatic pauses`) apply the same clamp (`factory_health_cooldown.py`). A capacity
row keeps its stored end, because a throttle row can carry a daily reset.
Old Fibonacci rows whose outcome was quota or throttle no longer block selection
dispatch.

### Reset hints and the probe

After a quota or throttle failover the worker writes one trusted marker:
`FACTORY_QUOTA_RESET: source= model= outcome= kind= reset_at= reset_source=`.
`reset_source` is `text` (the refusal named the wait), `header` (Retry-After or
X-RateLimit-Reset from the probe or a relayed plugin line), `key_endpoint`
(OpenRouter key endpoint), `policy` (the default above) or `unknown` (a free
lane with no published allowance and no duration: no automatic pause is invented). Parsed resets are clamped between now and a
ceiling per kind: 1 hour for a throttle, 2 days for a daily quota, 7 days for an
empty balance, 32 days for a monthly quota. Only provider refusal lines of the
OpenCode log count as text evidence (JSON error events, or lines that start as
an error or carry an HTTP status), never agent prose or tool output.

`factory_quota_probe.py` sends at most one request per source per run, from the
worker shell and never from the model. It prints only parsed numbers. A 401 or
403 is a blocked probe and never a reset signal. OpenCode sends per-session
`x-opencode-*` headers and its own User-Agent to every provider; they carry no
credential and the probe does not copy them. It does copy the registry headers
and the HTTP-Referer and X-Title that OpenCode adds for NVIDIA. The automatic
worker probe never probes the OpenCode Zen and Go lane (`opencode-free`),
`kilo-auto` and `omniroute-free`; they use the policy default. `export-backoffs`
shows each provider's probe method (`key_endpoint`, `inference` or `none`).

### Asking when a model is usable on demand

Free-tier allowances are not published upstream, so the only authoritative
answer is a 429 carrying `Retry-After` (seconds or an HTTP date) or
`X-RateLimit-Reset`. Two paths use the same `factory_quota_probe.probe_once`
function:

- Run the repository using Rotisserie's **Factory Model Availability** workflow with `models`
  (`provider/model` ids, comma separated) and/or `providers`. With neither, it
  probes the configured free-promo boosts. It uses the masked Actions secrets,
  one request per model, and uploads `factory-model-availability` JSON.
- Run `baste models availability PROVIDER/MODEL ...` locally. It reads a local
  key such as `~/.config/opencode/go-key`; `--via github` runs the workflow
  instead.

The table columns are **model | source | status | available_after | basis**.
`available_after` is the exact stored boundary. `basis` is `retry-after`,
`x-ratelimit-reset`, `available` (a 200), `blocked` (401/403), `unknown` (a 429
with no duration), or an HTTP/transport reason. The parser accepts Retry-After
seconds or an HTTP date, and X-RateLimit-Reset as a microsecond epoch (the
audit plugin relays it verbatim), millisecond epoch, second epoch or delta.
Every value is range-checked before any date conversion: zero means now, and
anything negative, non-finite or beyond the 32-day bound is `unknown`. No input
raises from the parser. The automatic worker probe still caps a long throttle
at one hour by design; the on-demand path uses the source's period so a
free-tier daily end is preserved. Known limitation: a millisecond-valued delta
in X-RateLimit-Reset (for example 60000 meaning 60 seconds) is read as 60000
seconds, because magnitude dispatch cannot tell a ms delta from a seconds
delta; this is inherent to the header's ambiguity and pre-existing. A timed
answer is written to
the existing `factory_model_health` automatic pause with a capacity cause, whose
stored end wins; a 429 without a duration writes health `unknown`, the basis
suffix in `last_outcome`, and no automatic pause. `unknown` is a legitimate answer:
never read it as "available now". `baste models PROVIDER` publishes the same
boundary in its Available column, and `baste backoffs` prints it relative to
now and in local time.

### Dispatch eligibility

- A catalog reservation (no pinned model) is admitted only when its source's live
  published catalog lists a model outside the exported exclusions and any
  credit-pool automatic pause (`factory_state_operations_slots.py`). Sources without a
  key-free catalog, and unreadable catalogs, stay eligible; the run job checks
  the authenticated catalog before a session.
- A review PR whose claim ended before a session (for example because every
  eligible model authored its current head) is automatically paused in `cooling_prs` from its second such abort
  in 24 hours. It waits `FACTORY_REVIEW_FAILURE_COOLDOWN_SECONDS` times
  (aborts - 1) after the latest abort, up to 6 hours.

### Operator commands

- `rotisserie factory backoffs --via github` lists per provider: capacity
  automatic pauses with their reset source, Fibonacci automatic pauses (old quota-caused
  streaks are marked), model health automatic pauses with the run and error behind
  them, and models kept hot by their track record, with next retry in local
  time. It runs `export-backoffs` in the trusted label claim workflow.
- `rotisserie factory backoffs reset --quota-only --via github` deletes the
  Fibonacci rows and health rows for automatically paused models that quota and throttle refusals wrote,
  and the account and credit-pool automatic pauses (use it after adding credits or when
  a policy default was wrong). It caps every other Fibonacci row at one day after
  its last update, keeps real streaks, and does not write the full-reset marker.
  The full reset also clears credit-pool automatic pauses. It runs
  `reset-model-health --quota-only` in the Factory Model Health Reset workflow.

## Multiple holders on one target

A normal claim lets one worker hold an issue or PR. Incident racing (#239)
needs several separate attempts on one issue, and a planned collaborative mode
needs one claim per piece. Both use slots of one target:

- key `factory-lease-v1:<repo>:slot:<number>:<slot>`, where `<slot>` is
  `attempt-K` or `piece-<id>`. Slot keys are outside the `target:` namespace,
  so the single-holder readers (next selectable work, external claims) never see them;
- `acquire_slot(repo, worker, number, slots)` in
  `factory_turso_slots.py` is the only allocator. In one write batch it takes
  the first free slot from the ordered list, writes the slot row and the worker
  row with one claim UUID, and reserves provider capacity like a normal claim;
- one claim per worker; siblings on one target use distinct providers unless
  the caller passes `distinct="none"`;
- an expired slot is free again, like an expired worker claim. Renewal of
  verified running workers keeps a live attempt's slot;
- `release_lease` and `renew_verified_workers` clear and renew slot rows by
  claim UUID, so a slot claim has no separate clear path.

Nothing assigns slots yet: the dispatcher still claims one worker per item.

## CI and review completion routing

The check-completion workflow sends an explicit `pr:<number>` triggering event only for
an open, non-draft PR on its current commit. It never uses an advisory
database snapshot to authorize a merge. Ordinary CI/guard/review success and
failure events do **no factory database lookup or write**. A failed trusted review transports
only its current commit and workflow-run ID into the retained
`factory_pr_stage_retry` table, idempotently, so a broken reviewer does not
immediately spin. The lightweight event job still verifies live GitHub PR
state before dispatch. This replaces the old per-check projection writer and
its additional coalesced-database triggering event.

The old `factory_check_projection` relation is no longer created by fresh
schema initialization or consumed by factory readers. Its historical rows
remain physically present until the separately verified retention migration
removes them.

## Retention

Lifecycle events keep the 30-day prune, scoped to the repository. Raw
`model_attempt` events are kept for 120 days. The status job then moves older
ones, in one batch, into `factory_model_attempt_daily` (repo, UTC day, source,
model, outcome: attempts, timed attempts, total duration). The longest raw
reader is `rotisserie factory estimate-history`: 45 days by default and at
most 120 (`estimate_neon.py` `DEFAULT_DAYS`, `DAYS_RANGE`). The reliability
export and runtime view read 24 hours and 7 days, and the outcome reconciler
reads 12 hours. A reader that needs per-model history older than 120 days
reads the daily table. Reliability and runtime-view exports run at most once
an hour.

## Neon measurements before the factory database (history)

Baseline inspection on 2026-11-15, on the retired Neon database:

| Category | Observed rows / bytes |
| --- | --- |
| KV physical allocation | ~537 live rows; 174,710,784 allocated bytes including indexes/dead tuples |
| Generic GET payloads | 72 rows; 12,351,733 payload bytes |
| Repository discovery/registry payloads | 3 rows; 989,729 payload bytes |
| Target projection payloads | 401 rows; 928,150 payload bytes |
| Claim payloads | 21 rows; 2,577 payload bytes |
| Worker/model/provider automatic pause payloads | 38 rows; 7,494 payload bytes |
| Event relation | 13,813 rows; 3,973,120 allocated bytes |
| Dispatcher 43770738388 artifacts | One Jev decision artifact; 444 bytes |

`pg_stat_statements` is unavailable. Cumulative table counters are not per-cycle
query measurements, and physical allocation is not active payload size. Do not
claim achieved query or storage savings from these baseline figures alone.

Merged handoff #5218 (`16753f4f69`) passed main CI 43770738444 and production
deployment 43770738284. Completion #5219 (`4a670a4085`) used actual fast-merge run
43771375653 and passed main CI 43771394475. Live completion signal 43771827145
completed successfully with an actual terminal Entry run ID and woke dispatcher
43771835176, whose run title carries that completion context.

**The registry-snapshot migration:** after the production cutover, legacy check-table cleanup,
redundant lifecycle observations, final bounded-retention policy/cleanup,
complete live worker/continuation evidence and actual before/after per-cycle
measurements remain. A green merge or a simulated handoff does not establish
those acceptance criteria.

## Factory database schema

`factory-state.sqlite.sql` is the schema. It has typed, indexed columns for the
properties that queries filter on, a unique `event_id`, epoch-second times
compared against the database clock, a `repo` column on every table and a
`_schema_version` table (Turso Cloud cannot set `PRAGMA user_version`). The
dispatcher's `bootstrap` step applies it; every statement is idempotent.
`ensure_schema` runs the statements only when the stored version is behind
`SCHEMA_VERSION`, unless it is forced (`baste schema --apply`). Each attempt
stores its result, the objects it created and any error in the one-row
`_schema_upgrade` table. A failed attempt is stored in a second write, then
the error is raised. `factory_turso_schema.py status` reads the result and the
objects without a write, so the read-only token can run it.

## libSQL factory database

`factory_libsql.py` and the `factory_turso_*` modules implement the factory
state. `factory_state_ledger.py` and `factory_state_operations.py` keep the
public names and the command lines that workflows call. Every write is one
Hrana batch: BEGIN IMMEDIATE, the statements, COMMIT, in one HTTP request.
The first statement holds every authorizing check (key free, external work in
progress, daily cap, slot provider) and each later statement runs only if that
row carries this call's claim or event identity. An external handoff marks the
claim pending with a nonce, verifies on GitHub with no transaction open, then
finalizes only if the nonce and every target row still match. A lost response
is reconciled by reading the claim or event back before one resend. An
unreachable or `BLOCKED` factory database raises, so acquisition fails closed.

The trusted environment names the factory database: `FACTORY_TURSO_URL` with the token
in the file `FACTORY_TURSO_TOKEN_FILE`, or `FACTORY_STATE_SQLITE` for a local
file. `FACTORY_STATE_REQUIRED=true` makes an unconfigured factory database fatal; each
reusable workflow sets it whenever the repository using Rotisserie passes the factory database URL.

Tests never open a real store (#904). In a pytest process and the processes it
starts, and inside a `unittest` run such as a `--self-test` step,
`factory_libsql` raises `RealStoreRefused` for any server that is not
on this machine at port 32768 or higher, and for any store file outside the
system temporary directory. No setting turns this off. A local `sqld` of the
operator listens on a fixed lower port, so tests cannot reach it either. No
workflow or command runs tests against a hosted database. `baste schema` checks
the store's tables without running tests.

New factory claims pause while live Turso usage is critical:
`claims_paused` reads the Platform API (`factory_turso_usage.from_env`)
at claim time, and `acquire_lease` and `acquire_slot` raise
`ClaimsPaused`. The published `db_usage` in `factory-stats.json` is a
display-only projection (shown with its snapshot age); it never
decides. When a Turso factory database is configured but usage cannot be read
(no Platform API token in the job, or an error report), new claims
fail closed with the reason recorded. An operator's explicit target
is not paused by usage. Renewal and claim-clearing never pause. A `BLOCKED`
factory database refuses every request on its own. Factory database faults precede the pause:
an unreachable factory database raises `StoreUnavailable` (a loud failure), never a
graceful `ClaimsPaused` skip; on a reachable factory database the pause still
grants and writes nothing.

Track-record decisions (model picks, proven-bad skips, automatic pause
relief) likewise read trusted outcomes from the factory database
(`export_reliability`) whenever the deciding process can read the
factory database; an unreadable consulted factory database fails closed. Only a process
with no factory database access (the run job's advisory pick) falls back to the
published snapshot, and its age is named in the pick reason.


### Dispatcher advisory holds history

The trusted roster step keeps three **advisory** query results inside its
private job temp directory for at most 60 seconds: historical review-abort
rows, current-commit stage-retry cooling rows, and the loop breaker's raw
terminal-run and park rows. New evidence can take that long to affect
advisory automatic pause or a loop hold; each worker still matches its exact current
head, stage, lookback, automatic pause deadline, window and exemptions against the
raw rows. Other jobs and standalone calls read the factory database directly. Claims,
budgets, WIP, eligibility, claim acquisition and park clear are never
served by these caches. Backlog stamping queries loop and park evidence only.
The same ≤60-second roster-step sharing serves today's assignment rows for
daily-usage counts (`FACTORY_ROSTER_DAILY_USAGE_CACHE`): counts are recomputed
per call against the caller's UTC day, and the atomic claim batch still
revalidates daily caps live.

The roster job likewise shares raw `factory_model_health` rows and active
provider automatic pauses for at most 60 seconds across its Jev stats steps,
targeted dispatch candidate evidence and the recovery view. Candidate
health and the stats list of automatically paused models recompute their deadline filters from
the shared rows per call; eligibility and claim acquisition read health
live per pair.

The same roster step also shares raw provider/pool rows for capacity automatic pauses
for at most 60 seconds; the bucket/state conversion and expiry recheck run
per call, and eligibility reads provider automatic pauses live. Plan steps 2–3
(write-time aggregates and one fleet snapshot row) remain blocked until the required checks pass on the
production residual measurement in #273, not on further memoization.

The roster job likewise shares raw `factory_worker_metrics` rows for at most
60 seconds across its Jev stats steps and the dispatch step's rank. Worker
scores and the stats top-100 are recomputed from the shared rows per call;
claim acquisition never reads worker metrics.

The same roster step also shares the model-exclusion snapshot rows (blocking
`factory_model_health` rows and active model automatic pauses) for at most 60
seconds. Each worker recomputes the automatic pause deadlines from the raw
rows; the exact-model override pair read and claim acquisition always read
live. Provider/pool reads of capacity automatic pauses use their own separate cache.

The dispatch step also shares today's per-source assignment counts for at
most 60 seconds and only within the same UTC day. That count is advisory
pacing for the budget filters; the claim batch recounts today's
assignments live in its guard SQL.

The trusted dispatch/recovery steps also share the runtime view's raw
latest-per-worker event rows for at most 60 seconds. The projection and the
candidate-health read recompute per call, and a snapshot is abandoned the
moment any cached row crosses the seven-day window boundary.

Use the dispatch job’s per-statement metrics to check review-abort joins,
stage-retry reads, loop-evidence reads, model-exclusion reads,
reads of capacity automatic pauses, worker-metrics reads, daily assignment counts and
runtime-view reads per
roster, then compare 24-hour reads and writes alongside assignments and
completed work. A lower statement count in a local fixture is not a
billed-row measurement.
