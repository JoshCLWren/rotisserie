#!/usr/bin/env bash
# Exact retry-generation fields for a trusted claim release.
#
# Worker wrappers source this from the trusted main checkout, before any PR
# branch is checked out, so a stale or hostile branch cannot change how retry
# evidence is pinned. Split out of free-model-factory-worker-primitives.sh,
# which may only shrink (cap derived from the base ref; see
# scripts/check_file_size.py).
#
# A no-diff or review-failure marker is only trustworthy evidence when it names
# the current commit it is about. A head-change diagnosis therefore pins the head
# the review compared (EXPECTED_HEAD), never the live head: evidence recorded at
# the previous head can never suppress the genuinely new one, while a diagnosis
# reported against the current head stays bounded on that head.

pr_agent_failure_reason() {
  # A PR-mode agent that exits non-zero failed either the review it was given
  # or the repair it was given. Report the stage truthfully so operators and
  # the console do not read a failed repair as a failed review.
  if [[ "${1:-}" == 'factory:review' ]]; then
    printf '%s' 'review-agent-failed'
  else
    printf '%s' 'repair-agent-failed'
  fi
}

pr_no_diff_generation_fields() {
  local number="$1" stage="$2" prefer_live="${3:-0}" prefer_expected="${4:-0}"
  local sha="" conflicted=0 meta='{}' mergeable='' merge_state=''
  if [[ "$prefer_expected" == 1 ]]; then
    sha="${EXPECTED_HEAD:-}"
  elif [[ "$prefer_live" != 1 ]]; then
    if [[ -n "${PR_HEAD_REPOSITORY:-}" && "$PR_HEAD_REPOSITORY" != "${GITHUB_REPOSITORY:-}" ]]; then
      sha="${EXPECTED_HEAD:-}"
    else
      sha="$(git rev-parse HEAD 2>/dev/null || true)"
    fi
  fi
  meta="$(gh pr view "$number" --json headRefOid,mergeable,mergeStateStatus 2>/dev/null || true)"
  [[ -n "$meta" ]] || meta='{}'
  if [[ ! "$sha" =~ ^[0-9a-fA-F]{7,40}$ ]]; then
    # A head-change diagnosis has no trustworthy live fallback: pinning the
    # new head would wrongly suppress the genuinely changed one.
    [[ "$prefer_expected" != 1 ]] || return 1
    sha="$(jq -r '.headRefOid // empty' <<<"$meta" 2>/dev/null || true)"
  fi
  mergeable="$(jq -r '.mergeable // empty' <<<"$meta" 2>/dev/null || true)"
  merge_state="$(jq -r '.mergeStateStatus // empty' <<<"$meta" 2>/dev/null || true)"
  mergeable="${mergeable^^}"
  merge_state="${merge_state^^}"
  if [[ "$mergeable" == 'CONFLICTING' || "$merge_state" == 'DIRTY' ]]; then
    conflicted=1
  fi
  if [[ ! "$sha" =~ ^[0-9a-fA-F]{7,40}$ ]]; then
    return 1
  fi
  printf ':sha=%s:stage=%s:conflicted=%s' "${sha,,}" "$stage" "$conflicted"
}
