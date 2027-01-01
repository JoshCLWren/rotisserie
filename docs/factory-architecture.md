# Factory architecture and operations

**Snapshot: December 30, 2026.** This guide describes Rotisserie's reusable runtime, using Comic Pile as an example adopter. An installation can select different callers, configuration, hosts and providers. This is not a new policy or a claim that every workflow is enabled.

## The short explanation

The factory coordinates multiple replaceable AI workers over a shared GitHub backlog. GitHub is the system of record for issues, pull requests, commits, reviews and check results. Rotisserie is the reusable controller and policy layer. A durable libSQL/Turso factory store arbitrates claims, worker outcomes, backoffs and other coordination state. Baste is the operator console, not another scheduler or model. The webhook-driven board assigns jobs to outside agents without requiring each agent to poll the GitHub API or launch a discovery workflow.

Comic Pile is the first adopter. Rotisserie itself has a separate backlog: only its read-only CI and guarded manual issue-9 canary are active, as enforced by [AGENTS.md](../AGENTS.md). The reusable factory workflows run through thin callers in adopter repositories, not autonomously in Rotisserie itself.

## Architecture

```mermaid
flowchart TD
    O[Operator: priorities and decisions] --> GH[GitHub issues and PRs]
    O --> B[Baste CLI or control room]
    GH -->|signed webhooks| W[External job board]
    E[External agent] -->|git push: next agent-name| GH
    W -->|rank and lease| S[(Factory store: libSQL / Turso)]
    E -->|read assigned job| W
    B -->|read or authorized command| C[Rotisserie controller]
    GH -->|events / scheduled watchdog| C
    C -->|read live issue, PR and CI facts| GH
    C -->|atomic claim / release| S
    C -->|dispatch assignment| A[GitHub Actions worker]
    L[Local agent / worktree] -->|authorized claim or board assignment| C
    L -->|push commits / PR| GH
    E -->|push / PR / review evidence| GH
    A -->|execute provider/model| P[AI provider]
    A -->|push / outcome / handoff| GH
    GH --> CI[Required CI]
    CI --> M[Merge eligibility]
    GH --> R[Review and approval evidence]
    R --> M
    M -->|Ready drain or native auto-merge| GH
    M --> D[Adopter production deployment]
    D --> V[Production verification / issue closure]
```

### Who owns what?

| Component | Responsibility | Location |
|---|---|---|
| GitHub | Backlog, source, PRs, labels, reviews, check results, branches and webhooks | GitHub |
| Rotisserie | Reusable work policy, candidate ranking, lease/controller logic, execution and reconciliation workflows | Source in rotisserie; runtime via adopter workflows and operator installation |
| Turso/libSQL | Trusted claim ledger, factory event/outcome state, capacity, expiry and retry information | Remote factory database |
| Baste | Human-facing CLI to inspect, assign, cancel, diagnose and launch work | Local executable; operations may invoke Actions |
| Board | Webhook-fed job selection for outside agents, per-agent job pages, one-hour assignments | Docker service on configured host; not a GitHub Actions runner |
| GitHub Actions | Trusted dispatch, remote workers, CI, review bridge, reconciliation, merge and deployment operations | GitHub-hosted where configured |
| Local workers | Real edits and focused verification in isolated checkouts, local agent CLIs and independent review | Operator's machine or another authorized local host |
| External agents | Coding/review/repair from independent tools, through accepted claims | Their own environments |
| Model providers | Inference for a worker's selected provider/model | Provider infrastructure |
| Adopter | Product-specific code, CI, deployment, engineering policy and configuration | Its repository and chosen hosting |

The public hosted dashboard is not the same as the board. It serves sanitized snapshots on GitHub Pages. Signed-in operator reads/writes invoke dedicated workflows through the configured authenticated service. The local `rotisserie web` UI runs on loopback, reuses Baste and the existing gh login and does not create another scheduler.

## Job board: the outside-agent path

The [board instructions](../factory/board/README.md) describe a deliberately small protocol:

