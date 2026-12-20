---
name: local-factory-session
description: Bootstrap and hand off a local factory/issue session in a repository using Rotisserie so nothing needs manual reconfiguration. Use when starting local issue-driven work, before the first commit of a session, when commit provenance (Model trailer) or factory labels look wrong, when opening or reviving a factory PR, or when handing work to the scheduled review fleet.
metadata:
  opencode/slash: "true"
---

# Local factory session bootstrap and handoff

Everything a local session must set up once, and the exact state it must leave the
issue/PR in, so review fleet machinery can recognize and pick up the work.

The local factory owns authorized continuation through CI repair, actual
independent review, merge that waits for the required checks, deployment and real acceptance. A ready PR or
fleet handoff is not ordinary completion. In Codex, use
[the Crouton adapter](../crouton-factory-codex/SKILL.md) and
[the executable ACP review path](../../../docs/LOCAL_FACTORY_REVIEW.md) to start
eligible local reviewers instead of waiting for scheduled pickup. Record actual
review identity/model/session/head and `factory:review` + `factory:local` only
while local review runs; clear the claim (`factory:unowned`) afterward. Never fabricate
controller identity or approval. Read ACP checkpoints/model-selection metadata
and final reports/verdicts only, never full logs. Existing authorization/required checks
remain; remote factory automatic pause/throttle does not constrain locals.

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

   If `core.hooksPath` points at an empty directory, no hook fires — including the
   `prepare-commit-msg` hook that appends the producing-model trailer. Compensate manually
   (step 4).

3. Export the producing model for the session so any live hook can see it:

   ```bash
   export OPENCODE_MODEL=<your exact model id>
   # e.g. opencode/mimo-v2.6-flash-free for opencode sessions
   ```

4. After the **first commit**, verify provenance and amend if missing:

   ```bash
   git log -1 --format=%B | grep '^Model:' || echo "TRAILER MISSING"
   ```

   If missing, amend with the standard trailer block (the hook intentionally skips amends,
   so write it by hand):

   ```text
   <original subject and body>

   Authoring-session: interactive <host> session, no registered factory-worker identity
   Model: <exact model id>
   ```

   One contiguous final trailer block, `Model:` last: a blank line after the
   `Model:` line puts it outside the final paragraph, where git does not parse
   it as a trailer, and git only parses a final paragraph made entirely of
   `Token: value` lines with hyphenated tokens (`Authoring-session:`, never a
   space). Interactive factory commits always carry both lines.
   Scheduled factory workers carry only `Model: <runtime model id>`, emitted by
   the wrapper that commits their work.
   `factory/.github/scripts/check-model-trailer.py` (the `commit-msg` hook and
   CI) fails a new commit without one. The shared reader
   (`factory_review_policy.model_trailer_models`) still finds legacy
   split-paragraph shapes in merged history, but a commit without any
   `Model:` line makes its head unattributable; the review check warns but counts
any recorded approval by reviewer attestation (owner ruling 2026-12-15).

## Required verification checks (before every push)

- Python anywhere in the change: `bash scripts/check-python-ci-lint.sh` (whole-repo
  `ruff check .` + `ty check --error-on-warning`). Path-filtered runs are not valid.
- Rust anywhere in the change: run `cargo fmt --all`, commit the result, then run
  `bash scripts/check-rust-factory-prepush.sh` (format check, Clippy with `-D warnings`,
  `cargo check`) when the repository using Rotisserie has it. Factory workers run that script before each push;
  a local session whose hooks do not fire must run it by hand.
- Frontend: run `pnpm run lint:anti-slop` from the repository root. From `frontend/`,
  run `pnpm run lint`, `pnpm run typecheck`, `pnpm run build`, and targeted Vitest files.
  Restore missing or stale worktree dependencies with `pnpm install --frozen-lockfile`
  before checking. Full suites and aggregate coverage run in CI, following the
  repository's targeted-local-test policy.
- Browser behavior: run the focused Playwright coverage; for work touching the e2e regression
  lane use the `e2e-chromium-regression` skill (P0 scope must be green).

## Issue and PR lifecycle

**Keep the local claim alive only while working.** The controller automatically
clears `factory:local` after 60 minutes without GitHub-recorded activity,
even when local tooling did not post a trusted claim marker. During longer
sessions, persist a concise, truthful issue/PR progress comment or update
within that window (ideally every 45 minutes). A local git commit or editor
activity that never reaches GitHub is not claim activity. Re-read the live
labels before pushing or updating them; if another worker now owns the target,
do not steal it back.

