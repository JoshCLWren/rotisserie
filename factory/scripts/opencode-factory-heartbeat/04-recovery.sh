#!/usr/bin/env bash
# Worktree recovery and persistence — split from opencode-factory-heartbeat.sh (sourced by the entry loader; do not run directly).
# New functions for this area belong in a new file in this directory.


# ===========================================================================
# RECOVERY — operates on ledger records + worktree inspection
# ===========================================================================

# Build set of branches checked out in other worktrees.
# Returns short branch names (e.g. "main", "factory/foo") for exact matching.
_checked_out_refs() {
  git -C "$SOURCE_REPO" worktree list --porcelain 2>/dev/null \
    | awk '/^branch /{sub("refs/heads/","",$2); print $2}' | sort -u
}

# Recover detached HEAD commits — create a recovery branch if HEAD is orphaned.
recover_detached_head() {
  local repo="$1"
  local worktree="$2"
  local head
  head="$(git -C "$worktree" rev-parse HEAD 2>/dev/null)" || return 0

  # Check if HEAD is reachable from any local or remote branch
  local reachable=0
  if git -C "$repo" branch --contains "$head" 2>/dev/null | grep -q .; then
    reachable=1
  fi
  if git -C "$repo" branch -r --contains "$head" 2>/dev/null | grep -q .; then
    reachable=1
  fi

  if ((reachable == 0)); then
    # HEAD is orphaned — create a recovery branch in the worktree where the commit exists
    local recovery_ref="recovery/orphaned-$(date +%Y%m%d%H%M%S)-${head:0:8}"
    printf '[recovery] Orphaned detached HEAD %s — creating %s\n' "${head:0:10}" "$recovery_ref" >&2
    git -C "$worktree" branch "$recovery_ref" "$head" 2>/dev/null || \
      git -C "$repo" branch "$recovery_ref" "$head" 2>/dev/null || true
    # Push it so it survives worktree reset
    git -C "$repo" push -u origin "$recovery_ref" 2>/dev/null || \
      git -C "$worktree" push -u origin "$recovery_ref" 2>/dev/null || \
      printf '[recovery] WARNING: could not push %s\n' "$recovery_ref" >&2
  fi
}

# Persist dirty worktree state — commit to a recovery branch, don't stash.
persist_worktree_state() {
  local repo="$1"
  local worktree="$2"

  # Check for any changes
  local dirty=0
  if ! git -C "$worktree" diff --quiet 2>/dev/null; then dirty=1; fi
  if ! git -C "$worktree" diff --cached --quiet 2>/dev/null; then dirty=1; fi
  if [[ -n "$(git -C "$worktree" status --porcelain 2>/dev/null)" ]]; then dirty=1; fi

  if ((dirty == 0)); then
    return 0
  fi

  local recovery_branch="recovery/dirty-$(date +%Y%m%d%H%M%S)"
  printf '[recovery] Dirty worktree — committing to %s\n' "$recovery_branch" >&2

  # Atomic: create AND switch to the recovery branch in one step.
  # If we cannot switch the worktree, abort — we must not commit on a
  # detached HEAD that may be overwritten by the next reset.
  if ! git -C "$worktree" checkout -b "$recovery_branch" 2>/dev/null; then
    printf '[recovery] FATAL: cannot create/switch to %s in worktree\n' "$recovery_branch" >&2
    return 1
  fi

  git -C "$worktree" add -A 2>/dev/null
  git -C "$worktree" commit -m "factory: recover interrupted work $(date -u +%Y-%m-%dT%H:%M:%SZ)" 2>/dev/null || true

  # Push so it survives reset
  git -C "$repo" push -u origin "$recovery_branch" 2>/dev/null || \
    printf '[recovery] WARNING: could not push %s\n' "$recovery_branch" >&2

  # Return to detached HEAD
  git -C "$worktree" checkout --detach HEAD 2>/dev/null || true
}