1. The service loads the issue/PR inventory once and receives GitHub webhooks for changes.
2. An authorized agent makes a push to the dedicated `board` branch with commit message `next <agent-name>`.
3. The webhook updates the board and the agent reads its assignment at the per-agent path, such as `/dot-1`.
4. The assignment holds the job for one hour. Sending `next dot-1` again while assigned extends the lease by another hour.
5. The board sees delivery evidence through push, pull request or review events and releases when the assigned action finishes. `stuck dot-1: reason` returns the job to the list. An expired job returns to the list as well.
6. The agent must obey the assigned action and review/implementation boundary; no independently selected job based only on an arbitrary GitHub label.

The board does not call GitHub to refresh itself. Git pushes do not spend REST API requests, and the branch is intended to trigger neither CI nor Vercel builds. The branch must be configured accordingly. Opening a job page does not send additional work requests; it applies recorded webhooks. The board uses the shared factory store, not a second claim database. Configure it using the [board setup instructions](../factory/board/README.md). Model workers should never receive direct factory-store credentials.

A connector review uses a precise assignment receipt: the owner's authorized connector submits an unedited PR comment with the exact 40-character assigned head, truthful Model: identifier and final Verdict: approve. The trusted controller checks the signed created event, exact active review claim, live comment, independence, review history and CI. Native GitHub approval is still required on the formal merge path. The declaration itself is not cryptographic proof of model execution.

The board's Needs column is advisory: it derives tool requirements from changed files (PRs) or recognized paths named in issues using configured job_needs checks. Unknown does not mean any tool can do it.

## Claims: one next action, not ownership of the entire issue

Selecting a candidate is not permission to start. The factory store owns live reservations, while labels are visible projections and requests. One action should have one active owner; a claim on a linked issue and its canonical PR counts as one unit. Claims expire, renew, clear or hand off, allowing a different worker to continue the same branch.

```mermaid
flowchart TD
  I[Open issue or existing PR] --> Q{Eligible now?}
  Q -->|No| H[Held: dependency, manual-only, capacity, active lease or other gate]
  Q -->|Yes| T[Rank action and offer it]
  T --> C{Trusted reservation accepted?}
  C -->|No| Q
  C -->|Yes| W[Worker performs only its assigned action]
  W -->|Failure / stuck / expiry| X[Release or recover lease; keep evidence]
  X --> Q
  W -->|Implementation or repair| PR[Open non-draft PR or push existing head]
  PR --> E[Hand off claim and retain provenance]
  E --> CH[CI / independent source review]
  CH -->|Pending| P[Wait without burning a worker]
  P --> CH
  CH -->|Red / conflicts / findings| Q
  CH -->|All required gates satisfied| R[Ready for merge drain]
  R -->|State changed| Q
  R -->|Still eligible| M[Merge and verify deployment / acceptance]
```

### Three claim interfaces (where installed)

- **Board:** git push command above, then inspect the per-agent assignment and live lease.
- **GitHub-only interface:** add your unique agent:NAME label where permitted. This requests a claim; wait for the controller's Accepted comment and check the lease. Never edit another agent's claim or controller-owned stage labels. Remove your own label at completion and verify lease release. The trusted external claim workflow also supports explicit reservation, renew, release and handoff.
- **Trusted local CLI:** `baste next --json` is a short-lived ranked observation; `baste reserve-next --client NAME --json` must return status reserved and claim_id. Renew/release using the UUID. Handoff uses the trusted GitHub bridge to validate delivery and record provenance. No database access is needed by an ordinary outside agent.

The operator can use `baste assign issue:N --agent NAME --kind implement`, or `baste assign pr:N --agent NAME`. The controller accepts or refuses the request. `baste finish pr:N` ends the outside hold. Force is an operator override of pacing, not permission to steal work, bypass human/manual-only gates, or fabricate review.

The documented local claim TTL is 60 minutes without recorded activity, and a numbered claim without a live workflow has a 15-minute TTL. The board has its own one-hour assignment period. Clear claims promptly rather than relying on expiry.

### Work selection

