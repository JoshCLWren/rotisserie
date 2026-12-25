# Detached worktree disposition

The read-only `inspect_detached_worktrees(repo, now=..., grace_seconds=...)`
service produces an advisory report for the operator. It does not create refs,
fetch objects, alter worktrees, remove files, or authorize cleanup. Use it only
against the selected local repository. An operator-facing listing command and
its cadence are follow-on work. This slice enables no scheduler.

- **Candidate:** clean, unlocked, available detached worktree, full local
  history, intact retained HEAD reflog, outside a positive operator-supplied
  grace period. Every nonzero old and new reflog endpoint and current HEAD
  must sit in at least one durable local branch. If the worktree retains
  ORIG_HEAD, that exact commit must also sit in a durable local branch.
  There must be no other worktree-local refs, reflogs, operation files, or
  unrecognized administrative metadata.
- **Preserve:** the report gives exact unprotected commit IDs. Preserve each
  in a durable, operator-verified recovery ref before you consider removal.
  A remote-tracking or PR ref can hold stale data. A person can also delete
  it. Patch-id or merged squash similarity is useful investigation, not proof
  that the original commits remain reachable. Preserve original commit
  identities in these cases.
- **Keep:** dirty, locked, prunable, primary (non-removable), or recent
  worktrees. Dirty covers staged, untracked, and ignored files. Also keep
  worktrees with hidden index entries or worktree-local refs. Also keep
  worktrees with `submodule` index entries. The parent repository report does
  not verify ignored files or history in the nested repository. The same rule
  covers reflogs and operation state. It also covers an absent, malformed, or
  unsupported reflog. Also keep shallow, partial, or grafted history. Keep
  the worktree if git evidence is not available or HEAD changed. Resolve the
  cause and inspect again. Never force cleanup.

The grace period runs from the newest timestamp in the retained HEAD reflog.
Do not expire reflogs to make a worktree eligible. The report concerns
currently retained commits, not evidence that a person erased before
inspection.

Even candidates may be active. They can also change between
inspection and cleanup. A future removal operation must verify worker
ownership and status again. It must also verify HEAD, the reflog, and retained
refs. Do all of this immediately before any deletion. This framework provides
no cleanup operation.

A checkout at the listed path must still point back to the registration
for the inspected repository. It must also point back to the detached
HEAD. A replacement checkout at the same commit is not evidence for the
original tree. The report marks an identity mismatch as `keep`. It
removes nothing.