1. Claim with an atomic full label-set replacement (`gh api -X PUT .../issues/N/labels` with
   the complete set — never sequential add/remove): issue gets `ralph-status:in-progress`,
   `factory`, `factory:building`, one owner, and `via:local/<model>` beside any existing
   `via:*`. Follow the `github-issue-kanban` skill and
   `docs/AUTONOMOUS_FACTORY_POLICY.md`.
2. Commit (imperative, component-scoped), push the branch, open a **ready-for-review** PR
   (never draft unless Josh asks). PR body states the verification evidence run.
3. Reconcile labels for review pickup **immediately after opening** — the scheduled fleet
   only claims `factory:unowned` work. Parking a review-waiting PR under `factory:local`
   means nobody picks it up:

   | Target | Labels |
   |---|---|
   | Issue | `ralph-status:in-review`, `factory`, `factory:review`, `factory:unowned`, `via:local/<model>` (+ every existing `via:*` and priority/task/quality label) |
   | PR | `factory`, `factory:review`, `factory:unowned`, `via:local/<model>` (+ every existing `via:*`) |

   When opening or updating a PR intended to repair red `main`, add `main-breakage` to its
   PR label set (and keep it when setting review ownership). That label gets the direct
   main-repair fast lane and priority; an unlabeled ready candidate on red `main` may be
   preview-validated with a synthetic merged-tree CI run before it may merge. A red `main`
   is never waived as "pre-existing": the drain classifies the newest failed run, reruns
   failed jobs at most once for a single-job first attempt, and only a green rerun reopens
   merging; otherwise it is a real break for the repair lane.

   `via:local/<model>` is required on every issue and PR this session works on. `<model>` is
   the short name of the model running this session (for example `via:local/claude-opus-5-5`),
   cut to 50 characters. Never drop an existing `via:` label: the first one is the author's
   provenance. Add `via:local/<model>` only when no existing `via:` names the same model (the
   part after `/`); a different route for the same model is a no-op. Coexisting author and
   actor `via:` labels are expected.
   Create a missing label first with `gh label create <name> --color c5def5 --force`.

   Replace each set atomically via `gh api -X PUT repos/OWNER/REPO/issues/N/labels`
   with every label in one call. POST only adds labels, leaving old owners and stages in place.

4. Every push to the PR head requires the same `factory:review` state to stay truthful
   (a push invalidates `factory:ci` / `factory:ready`).

## CI completion after every push

Opening a PR or handing it to the review fleet does not finish the implementation
turn. Keep monitoring CI for the exact pushed head until the required checks finish.
Use `gh pr checks <pr> --watch --interval 30`, keep progress updates flowing, and
re-read the head SHA before reporting the result. A later push invalidates the prior
CI result; monitor the new head instead. Confirm the CI workflow itself has
completed; green early bootstrap checks do not establish full CI success.

If a check fails, read its job log, reproduce the failing cases locally with targeted
tests, repair the cause, rerun the applicable local required checks, commit and push. Repeat
until the required checks pass. Do not weaken tests, coverage, or lint rules. A skipped
coverage job caused by an upstream failure is not a passing coverage check. While
repairing, claim the next action; when pushing for review pickup, clear it as
specified above, and continue monitoring without reserving review ownership.

If an external condition prevents completion (for example unavailable credentials or
a service outage), record the exact blocker and current head in the durable resume
packet and tell the user which checks remain unresolved. Do not end ordinary work
with only "CI pending" or claim completion after local checks alone. CI success does
not grant merge authorization or replace review of the current commit requirements.

## Stale-expiration is real

`<prefix>-factory-stale-expiration-v1` (the prefix is the repository name) closes factory PRs idle ~24h
(`threshold-86400`) and clears the issue to `factory:unowned`. If that happens:

- GitHub **refuses to reopen** a PR whose branch was force-pushed after close
  (`state cannot be changed`); open a fresh PR from the same branch that supersedes the old
  one in the body, and say why it was closed.
- Rebase onto current `main`, re-run every required check, re-verify Playwright claims, then re-apply
  the pickup labels above.
- Leave a comment on the issue pointing at the new PR.

## Never

- Never edit `docs/changelog.md` / `docs/changelog.d/` for implementation PRs.
- Never enable auto-merge; never merge without every current-commit gate verified.
- Never leave an open factory PR without `factory`, one workflow-state label, one owner
  label, and a `via:` label that names the model that last worked on it. Add that label;
  never remove another `via:` to keep only one.
