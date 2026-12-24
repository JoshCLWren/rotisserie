---
name: crouton-factory-codex
description: Drive local factory delivery in a repository using Rotisserie through CI repair, actual OpenCode ACP independent review, merge that waits for the required checks and production acceptance in the Codex harness. Use for the repository using Rotisserie's local factory or explicit Crouton orchestration. Do not use it for generic coding.
---

# Local factory in Codex

Codex adapter for the owner's Crouton workflow at
`/home/josh/.agents/skills/crouton-factory/SKILL.md`. Preserve that original file.
Tracked source: Rotisserie `factory/.agents/skills/crouton-factory-codex/`.

## Scope and completion

Confirm this is a checkout of a repository using Rotisserie (it has `.rotisserie/config.toml`). Read repository `AGENTS.md`,
`docs/OBJECTIVE_FIRST_ENGINEERING_CONTRACT.md`, and applicable local-factory-session
and github-issue-kanban skills. Those files govern claims, verification and
current review/merge rules. Local work is exempt from remote factory PR/backlog
admitting new issues limits. Preserve claims, provider limits and all engineering required checks.

Own the authorized outcome. Follow implementation → focused verification → push →
CI/repair for the current commit → actual independent review.
Then follow merge after required checks pass → authorized deployment → real caller production proof. A PR or scheduled-fleet handoff is
progress, not ordinary completion. Do not add approval phases or infer production
or merge authority merely from this skill. Preserve human-controlled parent acceptance.

## Native Codex tools and lean coordination

- Use `functions.exec` with `tools.exec_command` for bounded shell operations and
  discover actual tools via `ALL_TOOLS`. Consult the actual Jev `consult` tool
  before consequential choices among eligible options. Advice never grants
  authority. Never send secrets, source dumps or private logs to Jev.
- Use native `collaboration.spawn_agent`, `send_message`, and `followup_task`
  directly when delegation is authorized, never invented collaboration methods
  inside `functions.exec`. Writers use separate private worktrees. Keep the
  foreground focused on decisions, claims, lane starts and concise verdicts.
- A Codex subagent is a Codex lane. Never mislabel it ACP.
  Actual OpenCode work requires `opencode acp`, initialize, session creation,
  exact model selection, prompt submission and a captured actual response.
- Keep slow workers and CI independent. Poll checkpoints and CI on the current commit
  snapshots while authorized work continues. Do not restart a slow live session
  or promise continuation without a real live process/session handle.
- **Never read full ACP logs or transcripts.** Read only checkpoints,
  session/model-selection metadata and concise final reports/verdicts. Have a
  worker summarize a specific failure when needed. Never publish raw logs/source.

## Actual local independent review

Do not wait for scheduled reviewers when an eligible actual local reviewer can
run. Use [the bundled review path](references/review.md) for the launcher, sanitized
context preparation and manual ownership/proof record. Discover a live eligible
model from ACP session metadata. Do not pin a named model in skill instructions.

The launcher automatically prefers the current eligible model, then an advertised
free OpenCode model, then an advertised free OpenRouter model under factory policy.
For an explicit user-selected `--model`, require model advertisement and authorization. Never
silently replace it. Missing eligible models or unconfirmed selection is unavailable
review, not approval.

The installed skill includes `scripts/local-factory-acp-review.mjs`. Use its
absolute installed path from any repository using Rotisserie checkout. This works before the
repository wrapper is merged. No dependency on files in the implementation branch.

Before launch, re-read PR head, every contributor to the current commit, live issue/PR labels,
review threads and CI. Preserve another live owner. Atomically set the complete
truthful label sets to `factory:review` + `factory:local` only while actual local
independent review runs. Record coordinator identity, independent reviewer/model,
confirmed ACP session, head, timestamp and private evidence path. Never invent a
numbered factory, trusted controller marker or native approval. Clear ownership
to `factory:unowned` when the session ends.

Use two eligible independent lanes for Crouton: live-model ACP plus separate Codex
review. Neither reviewer can be an author of that head. Give compact current-commit,
scope, issue/review/CI evidence and read-only prompts. Do not run tests or make mutations in
review lanes. Any repair changes the head and invalidates prior CI/review.

Only actual normal completion, confirmed model and a captured final report with
`FACTORY_GATE_READY` establish a passing lane. Inspect actionable findings. A
marker never overrides them. Timeout, missing context/report, permission failure,
process exit or moved head is blocked/unavailable. Synthetic protocol tests do
not count as model review. Preserve canonical controller/native approval required checks.

## Finish delivery

Repair CI and review findings through scoped local required checks, push, and reverify the
new head. Merge only under standing factory/user authorization. CI on the current commit, independent review, feedback, ownership, conflict and objective
required checks must pass first. Pin the expected head and never enable auto-merge.

If you open or update a PR to repair red `main`, include the `main-breakage` label in its complete PR label set.
Preserve the label through review ownership changes. The label gives the PR direct main-repair fast lane and priority.
For an unlabeled ready candidate on red `main`, the factory can validate a synthetic merged-tree CI preview before merge.

Track actual deployment and prove the intended successful real caller plus
runtime/revision. Health, rejected login, READY metadata or URL versions alone
do not prove a migrated product operation. Close only after relevant acceptance.
Policy work instead requires installed/merged instructions and checked references.

For a genuine external blocker, leave one canonical handoff note with the exact commit SHA,
 real worker/CI handles, evidence, ownership, blocker and next executable
action. Distinguish merged, deployed and production-verified. If local review is available, do not stop because scheduled review did not start.
