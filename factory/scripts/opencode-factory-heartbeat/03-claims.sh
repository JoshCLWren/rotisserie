#!/usr/bin/env bash
# Claim accounting and queue reporting — split from opencode-factory-heartbeat.sh (sourced by the entry loader; do not run directly).
# New functions for this area belong in a new file in this directory.


# ===========================================================================
# CLAIM TRACKING — wrapper-owned, not prompt-owned
# ===========================================================================
# Returns 0 if issue is already claimed (active in ledger), 1 if not.
is_claimed() {
  local issue="$1"
  local state
  state="$(ledger_get_field "$issue" 8)"
  [[ -n "$state" && "$state" != "released" && "$state" != "merged" ]]
}

# Returns 0 if this issue has been attempted too many times without progress.
is_exhausted() {
  local issue="$1"
  local attempts
  attempts="$(ledger_get_field "$issue" 4)"
  attempts="${attempts:-0}"
  ((attempts >= MAX_SAME_ISSUE_ATTEMPTS))
}

# Record that an attempt was made. If head changed, reset attempt counter.
record_attempt() {
  local issue="$1" new_head="$2"
  local old_head
  old_head="$(ledger_get_field "$issue" 3)"
  local attempts
  attempts="$(ledger_get_field "$issue" 4)"
  attempts="${attempts:-0}"

  if [[ "$new_head" != "$old_head" && -n "$old_head" ]]; then
    # Progress was made — reset attempt counter
    ledger_update "$issue" 4 1
    ledger_update "$issue" 3 "$new_head"
  else
    # No progress — increment
    ledger_update "$issue" 4 $((attempts + 1))
  fi
  ledger_update "$issue" 6 "$(date -u +%Y-%m-%dT%H:%M:%SZ)"
}

# Post-run bookkeeping: scan log for issue claims and update the ledger.
# Called after every successful heartbeat. Detects:
# - PR creation (gh pr create) — update state to pr_open, record PR number
# - Merge (gh pr merge) — update state to merged, release claim
# - Branch pushes — record attempt
post_run_bookkeeping() {
  local log_file="$1"

  # Detect PR creation and record PR number
  while IFS= read -r line; do
    local pr_num branch
    pr_num="$(printf '%s' "$line" | grep -oP 'https://github\.com/.*?/pull/\K[0-9]+' | head -1)"
    if [[ -n "$pr_num" ]]; then
      # Find which branch this PR is for from the log context
      branch="$(printf '%s' "$line" | grep -oP 'factory/\S+' | head -1)"
      if [[ -n "$branch" ]]; then
        local issue
        issue="$(awk -F'\t' -v b="$branch" 'NR>1 && $2==b {print $1}' "$LEDGER" 2>/dev/null | head -1)"
        if [[ -n "$issue" ]]; then
          ledger_update "$issue" 7 "$pr_num"
          ledger_update "$issue" 8 "pr_open"
          printf '[bookkeeping] Issue #%s: PR #%s opened on branch %s\n' "$issue" "$pr_num" "$branch" >&2
        fi
      fi
    fi
  done < <(grep -E 'https://github\.com/.*/pull/[0-9]+' "$log_file" 2>/dev/null)

  # Detect merges — release claims
  while IFS= read -r line; do
    local pr_num
    pr_num="$(printf '%s' "$line" | grep -oP 'https://github\.com/.*?/pull/\K[0-9]+' | head -1)"
    if [[ -n "$pr_num" ]]; then
      local issue
      issue="$(awk -F'\t' -v p="$pr_num" 'NR>1 && $7==p {print $1}' "$LEDGER" 2>/dev/null | head -1)"
      if [[ -n "$issue" ]]; then
        ledger_update "$issue" 8 "merged"
        printf '[bookkeeping] Issue #%s: PR #%s merged — releasing claim\n' "$issue" "$pr_num" >&2
      fi
    fi
  done < <(grep -iE '(merge|merged|successfully merged)' "$log_file" 2>/dev/null)

  # Record attempts for any ledger branches that were pushed
  while IFS=$'\t' read -r issue branch head _attempts _pa _lat _pr state; do
    [[ -z "$branch" || -z "$head" ]] && continue
    [[ "$state" == "released" || "$state" == "merged" ]] && continue
    # Check if this branch appears in the log as pushed
    if grep -qF "factory/$branch" "$log_file" 2>/dev/null || grep -qF "$branch" "$log_file" 2>/dev/null; then
      local current_head
      current_head="$(git -C "$SOURCE_REPO" rev-parse "$branch" 2>/dev/null || true)"
      if [[ -n "$current_head" ]]; then
        record_attempt "$issue" "$current_head"
      fi
    fi
  done < <(awk -F'\t' 'NR>1' "$LEDGER" 2>/dev/null)
}

report_counts() {
  local open_prs open_issues pending_campaign active_claims
  open_prs="$(gh pr list --repo "$REPOSITORY" --state open --limit 1000 --json number --jq 'length' 2>/dev/null || printf '?')"
  open_issues="$(gh issue list --repo "$REPOSITORY" --state open --limit 1000 --json number --jq 'length' 2>/dev/null || printf '?')"
  pending_campaign="$(gh issue list --repo "$REPOSITORY" --state open --limit 1000 --label ralph-task --label ralph-status:pending --json number --jq 'length' 2>/dev/null || printf '?')"
  active_claims="$(awk -F'\t' 'NR>1 && $8!="released" && $8!="merged"' "$LEDGER" 2>/dev/null | wc -l)"
  printf '  GitHub queue: %s open PR(s), %s open issue(s), %s pending, %s ledger claim(s)\n' \
    "$open_prs" "$open_issues" "$pending_campaign" "$active_claims"
}