Prioritize urgent/main-breakage recovery and user-reported bugs, necessary completion work on product PRs (conflict, failed CI, actionable findings), reproducible product bugs and executable product issues, then infrastructure that genuinely advances delivery. Exclude closed, merged, manual-only, reserved, blocked, parent epic/PRD, dependency-blocked or actively claimed work. A pending CI check is not by itself a repair assignment. A ready PR is a merge action, not a coding assignment.

Capacity rules limit new implementation when review/PR backlog is saturated. The policy documents defaults of 6 implementation, 8 review, 4 findings-repair and 2 CI/conflict-repair claims, total admission ceiling 12; these are defaults, not a live reading of provisioned settings. Provider/model quotas, health, automatic pauses and per-action capability also affect selection. The live controller rechecks admission atomically when reserving.

## Label glossary

These are distinct axes. A PR can carry a factory marker, a workflow stage, an ownership label and separate priority/category labels.

| Label | Meaning |
|---|---|
| factory | Managed by the factory; not a claim by itself |
| factory:unowned | No projected next-action owner; not proof of an available lease |
| factory:1, factory:2, etc. | Numbered worker slot owns next action, not necessarily a permanent model identity |
| factory:local | Active local factory session |
| factory:claimed | Claim request or held claim; inspect controller receipt |
| agent:NAME | Outside-agent claim request/hold; accepted lease, not label alone, grants work |
| factory:building | Implementation or repair in progress |
| factory:review | Needs independent source review |
| factory:changes-requested | Actionable review findings require repair |
| factory:ci | Review/check validation stage; wait for required current-head evidence |
| factory:ready | Candidate for final merge gate, not permission to merge without rechecking |
| factory:blocked | Genuine external/human/infrastructure blocker |
| factory:merge-conflict | Derived GitHub mergeability observation, not an ownership or stage label |
| factory:approved | Review-disposition visibility only; cannot grant merge authority |
| factory:override | Operator override used by certain scheduling/retry logic; not a universal safety bypass |
| ralph-task / ralph-subtask | Executable scope or narrow child task; still subject to eligibility |
| ralph-status:pending / in-progress / in-review / validation / blocked / done | Issue-level lifecycle projection |
| ralph-priority:critical / high / medium / low, priority:P0 | Priority information |
| epic / prd / umbrella / tracking | Parent or coordination work, not automatically a coding assignment; inspect repository-specific policy |
| bug / user-reported / enhancement / documentation / backend / frontend | Product nature and routing metadata |

Stages and owner labels in each respective family are mutually exclusive. The controller reconciles state from live records, preserves real active ownership, and fixes stale projections. GitHub label updates alone cannot provide the atomic reservation that the store provides.

## Review, CI and merge

- A worker implements or repairs, provides a truthful Model: trailer and links the issue, then clears its claim at handoff. A partial implementation should use non-closing references rather than falsely closing an issue.
- Review independence is best effort against the model/provider pair that authored the PR head or last repair, not every historical contributor. Unknown authorship is accepted; record actual provenance. Do not compound earlier repairers into an exclusion list.
- Any approval form counts: a formal `APPROVED` review or an approval comment/receipt ending in `Verdict: approve` from the repository owner or configured formal reviewer. `RotisserieOven` and `JoshCLWren` may approve each other; the factory seamlessly uses the alternate reviewer account when the author account is the reviewer. Approval is PR-level and durable across later pushes, rebases, main syncs, conflict repairs, and CI repairs until an explicit later rejection. Preserve existing approval evidence; do not treat a label as approval.
- Required CI must be green before review and merge; never review red CI. Automerge as soon as the PR is approved or a reviewer's stated condition is satisfied with green CI and no unresolved blocking findings. Findings remain blocking until independently accepted; a new push does not clear them. Do not automatically trigger fresh review of an unchanged head or loop metadata/body-only repairs.
- The ready-drain path verifies current-head checks, mergeability, formal approvals, holds, main health and integration policy. Where the adopter enables the current-head race, the first green, approved PR already containing current main can win.
- The dispatcher closes an open PR whose branch has no diff against its base, with a clear comment, before capturing scheduling inventory. The branch and worktree stay; the PR leaves review, merge and assignment matching. Non-empty PRs and issues are never touched, and a PR that becomes empty after its base moves closes on the next pass.
- The native auto-merge path (`factory-auto-merge`) arms GitHub auto-merge after a trusted owner or configured-reviewer approval or approving verdict. It attempts to convert a verdict to formal GitHub approval and retains an existing auto-merge request. GitHub applies the repository's required-check and branch-protection settings. Its implementation does not revoke a prior qualifying approval on later same-repository pushes or change requests; fork PRs require native approval of the exact head. That is distinct from the ready drain's stricter reconciliation and from the independent connector-review receipt protocol.
- Both merge callers are installed in the first adopter at this snapshot. Do not assume that the ready drain's holds or main-health checks automatically govern the native GitHub merge path. Check the adopter's actual caller configuration and required checks before changing merge policy.
- The product must deploy and be verified where necessary. Closing an issue or merging code does not prove the broader owner objective works in production.

