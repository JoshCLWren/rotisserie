# Changelog

All notable changes to Rotisserie will be documented in this file.

The project follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/)
and [Semantic Versioning](https://semver.org/spec/v2.0.0.html). While the
public version is below `1.0.0`, minor releases may change unstable APIs; every
such change must be called out here and in its release notes.

## [Unreleased]

### Added

- [Factory architecture and operator guide](docs/factory-architecture.md), covering
  the webhook board, claim lifecycle, Baste, labels, workflows and merge paths.

- A local board in `factory/board`, run as a container. An agent asks for work with
  a push to the `board` branch and gets one job that is already claimed, with exact
  steps. The board ends the job when the pull request, push or review arrives. It
  reads only the factory store and does not call GitHub.

### Changed

- `baste re-age --stale` and the scheduled check now use a flat limit of 12 hours
  since the pull request opened, for every open pull request. Before, the limit
  followed how long pull requests normally took, so a slow week hid old work,
  and pull requests without a factory label were never re-aged.

### Fixed

- A waiting `/claim` is no longer dropped because a different agent released the
  same item later. Once nobody holds the item, the claim is answered; while
  someone still holds it, the claim waits for that release to be answered.
- `baste answer` no longer repairs labels after each answer, and asks GitHub only
  once whether an old command was answered. Before, one claim took about 40
  seconds, and several together passed the live board's 2 minute limit.
- The live board keeps a third of the hourly GitHub limit for claims, rebuilds
  at most every two minutes, and retries a claim that it could not answer.
- `baste pause` now also records the pause in the factory store, and the
  watchdog obeys it. Before, the watchdog kept retrying the turned off
  dispatcher and then started a local worker while the factory was paused.

### Added

- `baste re-age --stale` re-ages every pull request past the age limit, and
  `services.sh` runs it every hour. A re-age no longer fails because main moved
  before GitHub rebuilt its trial merge.
- `baste answer` answers claim commands from your computer, without waiting for an
  Actions runner.
- Comment commands `/help`, `/next`, `/status`, `/claim NAME` and `/release NAME` on
  issues and pull requests, decided by the claim database. The factory board now
  explains the whole job to a worker without baste, shows what each item needs and
  lists new work that waits only for a free factory worker. The reusable
  `rotisserie-board.yml` workflow publishes it on events.
- An `agent:NAME` label now records a claim in the factory database, and the
  database alone decides who holds the item. Agents that share one GitHub login
  get separate claims. The hourly label doctor removes an `agent:NAME` label that
  no claim backs, and ends a claim whose label is gone. Before, the label was a
  hold by itself, so a leftover label blocked an item that `baste` showed as free.
- `baste re-age PR` makes an old pull request current: its change becomes one
  commit on main in a new pull request at the front of the queue, with its
  credits, open findings and first opened date. The old pull request closes with
  a link and keeps its branch. The scheduled stale check does the same to pull
  requests past the adaptive age limit.
- The hourly label doctor now ends an outside claim that has been expired for 24
  hours and clears its `factory:claimed` label in the same pass. Before, an
  expired claim held its item until a person revoked it.
- `baste board` shows the factory board as a derived view of `baste ready` plus
  live pull request, ownership, review, check and deploy facts. A row is
  executable only when `baste ready` offers it, the factory store was read and
  its ownership is not contradictory. `--refresh` publishes it to the discussion
  named by `--discussion` or `FACTORY_BOARD_DISCUSSION` (#745).
- `baste leases ... --verdict` prints one explicit preflight verdict for a
  review or merge lane: `clear` only when the factory store answered for the
  exact target and holds no active lease, `held-by-<holder>` when another lane
  owns it, and `unavailable-with-evidence-<reason>` when the store could not be
  read. Empty owner labels are never treated as proof of no lease, and every
  in-repo review/merge dispatch brief now requires the verdict before acting
  (#709).
- `baste burndown` answers how long it takes to close every open issue at the
  current pace. It counts only closures whose `via:` lane is active now
  (provider set up and not switched off; model not switched off, excluded,
  paused or retired), reports inactive and unattributed closures separately,
  subtracts new issue intake for the net projection, and shows the
  closure-only time to zero when no new issues arrive. The local control room
  and hosted control room gain the matching `read:burndown` control.
- File-size caps are now derived from the base ref at check time instead of
  a committed baseline registry (issue #526): `scripts/check_file_size.py`
  measures each tracked source file's line count in the merge-base tree
  with `origin/main` (override: `--base-ref` / `$FILE_SIZE_BASE_REF`) and
  caps it at `max(500, that size)`, so an existing oversized file may only
  shrink, shrinkage is banked automatically on the next check, and growth
  past the base-ref size fails with a split instruction. New files keep
  the absolute 500-line limit. `tests/file_size_baseline.json` is deleted;
  no scheduled lowering run exists and parallel PRs share no cap record to
  collide on. The check fails closed when no base ref resolves (fetch it
  with full history), and CI checks out with `fetch-depth: 0` so
  `origin/main` is available. The sole code-scoped exception remains the
  non-shipped `prototype/` tree.

### Removed

- `baste store selftest`, the `factory-turso-selftest.yml` workflow and its
  Diagnostics button. They ran tests against the hosted store. Re-running the
  installer removes the adopter's caller. `baste schema` checks the store.

### Fixed

- An outside claim that expired more than 2 hours ago no longer blocks new claims
  when the hourly label doctor does not run. The next claim replaces it.
- Tests cannot open a real factory store: under pytest or unittest the store refuses remote
  servers, fixed local ports and files outside the temporary directory.
- The dispatcher's per-source cap stage no longer crashes with an uncaught
  `JSONDecodeError` when an upstream stage dies without printing its worker
  array (for example a store timeout in `factory_state_operations.py rank`).
  `factory_dispatch_caps.py` now parses stdin through `parse_workers()`, which
  raises one typed `DispatchInputError` naming the observed input (empty, a
  decoder position, or a non-array JSON type) and the likely upstream failure;
  the CLI prints it as a single `::error::` annotation and exits 1, so the
  cycle fails cleanly and the real store error stays the reported cause
  instead of a secondary crash.
- A label claim controller that fails at startup now always publishes one JSON
  report with the run URL, step outcome and conclusion as evidence, and the
  bridge/verdict path names the run conclusion instead of returning silence.
  A lease read that cannot complete becomes
  `unavailable-with-evidence-<reason>` (never an implied `clear`), so a merge
  routes through the canonical ready-merge drain instead of starting blind
  (#709).
- A red `main` no longer deadlocks the merge drain when an authorized fix PR is
  ready but not labelled `main-breakage`. With no labelled repair present, the
  drain now validates each ready candidate by merging it into the red `main` in
  a synthetic tree and running product CI; only a green merged-tree preview is
  landed. The labelled main-repair lane keeps priority, and pending or
  unverified main still waits.
- The red-`main` repair-preview fallback now probes at most
  `FACTORY_DRAIN_REPAIR_PROBE_LIMIT` non-green candidates per drain run
  (default 3, clamped 1-10). Each non-green preview releases its claim and logs
  the remaining candidates, then the drain exits cleanly. The probe order
  rotates with each run (an offset from the run id modulo the candidate count),
  so candidates behind the bound get their turns on later runs instead of the
  same first non-green ones being re-probed forever, while a long queue of
  non-fixing PRs still cannot hold the drain.
- `baste refill` and `baste doctor` explain the red-main repair lanes: a ready
  PR carrying `main-breakage` uses the direct fast lane, while unlabeled ready
  PRs may be preview-validated with a synthetic merged-tree CI run only when no
  ready PR carries the label. The label glossary and local-factory guidance say
  when to add it (#633).
- `baste doctor` no longer appears to hang on a large factory: each check runs
  under a GitHub time budget and the whole scan has its own, so a slow read
  reports `timed out; not checked` and later checks are listed as skipped
  instead of holding the report for minutes. A hanging `gh` subprocess is now
  killed at the check's remaining budget rather than only at the per-call
  timeout, and a read cache lock wait is capped by the same budget.
- Self-heal no longer closes a pull request. A parked PR is only salvaged (one
  targeted repair when the real diff is small) or left parked with an
  operator note naming the head it judged; the `factory:parked` label and the
  park record stay until a person acts or a new head releases them. The
  closure gate, its review-engagement reader and the tests that asserted
  closure are deleted, and duplicate PRs are parked with repair context and
  `factory:duplicate` instead of closed. `baste reopen` un-parks and re-ages an
  item; `baste close` is the deliberate way to close one. ComicPile #6726 was
  closed as a failed attempt at 02:41 on head `6496c92f8509`, reopened by its
  owner at 02:56 because that head had never been reviewed, and closed again
  at 03:06 by the same heuristic. Some stale PRs now linger until a person
  looks; that is the accepted trade.

- Model trailer provenance is no longer fail-open (issue #544). Every factory
  wrapper that commits worker changes now ends the commit with a contiguous
  `Model: <runtime model id>` trailer block (`Model:` last), checkpoint
  commits put `Model:` last in their trailer block, and the new
  `check-model-trailer.py` validator fails a new commit whose trailer is
  missing, ambiguous, or separated from the end of the message by a blank
  line; it runs from the `commit-msg` hook and in CI on pull-request commits.
  The shared reader in `factory_review_policy` still finds legacy
  split-paragraph trailers in merged history. A head with no author evidence
  at all resolves as *unattributable*: every recorded author is excluded and
  the review gate counts no approval until the author is attested, instead
  of excluding nobody. Candidate-health and delivery-funnel parsing now use
  the same canonical trailer regex, and the console reads its fail-closed
  source texts from the one exclusion resolver.

### Added

- `baste migrations` shows numbered-migration allocation before workers
  collide: each declared family's versions on the default branch, the files
  open factory PRs add, every version claimed twice, and the next free
  version for new work and for each colliding PR. The factory overlay also
  gains `.github/scripts/renumber_migration.py` (dry run by default), which
  renames one migration file to a target or next-free version, rewrites the
  exact filename references it can prove safe in text files, refuses on any
  it cannot, and runs a family's declared `fixture_command` instead of
  hand-editing fixtures.
- `baste --version` prints the source revision the console was built from, its
  branch, dirty state and build age; `baste doctor` adds an `install provenance`
  row that warns when that revision is behind its source checkout's
  `origin/main` or when the checkout was dirty at build. A console reinstalled
  from a stale checkout no longer looks like a factory problem.
- An editable `baste` install reports the live checkout instead of its frozen
  build record: `--version` shows the current HEAD, branch and dirty state with
  no misleading build age, and `doctor` compares that HEAD with `origin/main`.
  Its hints tell editable users to pull (no reinstall) and wheel users to check
  out main and reinstall.
- `baste doctor --preflight` runs only the three fast trust checks an agent
  needs before its first read: install provenance, the GitHub credential, and
  store reachability. It makes one cheap authenticated GitHub call, never scans
  or dispatches workflows, exits non-zero when the console cannot be trusted,
  and warns without failing when no store is configured on this machine.
- `baste cache-trim --config disk.toml [--apply]` trims shared `CARGO_TARGET_DIR`
  caches by age (issue #502): `incremental/` and `examples/` go, `deps/` artifacts
  idle for the `[disk]` `idle_hours` go, and a cache a running cargo or rustc uses,
  or any path outside `target_roots`, is never touched.
- `baste models` accepts both OpenCode Go and Zen exact-model routes for the
  `opencode-free` source. Operators can boost, unboost, disable, list and pin a
  Zen `opencode/<model>` pair without hand-editing `FACTORY_BOOSTED_MODELS`;
  bare IDs still qualify to the primary Go route.

- `baste scorecard [--since 24h|7d]` prints the factory's leading indicators in
  one table: time to merge, oldest open PR and issue with their stage label,
  re-merge rounds per PR, approvals invalidated by a no-op sync, collision
  repair rounds, dispatcher crashes by fingerprint, and quota exhaustion
  (unknown until the rate-limit lane instruments it). Every number names its
  window and method; missing data is `unknown`, never zero. Reads are bounded
  and shrink the sample rather than failing when quota is low.
- `baste prs` explains the open factory pull-request backlog: each PR's next
  blocker from the factory labels, the newest acceptance-gate rejection at its
  current head, and the window's opened, merged and closed-without-merge counts.
  It also prints the
  PR-WIP, review-backlog and entry limits next to their defaults, so a limit set
  far above the backlog is visible instead of silently disabling backpressure.

### Changed

- CI-repair concurrency is now work-conserving: the effective repair limit is
  derived each dispatch pass from red-queue depth and idle PR-WIP capacity
  instead of a static cap of two, so a standing red queue no longer starves
  while review capacity idles. Derivation order is explicit -- main-breakage
  repairs first, then review, findings and implementation guarantees from
  their existing caps, then normal repairs from the remainder -- so elastic
  repair capacity cannot starve other delivery work. `FACTORY_WIP_REPAIR`
  (default raised to 8) is now the operator ceiling on that derivation,
  further bounded by the review WIP limit; loop-breaker holds, no-diff retry
  limits, and per-model and per-source budgets are unchanged.

### Fixed

- The factory test suite no longer leaks a bound store across tests. An
  autouse fixture unbinds the process-cached store (and restores the store
  environment variables) around every test, so a later test that intends "no
  store configured" cannot read a previous test's SQLite store and call
  GitHub endpoints its stub never allowed — the intermittent
  `issues?labels=factory%2Cumbrella` failures in the self-heal sweep tests.
  A regression test binds a store deliberately without cleanup and asserts
  the next test starts with no store bound (#545).
- `baste` keeps working where GitHub GraphQL is refused but the REST API
  answers (fine-grained tokens, sandboxed agent sessions). `gh issue list`,
  `gh pr list` and `gh pr view` calls with fields REST can reproduce exactly
  are rebuilt from REST after the first GraphQL refusal; any other call still
  reports the refusal. `why`, `next`, `leases`, `report`, `sync` and the
  incident and external-check reads were failing with HTTP 403 there.
  REST preserves the whole requested list, but reads at most 20 individual
  PRs for mergeability. Missing or changed-head evidence stays unknown, and
  the console will not admit new work from an incomplete merge-state snapshot.
- `baste run` no longer reports "GitHub says that does not exist" right after
  "Request sent": a dispatch run GitHub just created can answer 404 for its jobs
  for a few seconds, so the console reads them again before giving up.
- `baste unstick` and model choice no longer stop with "No set-up, unpaused
  model has a track record" when the login can read the published track record
  but cannot list repository secrets. A provider whose model delivered pull
  requests in the window stays a candidate, and the plan says setup was not
  verified because the worker checks credentials at start. An empty secret list
  still means the provider is not set up.

- CI-repair sessions start with the failing required checks matched to
  the assigned commit, direct job links, and bounded available annotation
  diagnostics. Missing or stale evidence is identified as pending rather than
  a reason to make a placeholder commit.

- Trusted checkpoint snapshots exclude dependency stores, Rust build outputs,
  and generated test reports independently of worker-edited ignore rules.
  New local ancestry containing reserved artifact changes is refused before
  checkpoint publication; existing base files and the worker index stay intact.

- A looping pull request is no longer parked by default. The self-heal sweep
  gathers the linked issue state, real diff size, prior repairs and split
  eligibility, asks Jev for one bounded disposition (repair with a different
  action/model, close as superseded, close and requeue/split, or split), and
  applies it immediately. A park remains only when Jev and the evidence cannot
  choose a safe action; the deterministic evidence fallback covers Jev outages.

- A parked pull request is classified from evidence before the sweep acts: a
  closed linked issue closes it as superseded, a small real diff releases the
  park for one targeted repair, a large or repeatedly parked diff closes as a
  failed attempt and requeues its issue, and unreadable evidence leaves the
  park for the next sweep. The park reader also orders events by their
  autoincrement id, so a park after a release in the same second is kept.

- Issues that declare a dedicated branch
  (`<!-- factory:dedicated-branch:BRANCH -->` or `factory:dedicated-branch`) are
  held from ordinary implementation. The branch's own automation owns the PR, so
  the factory no longer opens a work-checkpoint PR that the scope gate can only
  reject; `baste why` names the hold.

- Review terminal markers survive an unpaired code fence. The extractor pairs
  fences before deciding whether a marker is inside a block and treats an
  unmatched fence as literal text, so a diff's stray closing fence no longer
  hides the final `FACTORY_GATE_*` line and the bounded recovery can still run.

- Semantic reviews can now return a terminal `repair`/`reject` for a blocker
  that has no line on the changed diff. The `FACTORY_REVIEW_FINDINGS_V1` record
  accepts an optional `blockers` list (scope, missing artifact, test-only diff,
  wrong branch, unmet acceptance item, missing evidence). A valid blocker
  requests changes through the trusted controller and a durable summary review
  instead of failing the run as `review-findings-missing`; recovery accepts a
  structured blocker record and no longer discards a correct non-approval.

### Changed

- Factory merges now default to a descriptive squash across the ready drain,
  worker-direct route and their REST fallbacks. The final subject is the
  reviewed PR title with its number; the body keeps the concise product
  summary and issue/PR references, and refuses placeholder titles instead of
  inventing one. Adopters may select `merge` with `FACTORY_MERGE_METHOD`; the
  self-dogfood canary uses the same descriptive squash policy.

- The semantic review lane is now strictly read-only. A reviewer that edits the
  checkout during a review no longer has those edits pushed as "repairs": the
  worker discards the local changes and commits, restores the assigned head, and
  decides the verdict against the head the review actually compared. Previously
  a review could move its own head, invalidate its snapshot, and consume the
  run.

- A semantic review that reached a terminal gate marker but produced no
  parseable line-anchored findings record now gets the bounded same-session
  evidence recovery instead of being released as `missing-semantic-verdict`.
  Recovery was gated on the findings record having already parsed, so the one
  failure class recovery exists to repair was the one class it never ran for,
  and the PR was re-dispatched into the same loop forever.

- Repeated transient semantic-review failures now cool down per PR and exact
  head instead of consuming worker after worker. The dispatcher holds a PR once
  `FACTORY_NO_DIFF_RETRY_LIMIT` trusted transient failures share its current
  head and stage, starting at `FACTORY_REVIEW_FAILURE_COOLDOWN_SECONDS` and
  doubling to a six-hour cap before the next automatic retry. A change-diagnosis
  release now pins the head the review compared, so a genuine new head always
  gets a fresh review while a false head-change on an unchanged head counts as
  an infrastructure failure. The hold appears in the assignment trace as
  `exact-head review retries cooling` with its count and last reason.

- The runtime view (`export_view`) reads only the two newest terminal and
  heartbeat events of each worker, through two new partial indexes (schema
  version 7). On a copy of the live store it read 2,622 rows a call, not 7,391,
  with the same result.

### Added

- Memories of closed issues, after Beads' compaction. When the merge drain
  closes an issue, it stores one capped summary in `factory_memory` (schema
  version 6): the merged PR's title and body, its last review and its changed
  files. It uses one GitHub read and one store write, once per issue and PR.
  A worker that starts on an issue gets the memories of related closed issues
  in its prompt: issues joined by a dependency link, issues with the same
  parent, or issues whose PR changed a file the new issue names. The block is
  at most 3,000 characters and is labelled as background. The prune step
  compacts memories older than 30 days to one line.

- Dependency links between factory items, after Beads' `bd dep`. A new store
  table, `factory_dep` (schema version 5), holds `blocks`, `parent-child`,
  `related`, `duplicates` and `supersedes` links. Each dispatcher pass copies
  `Blocked by #N` and `Depends on #N` lines from open issue bodies into it,
  and writes only a change. Factory code adds its own links with
  `factory_deps.add(repo, src, dst, kind)`, which refuses a link that would
  close a cycle. The dispatcher never takes an issue that waits on an open
  issue, including through a parent. A cycle declared in issue bodies is
  reported in `baste why`, `baste ready` and the status page, and its issues
  stay held. `baste why issue:N` lists each link and its source.
- `baste ready [--json] [--via github]` lists claimable work in the
  dispatcher's own order, with each item's stage and next action. The
  dispatcher, `baste next` and `baste ready` now call one function,
  `factory_ready.pool`, so `next` also applies intake, retry cooling and loop
  parks. Each dispatcher pass stores its top ten ready items and the status
  page publishes them as `ready` in `factory-stats.json`. Both control rooms
  show the list.

- Factory crash capture. Every Python entry point a factory workflow or worker
  script runs installs `factory_crash`: an uncaught exception still prints its
  traceback and fails the run, and also prints a GitHub `::error` annotation
  and stores one `factory_crash` row (schema version 4) with a stable
  fingerprint, a scrubbed message and the scrubbed traceback. The worker and
  checkpoint shell scripts get an `ERR` trap that does the same for a failing
  command. `baste crashes [--since 6h] [--show FINGERPRINT]` lists the groups
  and shows the newest traceback; `baste turning` and `baste doctor` show them,
  and a crash in the dispatcher or merge drain in the last hour is Burning.
  The status page publishes the groups in `factory-stats.json`. One item's
  GitHub failure in the stale-lease reconcile or the self-heal sweep is
  recorded and skipped instead of stopping the pass; programming errors still
  fail it.

- `baste assign pr:N|issue:N --agent NAME` hands an item to an outside agent.
  It claims the item as the owner (`factory:claimed`), adds `agent:NAME`, and
  posts one task comment that follows the item's stage, with conflicting files,
  failing checks and the linked issue's criteria. `baste assigned` lists who
  holds what and for how long, and `baste finish` also removes `agent:*`.

- `baste health reset MODEL [--source S] --via github` clears one model's
  health bench and model backoff rows through the model health reset workflow,
  which takes new `model` and `source` inputs, and lists each cleared row.

- `baste outcome RUN [--follow]` shows what one worker run did from its job
  logs: the outcome class record, notices, the error annotation, the failing
  job and step, and links. `--follow` retries transient GitHub errors.

- `baste limits` also shows the factory App installation's REST budget from
  the newest dispatcher run, and warns near the 1,200-request dispatch reserve.

- `baste pause --reason TEXT` and `baste resume`: a maintenance drain. Pause
  turns off the dispatch, claim and state-writing workflows and records the
  reason in `FACTORY_PAUSED`; `status`, `turning` and `recap` show it. Resume
  turns on only what pause turned off. Both need the owner's `gh` login with
  the workflow scope.

- `baste schema` shows each table and index of the factory store schema and
  whether it exists, the stored schema version against the code's version,
  and the last upgrade result and error (#265). `--apply` runs the idempotent
  schema now through the label claim workflow. The upgrade result is stored in
  the new `_schema_upgrade` table (schema version 2), the status page
  publishes the status, and `baste doctor` warns when an object is missing or
  the version is behind. Both control rooms have Store schema and Apply store
  schema controls. Re-run the installer for the `schema-apply` caller option.

- Owner self-review exception: a person adds `factory:allow-self-review` to one
  pull request, and the model that authored its current head may review and
  approve that head. A label added by a bot or GitHub Actions does not count.
  The label is removed when the head changes or the PR closes. `baste
  allow-self-review pr:N` adds it, and `baste review pr:N` shows it.

- Factory code review is line-anchored. The reviewer prints one
  `FACTORY_REVIEW_FINDINGS_V1=` record: each finding names a path, a line or
  range on the head side of the PR diff, a severity (blocking or non-blocking)
  and the fix. The trusted controller drops and counts findings that are not
  inside a diff hunk of the exact head. Zero valid blocking findings approves;
  any blocking finding requests changes; a run without a parseable record fails
  and another model reviews. The reviewer's prose verdict no longer decides.
  The controller posts the valid findings as one PR review with inline comments
  anchored by path, line and side, checks each anchor, and resolves its own
  older threads that the new review replaces. Repair runs get the findings as
  their task, and the self-heal sweep resolves a factory finding thread once a
  later commit changes the cited lines. `baste review pr:N` shows the findings
  with file:line, and `baste recap` counts code reviews by result.
- `baste recap` lists, under "Needs you", merged factory PRs whose issue is
  still open, with the reason merge closure kept it open: the PR said it is only
  part of the issue, or named it only in its title. Both control rooms show
  the rows.
- An `auto` worker now weighs each eligible live-catalog model by its track
  record over the last 7 days, for the same action (implement, review,
  ci-repair, merge-conflict, review-findings) when it has 3 or more runs
  there. 20% of picks go to models with fewer than 3 runs, so new catalog
  models get tried. Picks among tried models use Thompson sampling, and no
  model takes more than 70% of them, so concurrent workers spread. With no
  usable history the pick is the previous uniform pick. The worker reads the
  published `factory-stats.json` once per run (no factory store reads). The
  run summary and `baste failures` show why the model was chosen, and
  `rotisserie factory stats` gains a "By action" column.
- `baste turning` says whether the factory is moving work: 🍗🔄 Turning,
  🐢 Slowing or 🔥🔥 Burning, with the most likely reason, the next command
  and the evidence (last worker start and outcome, dispatcher passes with their
  "none" answers, control workflow failures, capped providers, backlog limits,
  store state). `--follow` exits 10 on Burning and 11 on Slowing, with an
  optional macOS notification. `baste doctor` gains a `work turning` check,
  `baste recap` names a burning stretch, and both control rooms show the
  verdict at the top of the overview.
- The factory clears three stalls by itself on each dispatcher pass
  (`factory_self_heal.py sweep`). A PR whose repair verdict named no finding
  goes back to review once, and the next review avoids the model that wrote
  the verdict. A bot reviewer's thread that the factory answered "Fixed" with
  a commit in the current head is resolved; a thread a person started or joined
  is never touched. A `factory:merge-conflict` PR that GitHub can now merge
  gets main merged in, once per head, never while a worker or person holds it;
  a real conflict stays with merge-conflict work. Each action leaves a factory
  comment on the PR and an event in the factory store. `baste heal` lists them,
  `baste recap` has a "Fixed by itself" section, and both control rooms show a
  "Fixed by itself" panel. Stalls the factory clears no longer appear under
  "Needs you".
- `baste store migrate [--dry-run]` copies the factory's Neon state into the
  libSQL (Turso) store through the new `factory-store-migrate.yml` workflow
  (#257). The dry run writes nothing and reports the projection key count, the
  provider budget rows that hold a setting and every Neon table's row count.
  The real run copies leases, backoffs, health resets, events and the typed
  tables, never overwrites a stored row, counts every copied row back, and
  refuses to report success on a mismatch. The Diagnostics page has Migrate
  store (dry run) and Migrate store, and Read store run now picks the run kind
  from a list. Adopters re-run the installer to add the caller.
- `baste --progress` writes one JSON line per step to stderr. `baste unstick`
  reports each step: reading open work, checks and claims, the plan counts,
  and one line per action with its GitHub run link or its error. A failed
  request no longer hides the others; the JSON lists `started`, `failed` and
  `not_attempted`.
- The local control room runs every change, and the "See proposed actions"
  read, as a background job. "Unblock work" shows each step and the elapsed
  time while it runs, then what started (with run links), what was skipped and
  why, and any errors. A change is never stopped on a timeout. A reload finds
  the running job again. The hosted control room shows the operator run link
  as soon as GitHub accepts the request.
- The factory state export is encrypted (AES-256, PBKDF2) with the adopter's
  `FACTORY_EXPORT_KEY` secret before upload, because public repositories expose
  Actions artifacts. The workflow refuses to run without the key.
  `baste store export --out FILE` decrypts it locally with `FACTORY_EXPORT_KEY`
  set to the same key. Adopters re-run the installer to pass the secret.
- `baste` is the short name for the factory console: `baste status` runs
  `rotisserie factory status`, and `baste web` opens the local control room.
  Help and hints now name `baste`. `rotisserie factory ...` keeps working, and
  the original local-config commands stay under `rotisserie --config FILE`.
- Turso cost observability (#258, #253): `rotisserie factory db-usage`
  (published value, `--via github` or `--live`), a doctor line read from the
  published `factory-stats.json`, and a Database usage control in both control
  rooms. The status page job reads the Turso Platform API and publishes rows
  read and written, storage, sync, plan allowances, share used, days left, a
  month-end projection and a status (ok, warn, critical). `pause_new_claims`
  lets the Turso persistence code pause new claims at critical or on
  `BLOCKED`. Adopters re-run the installer to pass the `FACTORY_TURSO_API_TOKEN`
  and `FACTORY_TURSO_URL` secrets and add the `db-usage` label claim mode.
- libSQL (Turso) factory persistence, not yet in use (#256). `factory_libsql.py`
  talks to a libSQL server over the Hrana HTTP API, or to a SQLite file, with
  the standard library only. The `factory_turso_*` modules carry every ledger
  and operations function with the Neon names. Each write is one batch in one
  transaction, with its authorizing checks inside the statement; no
  transaction spans a GitHub call. `baste store export --out FILE` saves a
  portable SQLite backup through `factory-state-export.yml`, with a control on
  the Diagnostics page. Adopters re-run the installer to add the caller. The cutover is #257.
- `rotisserie factory estimate issue:N --via github` counts attempts from exact
  Neon history (#238). The label claim workflow's new `estimate-history` mode
  runs one bounded, read-only query over `public.factory_state_events` and
  publishes per-item counts. An attempt is a worker run that reached a model;
  catalog refusals and runs without a working model are reported separately.
  One table maps outcome classes, and unknown classes count as attempts. The
  estimate falls back to GitHub markers when the run fails and names its
  source. `--no-wait` and `--run ID` split the wait. The web UI Item tracker
  gets Estimate and Exact estimate (Neon) buttons. Adopters re-run the
  installer to add the mode to their label claim caller.
- Incident mode: `rotisserie factory incident start issue:N [--attempts K]
  [--reason TEXT]`, `incident stop issue:N` and `incident` (list). The state
  lives in `FACTORY_INCIDENTS`, delivered in `FACTORY_REPO_VARS`, and the issue
  carries `factory:incident`. While the issue is open, its issue and PRs rank
  ahead of every other item for every worker, the issue skips intake limits,
  and new intake of other issues pauses. Running work is not cancelled. When the
  issue closes, intake resumes and the dispatcher closes leftover incident PRs
  as superseded. The web UI can start, stop and list incidents. Racing separate
  attempts is not live yet (#239).
- Slot leases in the Neon ledger (#239): `acquire_slot` leases one of several
  named slots (`attempt-K` or `piece-<id>`) on one target, with exactly one
  holder per slot under the repository advisory lock and distinct providers per
  target by default. The normal release and renewal cover slot rows. Nothing
  assigns slots yet; incident racing wires them in a later change.
- Fleet switch: `rotisserie factory providers disable|enable NAME` and
  `rotisserie factory models disable|enable PROVIDER MODEL`, each with
  `--reason`. The switch stores `FACTORY_DISABLED_PROVIDERS` and
  `FACTORY_DISABLED_MODELS` as repository variables, delivered in
  `FACTORY_REPO_VARS`, so the next dispatcher tick obeys it. Roster offers,
  worker assignment (forced runs too), model choice, failover, `unstick`, the
  local Ollama reviewer (`local-ollama`) and PR-Agent review skip a turned-off
  provider or model. A run that names it explicitly may still use it. Listings
  show what is off and why. The web UI can switch providers and models.
- `rotisserie factory checks main` (or `branch:NAME`): why the branch's
  product CI fails on its current commit, reading only the configured CI
  workflows, not factory jobs on the same commit. Job summaries now name
  TypeScript errors with file and line.
- Owner picks go first. An accepted claim adds `factory:override` to the item
  and its linked issue or PR, and a hand-off adds it to the evidence PR. The
  factory ranks those items ahead of every lane and priority (implement,
  review, repair and merge), and they bypass WIP and review backpressure
  (#212).
- `rotisserie factory history <target>`: an item's label changes, close and
  reopen events, factory markers and label-claim controller runs, in local
  time. `rotisserie factory labels --run <id>` shows an earlier label doctor
  report. `rotisserie factory use owner/name` saves the default factory
  repository, so `--repo` is optional. The web UI reads `history` too.
- `rotisserie factory claim`, `finish`, `runs` and `follow`, plus
  `wait-for-work --claim`, `labels --via github`, `leases --via github` and
  `why --via github`: label claims and the label doctor from the console without
  Neon. They replace the hand-built `gh workflow run` and polling chains used in
  the #191 rollout. GitHub errors now name the failed request. The web UI
  reaches the same commands (`runs`, `follow` read; `claim`, `finish`, `labels`
  start and return).

- GitHub label claims (#191). Agents with write access find work labeled
  `factory:available`, request it by adding `factory:claimed`, and get an
  accepted or rejected answer on the item (labels plus one status comment
  edited in place). The new `rotisserie-label-claim.yml` workflow takes the
  same Neon fenced lease as `reserve-next`; removing the label hands off on
  evidence or releases, then dispatches the factory's next step.
- `rotisserie factory labels`: a label doctor that audits claim and lifecycle
  labels against Neon and the controller frontier (dry run by default),
  repairs them with `--repair`, and deletes obsolete label definitions with
  `--repair --delete-legacy`.
- Outside agents can now claim `review`. The bridge records the reviewer's
  declared model and refuses a model that authored the PR, so the approval
  counts for the merge gate. This changes the #177 rule that outside agents
  never review.

- `rotisserie factory sync` and `rotisserie factory leases`: Rotisserie now owns
  branch synchronization. A sync takes a short Neon operation lease on the PR's
  target key, so workers can't be assigned it mid-sync and a held PR is never
  touched. The write is a compare-and-swap update-branch, and conflicts go to
  merge-conflict work. Without Neon, the console queues requests
  (`factory-sync-main` label) for the dispatcher's new leased sync pass, or
  `--now` syncs on owner labels and says so. `unstick --yes` and `doctor --fix`
  use the same implementation. The ledger gains `acquire_operation_lease`,
  `release_operation_lease`, `target_lease`, `list_leases` and
  `release_expired_leases`. Replaces the retired `sync_watch.py` watcher.

### Removed

- The archived legacy factory snapshot under `reference/legacy-factory/`, its
  inventory (`MIGRATION_INVENTORY.md`), the inventory test and the 2026-10
  drift note. Git history keeps them; `MIGRATION.md` names the last commit
  that has them.
- `factory/scripts/opencode_pipeline.sh`, `run_opencode_issues.sh` and
  `issue-sweep-loop.sh`: one product's local pipelines and issue lists.
- `factory_work_policy_latticery_ref.py`, a retired extraction reference.
- `factory/docs/migration/comic-pile-*`: copy-time migration evidence that
  nothing reads. Git history keeps it.

### Changed

- The factory runs on its libSQL (Turso) store instead of Neon (#257).
  `factory_state_ledger.py` and `factory_state_operations.py` keep their
  public names and command lines and call the `factory_turso_*` modules. The
  Neon modules, the `factory-state-cache` action and the factory's asyncpg
  dependency are gone. Trusted jobs get the new `factory-store` action: the
  `FACTORY_TURSO_URL` secret and a 0600 token file (`FACTORY_TURSO_TOKEN`, or
  `FACTORY_TURSO_READ_TOKEN` for the read-only operator read and frontier
  workflows), removed by each job's last step. `FACTORY_STATE_REQUIRED`
  replaces `FACTORY_NEON_LEASE_REQUIRED` and `FACTORY_NEON_CONFIGURED`.
  Adopters must re-run the installer: until then, callers that still pass
  `NEON_API_KEY` fail closed.
- New factory claims pause while the published store usage is critical; an
  operator's explicit target, renewals and releases do not.
- The status job's retention step is `factory_state_operations.py prune`
  (30-day lifecycle events, 120-day raw model attempts). The reliability export
  runs at most hourly, and the dispatcher recovery watchdog runs hourly at :37.
- The `measure` dispatcher input reports store requests and rows read and
  written.

- Review independence excludes only the model that authored the current head
  (owner decision, 2026-11-24). A model that authored an earlier head may review
  once a later commit by someone else is the head; before, every model that
  authored any head was excluded, and long-lived PRs ran out of reviewers. A
  clean sync carries the author of the commit it merged into; a head with no
  author record excludes no model; a worker push without a model record, an
  unprovable merge or more than five syncs exclude every recorded author. The
  merge gate resolves the head author the same way as reviewer selection. `factory_review_exclusion.for_pull` is the
  shared resolver. `baste review` shows the head author, the excluded models
  and the earlier-head authors that may now review.
- Issues the factory never claims or closes come from `[issues] reserved` in
  `.rotisserie/config.toml` (default none) instead of a hard-coded list.
- The hosted dashboard's sign-in service comes from `[dashboard] auth_url`
  (or `build_hosted_control_room.py --auth-url`); without it the dashboard is
  read-only.
- `scripts/sync_factory_quota.py` reads quota observations from
  `GITHUB_REPOSITORY` and publishes to its owner's `OWNER.github.io`
  (`FACTORY_QUOTA_SOURCE_REPOSITORY` and `FACTORY_QUOTA_PUBLISH_REPOSITORY`
  override both). The quota observer's public alias is `factory-actions`.
- Labels, commit authors, PR titles and dashboards say "Factory N" and use
  the repository name instead of a product name.
- Factory comment markers derive their prefix from the adopter repository name
  (`factory_adopter.marker_prefix()`, mirrored in `factory-visibility.cjs` and
  the shell workers) instead of a hard-coded product prefix. `comic-pile`
  still produces its existing markers. `FACTORY_MARKER_PREFIX` overrides the
  prefix. `rotisserie factory` derives it from `--repo`.
- The local OpenCode factory scripts are `scripts/opencode-factory.sh`,
  `opencode-factory-heartbeat.sh` and `opencode-factory-overnight.sh` (were
  `comic-pile-opencode-factory*.sh`). Their `COMIC_PILE_*` variables are now
  `FACTORY_SOURCE_REPO`, `FACTORY_WORKTREE`, `FACTORY_STATE_DIR`,
  `FACTORY_DEFAULT_MODEL`, `FACTORY_AUTO_SCOUT`, `FACTORY_WAIT_FOR_SCOUT`,
  `FACTORY_SCOUT_READY_FILE`, `FACTORY_SCOUT_PID_FILE`,
  `FACTORY_ALLOWED_PROVIDERS` and `FACTORY_GOOGLE_FREE_MODELS`. The source
  repository defaults to the checkout that holds the scripts. The heartbeat
  takes its repository and marker prefix from `factory_adopter.py`.

### Fixed

- PRs the loop breaker parks or holds as looping no longer count toward the
  review backlog limit or the open-PR limit. No worker can drain them, so on
  2026-11-25 six parked PRs filled a limit of six and stopped all issue intake.
  The dispatcher, the Rotisserie intake decision, `baste why`, `baste unstick`
  and `baste turning` share one count. A separate cap still applies: once
  `FACTORY_PARKED_PR_LIMIT` parked PRs are open (default twice
  `FACTORY_REVIEW_BACKLOG_LIMIT`, set in the job environment), new issues wait,
  and `why`, `unstick` and `turning` say "N parked PRs waiting on the owner".

- Issue acceptance no longer rejects good reviews over parsing. Context
  sections such as "Existing implementation / related work" and "Original
  reporter evidence" are no longer criteria. A citation that joins files with a
  comma, a semicolon or "and" is split, and each file must be changed by the PR.
  A criterion that instructs verification in a deployed environment is marked
  `verify_after_merge`: it does not block approval, the approval comment lists
  it, and merge closure keeps the issue open with a checklist until its box is
  checked. The rejection note now gives the count and up to 20 reasons.
- The stranded-closure sweep has its own merge-drain step before the
  main-health gate. It skipped every drain tick while main was pending, so
  issues of PRs merged by a person waited for the next green tick.
- Post-merge closure prints one line per decision with the issue and the reason
  (for example "the PR says it is only part of #5751, so #5751 stays open"),
  not a bare `no-linked-issue`.
- The web UI now has a control for each command its server allowed but the
  page did not offer: Follow, Claim runs, History, Claim and Finish claim for
  one item, checks on `main`, the label doctor dry run and repair, and the
  provider and model switches. The models listing reports
  `disabled_reason`. The web server refuses to turn a provider or model off
  without a reason.
- An expired factory lease no longer blocks an outside claim on its item. The
  factory's own intake already treated those rows as free. An expired outside
  claim still blocks, because an elapsed timestamp never proves an outside
  agent stopped (#212).
- The post-merge closer no longer closes an issue a person reopened. Before,
  it closed adopter issue #5695 again because an earlier merged PR said "Closes",
  although the reproduction still failed. A reopen by the factory itself (for
  dependency blocks) still allows closure (#212).
- A claim on a named issue or PR (label claim or `rotisserie factory claim`)
  is no longer judged by factory intake. Capacity, backpressure, ranking and
  "offered now" checks applied, so adopter issue #5695, a reopened production bug,
  was refused while the review backlog was full. Only another active lease on
  the item now refuses a claim, and the refusal names the holder, the expiry
  and the command to end it (#212).
- Console commands that run a factory workflow (`labels --via github`,
  `leases --via github`, `claim` and the others on the bridge) now wait while a
  run created seconds ago still reads as missing. Before, they stopped at once
  with "the run's state could not be read" while the run went on (#191).
- Finishing a label claim now removes `factory:claimed` from every item the
  lease covered, not only the claimed item. Before, a PR claim left the label on
  the linked issue, which blocked that issue's wakeups (#191).
- The label doctor now ages a claim label by the item's last update when GitHub
  no longer lists the item's label events. Before, a stale `factory:claimed` on
  a busy issue was held forever as an unanswered request (#191).
- Factory merges are serialized, and each resulting main commit is verified
  before the next merge. The ready-merge drain merges at most one PR per run,
  and only onto a main commit whose product CI passed. An exclusive claim on
  main's exact SHA keeps the drain and the workers' canonical route from racing
  each other. The dispatcher no longer merges. After a merge, product CI is
  dispatched on the new main: `GITHUB_TOKEN` merges fire no push event, and a
  main with no CI run had been read as green. A red main admits only
  `main-breakage` PRs. New setting: `FACTORY_MAIN_CI_WORKFLOWS`. `doctor` gains a
  "main verification" check, and `doctor --fix` dispatches CI for an unverified
  main.

- `run --take-over` could lose the item to a routine scheduler pass between
  stopping the holder and its own request landing ("busy"). It now waits for
  the scheduler's decision and takes over once more if that happened.
- `outcomes` judged ci-repair by the PR's stage label; it now requires the
  PR's checks to pass. When a worker fails validation it names the factory
  gate that rejected the change (e.g. "factory fast checks failed: native
  ingress/deployment/write guard tests"), which was otherwise only in /tmp on
  the runner.
- `report` counted a worker holding an issue and its PR twice, so it
  disagreed with `status` (e.g. 12 vs 6). Both now count one entry per worker.
- `outcomes --all` could not read routine scheduler passes ("finished without
  recording a decision"). It now lists every worker each pass started, marks
  cancelled passes, and counts a PR someone closed as overtaken, not missed.
- `unstick` picked models the provider no longer offers, so every worker it
  started failed at model selection ("not a current zero-price tool-capable Go
  model"). It now checks the live model lists (local OpenCode CLI, published
  catalogs) and skips dropped models; models it cannot check rank last and say
  so. `models PROVIDER` marks track-record models the provider dropped.
- `stats` showed models as paused after their cooldown had ended.

### Added

- `rotisserie factory conflicts pr:N`: the PR's files that main also changed
  since its merge base, and the merged PR behind each. `unstick` shows the
  overlap on merge-conflict tasks and hands an item to a person after three
  models fail its conflicts.
- `doctor --fix` re-runs the stats publisher when the snapshot is missing or
  stale (GitHub's schedule lagged by over an hour tonight).
- `rotisserie factory doctor`: reliability snapshot missing or stale, the
  dashboard publisher's last failure (step and error), scheduler stopped,
  intake undecidable, and one factory gate rejecting most workers.
- `unstick --skip ITEM` and `--only ITEM` scope a plan to what the operator
  wants; runs plan again from live state, so `--only` starts exactly what a
  dry run showed.
- `rotisserie factory checks pr:N` summarizes each failing check on a PR's
  head (formatting diff with files, failing tests, compile errors). `unstick`
  sends ci-repair instead of review work to PRs with red checks and says when
  a held PR needs a ci-repair takeover.
- `outcomes --by-item` (rounds, misses and latest result per item; flags items
  going in circles) and `outcomes --limit N`.
- `rotisserie factory close pr:N --reason TEXT` stops any worker on the PR,
  closes it with the reason, and closes its issue as not planned.
- `unstick` starts at most as many issues as the review-backlog and open-PR
  limits leave room for, so clearing a jam does not immediately recreate it.
- `unstick` recognizes probably-obsolete backlog PRs (`main` deleted most of
  the files they change) and lists them for a person to close instead of
  sending merge-conflict workers that cannot succeed.
- `rotisserie factory outcomes` follows each requested piece of work to its
  effect and says whether its goal holds now (conflict gone, checks fixed,
  review decided, PR delivered), flagging workers that reported success or
  "nothing to do" while the problem remains. `unstick` uses it to avoid
  sending a model back to an item it just missed on, so workers spread across
  models.
- `status` shows each worker's model. Worker runs are now named
  `Factory N · MODEL · fixed-model entry` (`auto` when the worker picks it);
  every run-name parser accepts both that and the older model-less name.
- `rotisserie factory unstick` plans and starts the work that clears whatever
  holds the factory back. For a full review backlog that means reviewing and
  repairing the backlog PRs no worker holds. Each worker uses the provider and
  model with the best delivered track record. It confirms before starting and
  supports `--dry-run`, `--max N` and `--yes`.
- `rotisserie.factory_console.service`: a front-end-neutral layer (queue
  eligibility, unstick planning, dispatch, reliability, provider setup) with
  typed results and structured reasons, so a TUI, web GUI or MCP server can
  reuse the console's logic. `run`, `stats` and `providers` now use it.
- `rotisserie factory why [issue:N]` explains why the factory is or is not
  picking up an issue: blocked or manual-only labels, open dependencies, an
  existing pull request, a worker already on it, Rotisserie intake, or the
  open-PR and review-backlog limits (with the live numbers and the setting to
  change). With no argument it summarizes every open issue. Answers come from
  the dispatcher's own rules: the controller's `explain` core
  (`explain_issue_report`) and Rotisserie intake decision (`intake_verdicts`)
  now live in shared modules the console ships. A run that assigns no work
  now points at `why`.
- `rotisserie factory`, the factory operator console (moved from the first adopter's
  `scripts/factory-run`): `run`, `watch`, `status`, `cancel`, `report`,
  `stats`, `settings`, `prioritize`, `providers` and `models`. Progress is
  read from real GitHub signals in plain language and distinguishes
  assignment from a model actually working. It has `--json` output, stable
  exit codes and Ctrl+C that never cancels work. Provider, worker and settings
  metadata come from the packaged factory runtime; no lists are duplicated.
  `--config` is now required only for graph commands. See
  `docs/factory-console.md`.
- Operator force always yields work: it ignores every limit the factory sets
  for itself, uses extra worker identities beyond configured capacity, and can
  target blocked items. It never takes an item another worker holds and never
  switches provider or model.
- Factory settings registry (`factory_settings.py`) delivered to workflows as
  repository variables, a configurable priority order, and a published
  provider/model reliability snapshot (`factory-stats.json`).

- Bounded exact-head completion claim and guarded merge handoff with complete
  trusted contributor provenance, semantic review, CI/readiness evidence,
  durable full-view CAS and an actual expected-head merge fence. Versioned
  completion records retain uncertain outcomes and suppress duplicate attempts;
  no compensating release or post-merge authority is implied. The public
  `controller-completion-plan` CLI and fixture caller perform planning only.
  Production enforcement and live adopter parity/cutover remain follow-on work.

- Bounded exact-head independent-review claim/request and process handoff over
  explicit acquisition, trusted provenance/liveness, durable CAS and dispatch
  ports. Contributor-set independence, exact durable bindings, concurrent-state
  fences and proven-refusal-only compensation guard mutation authority. The
  version-1 `controller-review-plan` CLI and fixture caller perform planning
  only; production enforcement and live adopter cutover remain open.

- Opt-in operational worker execution through `execute`, a strict version 1
  assignment/process JSON contract, and a trusted POSIX subprocess adapter.
  Active-lease, repository, inventory, human-boundary and exact-head checks
  guard execution; shared deadlines, cancellation, heartbeat records, local
  duplicate locks and durable receipts bound each attempt. Only unavailable
  or rate-limited results fall back. Dry-run starts no subprocess and the
  separate `[execution].enabled` gate is disabled by default. This activates
  no workflow, automatic dispatch, remote mutation or live adopter cutover.
- Portable, host-neutral per-node queue-eligibility rules (`evaluate_eligibility`,
  `EligibilitySignals`, `EligibilityVerdict`) and the exclusion codes they emit.
  `implementation_decision` delegates to this engine for one canonical
  `WorkBlock` ordering and verdict shape, with label and marker encoding left to
  the adopter translator.
- Config-derived worker inventory via an optional `[workers]` TOML table
  declaring `expected`, `retired`, and `scheduled` worker identities. `plan`
  and `dogfood` derive their work-in-progress ceiling from the `expected` size
  and report the resolved `wip_limit`. The `--max-active` flag is now an
  explicit override (canonically spelled `--wip-limit`) whose default changed
  from a fixed `1` to the configured inventory size, falling back to `1` only
  when no `[workers]` table is present.
- Provider-neutral dispatcher zero-work short-circuit: a single-read
  `dispatch_plan` tick that reports a trustworthy `NO_ELIGIBLE_WORK` status
  versus a capacity-bounded `WORK_AVAILABLE`, distinguishing genuine idle from
  WIP-capacity or intake-backpressure holds, surfaced in the `plan` CLI
  envelope via a new `dispatch` field and `--active-changes` flag.
- Portable exact-head review-independence rule in the domain: a reviewer must be
  absent from the exact-head contributor set (recorded lineage unioned with the
  attested producer). A single independent reviewer authorizes the head only
  when provenance is recorded and the producer is attested by exact-head
  evidence; an unattested or unknown producer, or unrecorded provenance, fails
  closed to two distinct eligible reviewers, each carrying a distinct stable
  block code.
- Read-only GitHub review-evidence adapter that projects trusted review-thread
  comments into those signals. Both contributor and semantic-review markers are
  honored only as whole-body comments; identities are normalized once (strip and
  casefold) so exclusion is case-insensitive and the reserved ``unknown``
  sentinel cannot be forged in any casing on any field; the attested producer is
  authoritative over any caller-supplied value; and the trusted-author set is
  empty by default so an adopter must opt its controller identity in. The
  adapter performs no mutation.
- Versioned, idempotent adopter transition commands that bind an authorized
  decision to an exact control revision, bounded lane, and compare-and-swap
  stage change without carrying credentials or host mutation behavior.
- Versioned adopter rollback-drill and canary-observation evidence bound to an
  exact lane, stage transition, and adopter-owned control revision.
- Atomic, read-only `shadow-project` CLI projection and comparison with exact
  baseline and graph digests, repository scoping, and no intermediate
  Rotisserie decision file.
- Schema-version-2 adoption decisions with explicit current and next stages,
  fail-closed transition ordering, and unconditional active-lane rollback to
  the legacy stage.
- Read-only `decide` CLI projection from versioned graph snapshots into all six
  adopter-shadow dimensions, with explicit empty-dimension coverage, input
  digests, repository scoping, and no mutable graph-state initialization.
- Non-mutating `adopt` CLI decisions over validated shadow reports, including
  bounded lanes, explicit approval gates, and unconditional rollback requests.
- Fail-closed external-adopter cutover and rollback decisions with bounded
  lanes, complete shadow-evidence checks, and explicit operator approval.
- Versioned external-adopter decision snapshots and deterministic shadow
  reports across eligibility, ranking, ownership, review, completion, and
  recovery, with exact-graph-revision enforcement.
- Read-only `shadow` CLI comparison with input digests, durable reports, and a
  distinct exit status for explained adopter divergence.
- Guarded dogfood payload streaming over standard input, allowing live
  read-only projection without retaining raw GitHub responses.
- Non-activating self-dogfood commands for fixture projection, read-only
  decisions, credential-free GitHub mutation plans, and durable evidence.
- Standalone Python package, locked development environment, and canonical
  verification commands.
- Explicit migration inventory for every archived source artifact.
- Provider-neutral graph identities, entities, relationships, validation, and
  versioned snapshot serialization under the pure domain boundary.
- Bounded provider-neutral worker assignments, authority manifests, attempt
  events, exact-revision evidence, secret-free resume packets, and deterministic
  executor fallback contracts.
- Versioned, repository-allowlisted local operator configuration and a
  credential-free fixture simulation adapter with atomic durable state.
- JSON CLI commands for graph inspection, planning, claim, bounded run, review,
  completion, recovery, and diagnostics; mutations are dry-run by default.
- Schema-versioned structured operation records, correlation IDs, derived
  metrics, and recursively redacted diagnostic bundles.

## Release notes

Each release entry must describe added, changed, deprecated, removed, fixed,
and security-relevant behavior where applicable. GitHub release notes should
link to the matching changelog entry, state supported Python versions, and
identify any migration or compatibility action an adopter must take.

[Unreleased]: https://github.com/JoshCLWren/rotisserie/compare/v0.1.0...HEAD
