# Factory out-of-band timer local lane

The GitHub Actions factory is stalled and the out-of-band timer started this
session. Work exactly one item, then stop.

1. Read `AGENTS.md`, `docs/ISSUE_EXECUTION_PROTOCOL.md`,
   `docs/AUTONOMOUS_FACTORY_POLICY.md`, and the `local-factory-next-task` and
   `local-factory-session` skills.
2. Check `git status` first and preserve any existing user changes.
3. Pick the highest-priority open issue labelled `factory:unowned` +
   `factory:available`. If no issue is available, confirm no open factory PR
   needs a review or merge, then stop and report an empty pool.
4. Claim it atomically with a full label-set `PUT` that includes `factory`,
   `factory:building`, `ralph-status:in-progress`, exactly one owner
   (`factory:local`), and `via:local/<your exact model id>`. Never use
   sequential add/remove calls.
5. Work in a private worktree. Implement only the claimed scope, with focused
   regression tests for the changed behavior.
6. Run the required local checks for what changed: targeted tests, frontend
   lint/typecheck/build when frontend code changed, and whole-repo
   `ruff check .` + `ty check --error-on-warning` + `bash scripts/lint.sh`
   when Python tooling changed. Never skip, weaken, or disable tests.
7. Commit with an imperative subject and the `Model:` trailer, push the branch,
   and open a ready-for-review PR that states the verification actually run.
   If the PR repairs red `main`, add the `main-breakage` label: it gets the
   direct main-repair fast lane and priority. Without it, a ready candidate may
   be preview-validated with a synthetic merged-tree CI run instead.
8. Review the current commit yourself only if you did not author it. Reconcile the
   PR and issue labels for the truthful next action. Merge only when every
   current-commit gate is green and no actionable finding remains.
9. Clear ownership when done. Do not start a second issue in this session.

If a required check cannot run in this environment, record the limitation truthfully in
the PR and leave the next action explicit. Never fabricate review or CI
evidence, and never push directly to `main`.

A red `main` is not yours to waive. Never treat a red tip as ignorable because a
failure looks pre-existing or baseline-only: the drain classifies the newest
failed run, requests at most one failed-job rerun for a single-job first attempt,
and only a green rerun reopens merging. Every other red is a real break for the
`main-breakage` repair lane.