## GitHub Actions: what the workflows are for

Comic Pile calls reusable workflow implementations in Rotisserie; the product owns its own CI. The source includes the following families. A file's presence does not establish that it is currently enabled, scheduled, or in ordinary use. Compatibility paths, manual diagnostics and retired mechanisms may remain checked in.

| Workflow(s), filename without .yml | Purpose |
|---|---|
| fixed-model-factory-dispatch | Rank work, reconcile state, enforce capacity, acquire store leases and dispatch workers. Scheduled watchdog plus explicit requests; overlapping reads are safe only because the store claim is atomic. |
| fixed-model-factory-roster-successor; fixed-model-factory-dispatch-recovery | Continue roster cadence and recover missed dispatches. |
| free-model-factory-dispatch; free-model-factory-entry; free-model-factory-run (where present) | Dispatch/execute provider-model assignments; Entry records trusted outcomes and wakes roster progression. Legacy names do not mean all workers are free. |
| factory-issue-wakeup; factory-pr-review-wakeup; factory-check-projection | Respond to newly relevant issue, PR, review or check events. Check projection wakes the exact PR; live GitHub facts remain authoritative. |
| factory-issue-pr-state-reconciler | Synchronize PR/issue lifecycle labels and review feedback; route repair/promotion, recover stale metadata. |
| rotisserie-label-claim | Process label-based claim requests, release/handoff and doctor/report operations. |
| rotisserie-external-frontier | Read-only ranked external candidate snapshot; no reservation. |
| rotisserie-external-claim | Trusted reservation/renew/release/handoff bridge. |
| factory-provenance-reconcile; factory-local-review | Repair trusted author attribution or import genuine independent local review evidence. |
| factory-ready-merge-drain | Recheck authorized candidates and merge eligible work; recover main/deploy progression. |
| factory-auto-merge; auto-rebase-open-prs | Arm native GitHub auto-merge after qualifying approval; separate branch maintenance. Inspect the adopter's actual callers rather than assuming native auto-merge applies the drain's additional gates. |
| fixed-model-pr-repair-guard; factory-revocation-fence | Guard repair/worker mutations; fence revoked ownership. |
| factory-checkpoint-reconcile; factory-fork-execution; factory-fork-persistence | Recover persisted work and handle trusted/untrusted execution boundaries for fork PRs. |
| factory-incident-bot-promote | Incident-specific promotion path; not ordinary scope expansion. |
| factory-model-availability; factory-fcm-provider-health; factory-model-health-reset; fixed-model-runtime-observer | Discover and observe providers/models/runtime; selectively reset health/backoff state. |
| factory-api-quota-observation; factory-api-quota-sampler; publish-factory-api-budgets | Observe GitHub API budgets and publish diagnostics. |
| factory-state-export; factory-store-migrate | Backup/export and migrate the factory store. |
| factory-status-pages | Publish sanitized status snapshots and dashboard assets. |
| rotisserie-operator-read; rotisserie-operator | Authorized hosted console read and write operations, result artifacts. |
| local-ollama-review; pr-agent-review | Additional review integrations; not proof of current independent formal approval. |
| deepseek-free-auth-comparison; opencode-go-inference-probe | Diagnostic probes, not ordinary product-delivery lanes. |

Comic Pile-specific product workflows:

