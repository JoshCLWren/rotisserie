# Merge delivery policy

Factory merges preserve the product change, not the internal checkpoint. The
final main commit subject is the reviewed pull request title with its number,
and the body is the concise final-change summary plus PR and issue references.
Placeholder titles are refused instead of replaced with an invented summary;
checkpoint assignments, worker names, model names and claim details never enter
main history.

## Routes

- **Serialized runner that works through all ready PRs and worker-direct merge** use the canonical route in
  `.github/scripts/factory-canonical-merge-route.sh`. Its CLI path, its
  REST fallback and its workflow-capable-token retry all use the same message
  and configured method.
- **Automation specific to a repository using Rotisserie** that enables native auto-merge (for example a
  Dependabot or generated-artifact workflow) must request squash. Those routes
  inherit the repository's squash title and body settings, so they need the
  repository settings below.
- **Manual merges** use the repository's squash settings. There is no route
  that silently falls back to GitHub's default commit message.

## Red-main repairs

A red default branch admits ready PRs carrying `main-breakage` on the direct
main-repair fast lane, still under every normal authorization, current-commit and
hold check. When no ready PR carries the label, an authorized ready candidate
without it may be preview-validated with a synthetic merged-tree CI run, and
only a green preview is landed. When opening or updating a PR intended to
repair red main, add `main-breakage` so it gets the direct fast lane and
priority instead of preview validation.

### Bounded flake classification

Before a red `main` stops the lanes, the serialized drain classifies the newest
completed product-CI run on the exact `main` SHA. Never reason ad hoc that a red
tip is "probably pre-existing" or "baseline-only": the classification decides.

| Evidence on the newest failed run | Verdict | Lane action |
|---|---|---|
| First attempt, exactly one completed failed job | flake-suspect | request exactly ONE failed-job rerun, then wait |
| Several failed jobs | real break | stop, keep the repair lane |
| Second or later attempt still red | real break | stop, keep the repair lane |
| Unreadable job list, no failing job, or any uncertainty | real break | stop, keep the repair lane |

A rerun is pending, never green: merges stay closed until a later read sees the
rerun pass. A green rerun restores the normal lane; a red rerun is a real break
and is never rerun a second time. Report a stop with the run id, workflow and
failed job names quoted.

## Repository settings

For a squash-only repository using Rotisserie, set:

```text
allow_squash_merge: true
allow_merge_commit: false
allow_rebase_merge: false
squash_merge_commit_title: PR_TITLE
squash_merge_commit_message: PR_BODY
```

Read them back after changing them:

```sh
gh api repos/OWNER/REPO --jq '{
  allow_squash_merge,
  allow_merge_commit,
  allow_rebase_merge,
  squash_merge_commit_title,
  squash_merge_commit_message
}'
```

Repository settings protect manual and external routes. They do not replace
independent review, CI on the current commit, trusted authorization, serialized main
verification or post-merge acceptance.

## Other merge strategies

Squash is the default. A repository using Rotisserie that needs traditional merge commits sets the
repository variable `FACTORY_MERGE_METHOD=merge` and leaves merge commits
enabled. The canonical route still supplies the descriptive subject and body.
Rebase is rejected: it cannot carry one final descriptive message, and a
rebase-only repository using Rotisserie must use its own documented policy.

The configured method must be allowed by repository settings. The factory fails
closed when GitHub refuses the merge; it never retries with a different method.
