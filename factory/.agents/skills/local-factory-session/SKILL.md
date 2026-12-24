---
name: local-factory-session
description: Bootstrap and hand off a local factory/issue session in a repository using Rotisserie so nothing needs manual reconfiguration. Use when starting local issue-driven work, before the first commit of a session, when commit provenance (Model trailer) or factory labels look wrong, when opening or reviving a factory PR, or when handing work to the scheduled review fleet.
metadata:
  opencode/slash: "true"
---

# Local factory session bootstrap and handoff

Set up each local session once. Leave the issue and PR in the state below so
the review fleet can pick up the work.

The local factory owns authorized continuation through CI repair and actual
independent review. It owns the merge. Wait for required checks before the merge.
The local factory also owns deployment and real acceptance.
A ready PR or fleet handoff is not ordinary completion.

In Codex, use [the Crouton adapter](../crouton-factory-codex/SKILL.md) and
[the executable review path for ACP](../../../docs/LOCAL_FACTORY_REVIEW.md).
Start eligible local reviewers without a wait for scheduled pickup.
Record actual review identity, model, session, and head.
Use `factory:review` and `factory:local` only while local review runs.
Clear the claim (`factory:unowned`) afterward.

Never fabricate controller identity or approval.
Read ACP checkpoints, model-selection metadata, and final reports or verdicts only.
Never read full logs. Keep current authorization and required checks.
Remote factory automatic pause or throttle does not constrain local workers.

## Bootstrap (once per session, before the first commit)

1. Install hooks so commit tooling exists at all:

   ```bash
   bash scripts/install-git-hooks.sh
   ```

2. **Do not assume the hooks actually run.** Cursor (and similar hosts) remap
   `core.hooksPath` to a dispatcher directory that may be empty (e.g. `.git/hooks-disabled`).
   Check it:

   ```bash
   git config core.hooksPath
   ls "$(git rev-parse --git-common-dir)/hooks" | grep -v sample
   ```

   If `core.hooksPath` points at an empty directory, no hook fires.
   This includes the `prepare-commit-msg` hook that appends the model trailer.
   Compensate manually (step 4).

3. Export the producing model for the session so any live hook can see it:

   ```bash
   export OPENCODE_MODEL=<your exact model id>
   # e.g. opencode/mimo-v2.6-flash-free for opencode sessions
   ```

4. After the **first commit**, verify provenance. Amend if the trailer is absent:

   ```bash
   git log -1 --format=%B | grep '^Model:' || echo "TRAILER MISSING"
   ```

   If the trailer is absent, amend with the standard trailer block.
   The hook intentionally skips amends. Write the block by hand:

   ```text
   <original subject and body>

   Authoring-session: interactive <host> session, no registered factory-worker identity
   Model: <exact model id>
   ```

   Use one contiguous final trailer block with `Model:` last.
   A blank line after the `Model:` line puts it outside the final paragraph.
   Git does not parse the line as a trailer in that case.
   Git parses only a final paragraph that contains exclusively `Token: value` lines.
   Use hyphens in tokens (`Authoring-session:`, never a space).
   The interactive factory commits always carry both lines.

   Scheduled factory workers carry only `Model: <runtime model id>`.
   The wrapper that commits their work adds this line.
   `factory/.github/scripts/check-model-trailer.py` (the `commit-msg` hook and CI)
   fails a new commit without that line.
   The shared reader (`factory_review_policy.model_trailer_models`) still finds legacy
   split-paragraph shapes in merged history.
   A commit without a `Model:` line makes its head unattributable.
   The review check warns but counts any recorded approval by reviewer attestation
   (owner decision 2026-12-15).

## Required verification checks (before every push)

- Python anywhere in the change: `bash scripts/check-python-ci-lint.sh` (whole-repo
  `ruff check .` + `ty check --error-on-warning`). Path-filtered runs are not valid.
- Rust anywhere in the change: run `cargo fmt --all`, commit the result, then run
  `bash scripts/check-rust-factory-prepush.sh` (format check, Clippy with `-D warnings`,
  `cargo check`) when the repository using Rotisserie has it. Factory workers run that script before each push.
  If the hooks do not fire in a local session, run the script by hand.
- Frontend: run `pnpm run lint:anti-slop` from the repository root. From `frontend/`,
  run `pnpm run lint`, `pnpm run typecheck`, `pnpm run build`, and targeted Vitest files.
  If worktree dependencies are absent or stale, restore them with
  `pnpm install --frozen-lockfile` before the checks.
  Full suites and aggregate coverage run in CI per the repository's targeted-local-test policy.
- Browser behavior: run the focused Playwright coverage. For work in the e2e regression
  lane use the `e2e-chromium-regression` skill (P0 scope must be green).

## Issue and PR lifecycle