| Workflow | Purpose |
|---|---|
| ci | Required aggregate CI: scoped product checks, fast factory-only route, guard checks, frontend and image paths, Rust and migration validation when relevant; CI Summary must represent actual required results. |
| rust-roll; rust-first-head-quality | Rust validation and first-head quality support. |
| ci-baseline-refresh; file-size-lower; factory-cli-contract | Maintain CI baselines, file-size ratchet and factory CLI contract validation. |
| e2e-chromium-regression; docs | Browser regression discovery and documentation validation. |
| main-health-gate | Reports main's health for integration/deploy gates. |
| deploy-production; production-deploy-wakeup; production-deploy-recovery | Production rollout, event wakeup and recovery. |
| release-writer | Release-note automation. |
| dependabot-auto-merge; stale-branch-prune | Dependency update handling and safe branch housekeeping. |

Rotisserie's own repository also contains CI and a guarded canary merge workflow. The reusable workflow files are not automatically equivalent to active adopter callers.

## Operator quick reference: Baste

```sh
baste status                       # who is doing what
baste ready                        # eligible work
baste why issue:N                  # exact reason for eligibility or a hold
baste checks pr:N                  # check failures
baste review pr:N                  # review disposition/provenance
baste conflicts pr:N               # overlapping files
baste leases pr:N --via github     # authoritative store claim read
baste assigned                     # outside-agent holds
baste limits                       # GitHub API limits, not monthly billing minutes
baste settings                     # factory knobs
baste doctor --preflight           # operator freshness and health
baste unstick                      # preview / resolve bottleneck through supported controls
baste run PROVIDER MODEL --target issue:N   # authorized explicit assignment
baste assign issue:N --agent NAME --kind implement
baste finish issue:N
rotisserie web --repo OWNER/REPO
```

A command may submit a workflow without actually starting the worker. The console can report accepted vs model-started, and credentials, provider health or claims may prevent execution. The local service installation documents periodic updater, label repair and re-age timers; this is not evidence those timers are currently running on any particular operator's machine.

## Runner efficiency and operational limits

Runner slots, runner minutes and GitHub API quota are different resources. Ten five-minute jobs occupy ten concurrent slots and consume fifty runner minutes when billable. Serializing them changes elapsed time, not aggregate compute. Scope tests to affected components, reuse valid evidence, cancel obsolete same-PR runs, and avoid redundant builds. Do not skip required validation simply to make the queue drain faster. Public and private repositories have different GitHub-hosted runner billing rules; consult GitHub's current billing documentation.

The board reduces discovery API traffic by consuming webhooks. A board push must not start CI or a preview deployment. Worker admission and retry limits remain separate from runner concurrency.

## Historical documentation and effective policy

The archived factory was replaced by the runtime under `factory/`. Older CLI, policy and changelog passages may describe retired mechanisms or different merge behavior. Follow the current source and the specific adopter's pinned runtime, callers and configuration; do not infer live deployment merely from a source file. In particular, the former GitHub board and comment-command mechanisms have been superseded by the hosted webhook board. The label claim and trusted external claim bridge are separate documented interfaces, where installed. This guide does not establish live settings, board deployment revision or local service status.

## Source paths

- [Rotisserie README](../README.md)
- [Factory board](../factory/board/README.md)
- [Baste operator console](./factory-console.md)
- [External agent claims](./external-agent-claims.md)
- [External agents](./external-agents.md)
- [Board job needs](./board-job-needs.md)
- [Local independent review](../factory/docs/LOCAL_FACTORY_REVIEW.md)
- [Comic Pile factory policy](https://github.com/JoshCLWren/comic-pile/blob/main/docs/AUTONOMOUS_FACTORY_POLICY.md)
- [Comic Pile adopter configuration](https://github.com/JoshCLWren/comic-pile/blob/main/.rotisserie/config.toml)
- [Comic Pile workflows](https://github.com/JoshCLWren/comic-pile/tree/main/.github/workflows)
- [Reusable Rotisserie workflows](../.github/workflows)
- [GitHub Actions billing](https://docs.github.com/en/actions/concepts/billing-and-usage)
