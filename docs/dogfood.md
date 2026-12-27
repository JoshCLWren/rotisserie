# Guarded self-dogfood

Rotisserie exposes the first three self-dogfood stages without enabling remote
mutation or autonomous execution. The input is an explicitly acquired GitHub
projection payload in the adapter shape documented by
`tests/fixtures/github/graph.json`.

The command never fetches GitHub data. Operators acquire the payload through a
separately reviewed read-only process, then identify its provenance outside
Rotisserie. Rotisserie validates the configured repository against the payload,
projects the graph, makes deterministic scheduling decisions, and records the
payload SHA-256 in its local operation journal.

Acquisition must classify which host records are work nodes and provide only
explicit dependency edges. Do not infer executable work or dependencies from
tracking issues, discussions, or casual issue mentions.

Pass `--payload -` to read a payload from standard input. A reviewed
read-only command can stream host data to the projector without a local copy.
Check that the acquisition command does not save the raw response. The digest in the operation record remains the durable
provenance link.

## Stages

Run each stage with a configuration whose repository and allowlist match the
payload:

```bash
uv run rotisserie --config dogfood.toml dogfood \
  --stage fixture --payload graph.json --at 0

uv run rotisserie --config dogfood.toml dogfood \
  --stage read-only --payload live-graph.json --at 0

acquire-live-graph-read-only | uv run rotisserie --config dogfood.toml dogfood \
  --stage read-only --payload - --at 0

uv run rotisserie --config dogfood.toml dogfood \
  --stage dry-run --payload live-graph.json --at 0 \
  --target issue:9 --label rotisserie:canary --state open
```

Use `change:NUMBER` plus `--expected-head` when you plan a pull-request
mutation. Targets are exact and repository-scoped. Labels form the complete
planned label set rather than an incremental add/remove request.

Every result states `remote_mutation: false` and
`activation_approved: false`. Records are appended to
`local.state_directory/operations.jsonl`. These commands create no graph
state file. Dry-run mode constructs the normal GitHub mutation adapter with
credential and transport access forbidden, making accidental inspection or
write attempts fail immediately.

## Historical merge canary for issue #9

Issue #9 is closed. These steps describe the canary approved on 2026-09-27.
They do not authorize a new run. The
`canary-merge.yml` workflow is manual-only and can merge only a same-repository
pull request from `rotisserie/canary-9` into `main` that closes issue #9. The canary required
`ROTISSERIE_CANARY_ENABLED=true` and a dispatch from `main` with the
pull-request number and exact 40-character head SHA.

The workflow rejects forks, moved heads, drafts, other repositories, branches,
base branches, and issue targets. It requires successful required checks and
controller-persisted semantic review evidence from a worker identity distinct
from the producer and attached to the current commit. It then re-reads the head and
uses GitHub's expected-head merge guard. GitHub auto-merge is not enabled. The
workflow token is exposed only to the trusted merge adapter. No worker or
pull-request code runs with it.

The canary plan called for branch protection to require Python 3.14 CI and
resolved conversations. On 2026-12-24, GitHub reported no protection on
`main` and no repository rulesets. Do not rely on branch protection for
either check. The adapter requires the complete
successful CI set and refuses GitHub command failures as explicit canary
errors.

Formal GitHub `APPROVED` state is not required: the single authenticated
operator account cannot approve its own pull request. This follows the factory
contract of the first user repository. There, producer/reviewer separation is
a worker-identity boundary. A current-commit semantic-review marker records it.
It is not a second GitHub account.

Rollback is immediate: set `ROTISSERIE_CANARY_ENABLED` to any value other than
`true`, or disable `canary-merge.yml`. The plan called for cancellation and stale-head
drills before issue #9 closed. Schedules remain prohibited until a
separate approval.

## Pinned local reconciliation prerequisite (not activated)

Part of #682 and #233.

A trusted local operator can inspect a plan for one PR at a specified commit.
Use a clean checkout at an independently verified runtime revision.
Select and verify the recovery revision independently.

This command is not a service, scheduler, or auto-merge trigger.
It does not install or activate anything.

Both revisions must have green product CI in the configured repository.
The runtime must be current main.
The recovery revision must be in its history.

From the trusted checkout (with the normal factory runtime dependencies):

```bash
python3 factory/install/self_host_reconcile.py \
  --repo OWNER/REPO --runtime-pin FULL_RUNTIME_SHA \
  --recovery-pin FULL_PRIOR_SHA --pr NUMBER --head FULL_PR_HEAD
```

The default only prints the verified plan.
Get explicit owner approval of the self-host operating boundary before execution.
Only a trusted operator may use `--execute`.
Use the existing authorized controller credentials and store configuration.

The controller obtains exact operation leases for the PR and linked issue.
It verifies their ownership and remaining lifetime before each GitHub write attempt.
It calls the ordinary reconciliation authority once.
A foreign or unreadable lease holds closed.
It releases only its own claims.

This prerequisite does not merge a PR or authorize a new trigger.
Native approval and independent source review remain required.
Current green PR CI remains required.

Use the existing pinned merge workflow and serialized main checks.
Keep the existing recovery boundary.
A separate approved self-host activation is still outstanding.