# Push unpushed ledger branches.
push_ledger_branches() {
  local repo="$1"
  local pushed=0

  while IFS=$'\t' read -r issue branch head attempts _pa _lat _pr state; do
    [[ -z "$branch" || -z "$head" ]] && continue
    [[ "$state" == "released" || "$state" == "merged" ]] && continue

    # Check if branch exists locally
    if ! git -C "$repo" rev-parse --verify "refs/heads/$branch" >/dev/null 2>&1; then
      printf '[recovery] Ledger branch %s does not exist locally; skipping.\n' "$branch" >&2
      continue
    fi

    # Check if branch is ahead of remote
    local ahead=0
    if git -C "$repo" rev-parse --verify "origin/$branch" >/dev/null 2>&1; then
      ahead="$(git -C "$repo" rev-list --count "origin/$branch..$branch" 2>/dev/null || printf 0)"
    else
      # No remote — count commits ahead of main
      ahead="$(git -C "$repo" rev-list --count "origin/main..$branch" 2>/dev/null || printf 0)"
    fi

    if ((ahead > 0)); then
      printf '[recovery] Pushing ledger branch %s (%d unpushed commit(s))\n' "$branch" "$ahead" >&2
      if git -C "$repo" push -u origin "$branch" 2>&1; then
        pushed=$((pushed + ahead))
        # Update ledger head to the branch's actual current head
        local new_head
        new_head="$(git -C "$repo" rev-parse "$branch" 2>/dev/null)"
        if [[ -n "$new_head" ]]; then
          ledger_update "$issue" 3 "$new_head"
        fi
        ledger_update "$issue" 8 "pushed"
      else
        printf '[recovery] WARNING: push failed for %s\n' "$branch" >&2
      fi
    fi
  done < <(awk -F'\t' 'NR>1' "$LEDGER" 2>/dev/null)

  printf '[recovery] Pushed %d commit(s) from ledger branches.\n' "$pushed" >&2
}