**Keep the local claim alive only for the duration of the work.** The controller automatically
clears `factory:local` after 60 minutes without GitHub-recorded activity,
even when local tooling did not post a trusted claim marker. During longer
sessions, persist a concise, truthful issue/PR progress comment or update
within that window (ideally every 45 minutes). A local git commit or editor
activity that never reaches GitHub is not claim activity. Re-read the live
labels before a push or label update. If another worker now owns the target,
do not steal it back.

1. Claim with an atomic full label-set replacement (`gh api -X PUT .../issues/N/labels` with
   the complete set — never sequential add/remove): issue gets `ralph-status:in-progress`,
   `factory`, `factory:building`, one owner, and `via:local/<model>` beside any existing
   `via:*`. Follow the `github-issue-kanban` skill and
   `docs/AUTONOMOUS_FACTORY_POLICY.md`.
2. Commit (imperative, component-scoped), push the branch, open a **ready-for-review** PR
   (never draft unless Josh asks). PR body states the verification evidence run.
3. Reconcile labels for review pickup **immediately after you open the PR**. The scheduled fleet
   only claims `factory:unowned` work. Nobody picks up a PR that awaits review under `factory:local`:

   | Target | Labels |
   |---|---|
   | Issue | `ralph-status:in-review`, `factory`, `factory:review`, `factory:unowned`, `via:local/<model>` (+ every existing `via:*` and priority/task/quality label) |
   | PR | `factory`, `factory:review`, `factory:unowned`, `via:local/<model>` (+ every existing `via:*`) |

   If you open or update a PR to repair red `main`, add `main-breakage` to the
   PR label set. When you set review ownership, keep it.
   That label gets the direct main-repair fast lane and priority.
   For an unlabeled ready candidate on red `main`, the controller may run synthetic merged-tree CI.
   This validates the candidate before it may merge.

   Never waive red `main` as "pre-existing".
   The merge controller classifies the newest failed run.
   For a single-job first attempt, it reruns failed jobs at most once.
   Only a green rerun permits merges again. Otherwise it is a real break for the repair lane.

   Put `via:local/<model>` on every issue and PR this session works on.
   `<model>` is the short name of the model in this session
   (for example `via:local/claude-opus-5-5`), cut to 50 characters.
   Never drop an old `via:` label. The first one is the author's provenance.

   If no current `via:` names the same model (the part after `/`), add `via:local/<model>`.
   A different route for the same model is a no-op.
   Expect the author and actor `via:` labels to coexist.

   Create a missing label first with `gh label create <name> --color c5def5 --force`.

   Replace each set atomically via `gh api -X PUT repos/OWNER/REPO/issues/N/labels`
   with every label in one call. POST only adds labels, leaving old owners and stages in place.

4. Every push to the PR head requires the same `factory:review` state to stay truthful
   (a push invalidates `factory:ci` / `factory:ready`).

## CI completion after every push

A new PR or a handoff to the review fleet does not finish the implementation turn.
Monitor CI for the exact pushed head until the required checks finish.
Use `gh pr checks <pr> --watch --interval 30`.
Keep progress updates current. Re-read the head SHA before you report the result.

A later push invalidates the prior CI result. Monitor the new head instead.

Confirm that the CI workflow itself is complete.
Green early bootstrap checks do not establish full CI success.

If a check fails, read its job log.
Reproduce the failures with local targeted tests.
Repair the cause. Run the applicable local required checks again, commit, and push.
Repeat until the required checks pass. Do not weaken tests, coverage, or lint rules.

A skipped coverage job due to an upstream failure is not a pass.
During repair, claim the next action.
For a push for review pickup, clear it as specified above.
Continue to monitor without a review claim.

If an external condition prevents completion, record the exact blocker and current head
in the durable record for resumption. Examples are unavailable credentials or a service outage.
Tell the user which checks remain unresolved.
Do not end ordinary work with only "CI pending" or claim completion after local checks alone.
CI success does not grant merge authorization or replace review of the current commit requirements.

## Stale-expiration is real

`<prefix>-factory-stale-expiration-v1` (the prefix is the repository name) closes factory PRs idle ~24h
(`threshold-86400`) and clears the issue to `factory:unowned`. If that happens:

- If a force push to the branch occurs after close, GitHub **refuses to reopen** the PR
  (`state cannot be changed`). Open a fresh PR from the same branch.
  In the body, supersede the old PR and state the reason for its closure.
- Rebase onto current `main`, re-run every required check, re-verify Playwright claims, then re-apply
  the pickup labels above.
- Leave a comment on the issue pointing at the new PR.

## Never

- Never edit `docs/changelog.md` / `docs/changelog.d/` for implementation PRs.
- Never enable auto-merge. Never merge without proof of every current-commit requirement.
- Never leave an open factory PR without `factory`, one workflow-state label, one owner
  label, and a `via:` label that names the model that last worked on it. Add that label.
  Never remove another `via:` to keep only one.
