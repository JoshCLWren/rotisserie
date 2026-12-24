# Detached worktree disposition

The read-only `inspect_detached_worktrees(repo, now=..., grace_seconds=...)`
service produces an advisory report for the operator. It does not create refs,
fetch objects, alter worktrees, remove files, or authorize cleanup. Use it only
against the selected local repository. An operator-facing listing command and
its cadence are follow-on work; no scheduler is enabled here.

- **Candidate:** clean, unlocked, available detached worktree, full local
  history, intact retained HEAD reflog, outside a positive operator-supplied
  grace period. Every nonzero old and new reflog endpoint and current HEAD is
  contained in at least one durable local branch. If the worktree retains
  ORIG_HEAD, that exact commit must also be contained in a durable local branch.
  There must be no other worktree-local refs, reflogs, operation files, or
  unrecognized administrative metadata.
- **Preserve:** the report gives exact unprotected commit IDs. Preserve each
  in a durable, operator-verified recovery ref before considering removal.
  A remote-tracking or PR ref may be stale/deleted. Patch-id or merged squash
  similarity is useful investigation, not proof that the original commits
  remain reachable. Preserve original commit identities in these cases.
- **Keep:** dirty (including staged, untracked or ignored files), locked,
  prunable, primary (non-removable), hidden index entries, worktree-local
  refs/reflogs or operation state, recent, missing/malformed/unsupported reflog,
  shallow/partial or grafted history, unavailable git evidence or changed HEAD. Resolve the
  cause and inspect again; never force cleanup.

The grace period is measured from the newest timestamp in the retained HEAD
reflog; do not expire reflogs to make a worktree eligible. The report concerns
currently retained commits, not evidence already erased before inspection.
Even candidates may be active or change between inspection and cleanup: a
future removal operation must independently verify worker ownership, status,
HEAD/reflog, and retained refs immediately before any deletion. No cleanup
operation is provided by this framework.

A checkout at the listed path must still point back to the inspected repository’s linked-worktree registration and detached HEAD. A replacement checkout at the same commit is not evidence for the original tree. An identity mismatch is reported as `keep`; nothing is removed.