# Delete empty factory branches not in ledger and not checked out elsewhere.
# Only touches branches owned by the factory (factory/ prefix, or in the ledger).
# Never renames or deletes human feature branches.
cleanup_stale_branches() {
  local repo="$1"
  local checked_out
  checked_out="$(_checked_out_refs)"

  while IFS= read -r branch; do
    [[ -z "$branch" ]] && continue
    # Never touch main, release/*, or branches checked out elsewhere
    [[ "$branch" == "main" || "$branch" == "master" ]] && continue
    [[ "$branch" == release/* ]] && continue
    [[ "$branch" == recovery/* ]] && continue
    echo "$checked_out" | grep -qx "$branch" && continue

    # Only touch factory-owned branches: factory/* prefix, or explicitly in the ledger
    local is_factory=0
    [[ "$branch" == factory/* ]] && is_factory=1
    if awk -F'\t' -v b="$branch" 'NR>1 && $2==b' "$LEDGER" | grep -q .; then
      is_factory=1
    fi

    if ((is_factory == 0)); then
      continue  # Not factory-owned — never touch
    fi

    # Check if it has a remote or PR
    if git -C "$repo" rev-parse --verify "origin/$branch" >/dev/null 2>&1; then
      continue  # Has remote — don't touch
    fi

    # Check if it has unique commits
    local ahead
    ahead="$(git -C "$repo" rev-list --count "origin/main..$branch" 2>/dev/null || printf 0)"
    if ((ahead > 0)); then
      # Has commits but no remote — push to recovery namespace (sanitized name)
      local safe_branch="${branch//\//-}"
      local recovery="recovery/untracked-$(date +%Y%m%d%H%M%S)-${safe_branch}"
      printf '[recovery] Factory branch %s has %d commit(s) — renaming to %s\n' "$branch" "$ahead" "$recovery" >&2
      git -C "$repo" branch -m "$branch" "$recovery" 2>/dev/null || continue
      git -C "$repo" push -u origin "$recovery" 2>/dev/null || \
        printf '[recovery] WARNING: could not push %s\n' "$recovery" >&2
    else
      # Empty, no remote, not in ledger — safe to delete
      printf '[recovery] Deleting empty factory branch %s\n' "$branch" >&2
      git -C "$repo" branch -D "$branch" 2>/dev/null || true
    fi
  done < <(git -C "$repo" branch --format='%(refname:short)' 2>/dev/null)
}

# Full recovery pass — ledger-driven, worktree-aware.
run_recovery() {
  local repo="$1"
  local worktree="$2"

  printf '[recovery] Starting recovery pass...\n' >&2

  # 1. Recover detached HEAD commits in the worktree
  recover_detached_head "$repo" "$worktree"

  # 2. Persist dirty worktree state
  persist_worktree_state "$repo" "$worktree"

  # 3. Push all unpushed ledger branches
  push_ledger_branches "$repo"

  # 4. Clean up stale non-ledger branches
  cleanup_stale_branches "$repo"

  printf '[recovery] Recovery pass complete.\n' >&2
}

# ===========================================================================
# ASSERT NO UNPERSISTED WORK — reset is forbidden until this passes
# ===========================================================================
assert_no_unpersisted_work() {
  local repo="$1"
  local worktree="$2"
  local failures=0

  # 1. Worktree must be clean (no uncommitted, no untracked)
  if [[ -n "$(git -C "$worktree" status --porcelain 2>/dev/null)" ]]; then
    printf '[assert] FAIL: worktree has uncommitted/untracked files\n' >&2
    git -C "$worktree" status --short >&2
    failures=$((failures + 1))
  fi

  # 2. HEAD must be reachable from a durable ref
  local head
  head="$(git -C "$worktree" rev-parse HEAD 2>/dev/null)" || true
  if [[ -n "$head" ]]; then
    local reachable=0
    if git -C "$repo" branch --contains "$head" 2>/dev/null | grep -q .; then
      reachable=1
    fi
    if git -C "$repo" branch -r --contains "$head" 2>/dev/null | grep -q .; then
      reachable=1
    fi
    if ((reachable == 0)); then
      printf '[assert] FAIL: HEAD %s is not reachable from any branch\n' "${head:0:10}" >&2
      failures=$((failures + 1))
    fi
  fi

  # 3. Every active ledger entry must have its branch pushed
  while IFS=$'\t' read -r issue branch head attempts _pa _lat _pr state; do
    [[ -z "$branch" || -z "$head" ]] && continue
    [[ "$state" == "released" || "$state" == "merged" ]] && continue

    # Branch must exist locally
    if ! git -C "$repo" rev-parse --verify "refs/heads/$branch" >/dev/null 2>&1; then
      printf '[assert] FAIL: ledger branch %s does not exist locally\n' "$branch" >&2
      failures=$((failures + 1))
      continue
    fi

    # Branch must be pushed (remote head must equal or be ahead of local head)
    local remote_head=""
    if git -C "$repo" rev-parse --verify "origin/$branch" >/dev/null 2>&1; then
      remote_head="$(git -C "$repo" rev-parse "origin/$branch" 2>/dev/null)"
    fi
    if [[ -z "$remote_head" ]]; then
      printf '[assert] FAIL: ledger branch %s has no remote\n' "$branch" >&2
      failures=$((failures + 1))
    else
      # Local head must be an ancestor of (or equal to) the remote head
      # i.e. everything local is pushed
      if ! git -C "$repo" merge-base --is-ancestor "$branch_head" "$remote_head" 2>/dev/null; then
        local unpushed
        unpushed="$(git -C "$repo" rev-list --count "origin/$branch..$branch" 2>/dev/null || printf 0)"
        printf '[assert] FAIL: ledger branch %s has %d unpushed commit(s)\n' "$branch" "$unpushed" >&2
        failures=$((failures + 1))
      fi
    fi

    # Branch head must match ledger head (or be ahead of it)
    local branch_head
    branch_head="$(git -C "$repo" rev-parse "$branch" 2>/dev/null)"
    if [[ -n "$branch_head" && "$branch_head" != "$head" ]]; then
      # Check if branch contains the ledger head (branch moved forward)
      if ! git -C "$repo" merge-base --is-ancestor "$head" "$branch" 2>/dev/null; then
        printf '[assert] FAIL: ledger branch %s head %s does not contain expected %s\n' \
          "$branch" "${branch_head:0:10}" "${head:0:10}" >&2
        failures=$((failures + 1))
      fi
    fi
  done < <(awk -F'\t' 'NR>1' "$LEDGER" 2>/dev/null)

  if ((failures > 0)); then
    printf '[assert] BLOCKED: %d unpersisted work item(s) found. Reset forbidden.\n' "$failures" >&2
    return 1
  fi

  printf '[assert] PASS: all factory work is durable.\n' >&2
  return 0
}

# ===========================================================================
# IMMEDIATE RECOVERY ON ABNORMAL TERMINATION
# ===========================================================================
# Called when the watchdog kills the agent or the process exits non-zero.
# Persists work right now rather than waiting for the next heartbeat.
immediate_recovery() {
  local repo="$1"
  local worktree="$2"
  local reason="$3"

  printf '[immediate-recovery] Agent terminated (%s). Persisting work...\n' "$reason" >&2

  recover_detached_head "$repo" "$worktree"
  persist_worktree_state "$repo" "$worktree"

  # Push any branches that are now ahead
  while IFS=$'\t' read -r issue branch head attempts _pa _lat _pr state; do
    [[ -z "$branch" ]] && continue
    [[ "$state" == "released" || "$state" == "merged" ]] && continue

    if git -C "$repo" rev-parse --verify "refs/heads/$branch" >/dev/null 2>&1; then
      local ahead=0
      if git -C "$repo" rev-parse --verify "origin/$branch" >/dev/null 2>&1; then
        ahead="$(git -C "$repo" rev-list --count "origin/$branch..$branch" 2>/dev/null || printf 0)"
      else
        # No remote yet — count commits ahead of main
        ahead="$(git -C "$repo" rev-list --count "origin/main..$branch" 2>/dev/null || printf 0)"
      fi
      if ((ahead > 0)); then
        printf '[immediate-recovery] Pushing %s (%d commit(s))\n' "$branch" "$ahead" >&2
        git -C "$repo" push -u origin "$branch" 2>/dev/null || true
      fi
    fi
  done < <(awk -F'\t' 'NR>1' "$LEDGER" 2>/dev/null)

  printf '[immediate-recovery] Done.\n' >&2
}
