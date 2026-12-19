#!/usr/bin/env bash
# Greptile outcomes and controller assignment — split from free-model-factory-worker.sh (sourced by the entry loader; do not run directly).
# New functions for this area belong in a new file in this directory.


# Trusted Greptile outcome gate. Runs after the agent, right before any ready or
# review handoff:
#   1. rebuilds the findings file and the open Greptile findings from a fresh,
#      complete fetch (fail closed when the fetch is incomplete);
#   2. validates the agent's per-finding outcome file against them and posts
#      each valid outcome as a reply on its thread (idempotent; never resolves);
#   3. compares against the snapshot taken when the mission was built, so
#      findings that arrived during the run are never declared ready.
# $1 is the SHA this run pushed ("" when nothing was pushed). Sets
# GREPTILE_GATE_STATUS (clear|blocked|unknown|new-findings) and
# GREPTILE_GATE_DETAIL. Returns 0 only for clear.
greptile_outcome_gate() {
  local pushed="${1:-}" head findings validation valid new_ids reply_status=0
  findings="/tmp/factory-review-findings-${WORKER}-pr${NUMBER}.md"
  head="$(git rev-parse HEAD)"
  # Fork reviews run data-only from trusted main, so HEAD is main, not the
  # reviewed contributor head. Gate findings and outcome replies against the
  # exact reviewed head instead.
  if [[ "${FACTORY_FORK_STATIC_REVIEW:-0}" == 1 && -n "${EXPECTED_HEAD:-}" ]]; then
    head="$EXPECTED_HEAD"
  fi
  GREPTILE_GATE_STATUS='unknown'
  GREPTILE_GATE_DETAIL='open Greptile findings could not be fetched completely (fail closed)'
  factory_collect_review_findings "$NUMBER" "$head" "$findings" || true
  jq -e 'type == "array"' "${findings}.open.json" >/dev/null 2>&1 || return 1
  validation="$(factory_validate_greptile_outcomes "${findings}.open.json" "$(factory_greptile_outcomes_path)" "$pushed")" || true
  if [[ -z "$validation" ]]; then
    GREPTILE_GATE_DETAIL='Greptile outcome file could not be validated'
    return 1
  fi
  valid="$(jq -c '.valid' <<< "$validation")"
  if [[ "$valid" != '[]' ]] && ! factory_post_greptile_outcome_replies "$valid" "$head" "${findings}.threads.json"; then
    reply_status=1
  fi
  new_ids=''
  if [[ -f "${findings}.open-before.json" ]]; then
    new_ids="$(jq -rn --slurpfile now "${findings}.open.json" --slurpfile before "${findings}.open-before.json" \
      '([$now[0][].id] - [$before[0][].id]) | join(", ")' 2>/dev/null || true)"
  fi
  if [[ -n "$new_ids" ]]; then
    GREPTILE_GATE_STATUS='new-findings'
    GREPTILE_GATE_DETAIL="new Greptile findings arrived during this run: ${new_ids}"
    return 1
  fi
  GREPTILE_GATE_STATUS='blocked'
  if ! jq -e '(.missing | length) == 0 and (.invalid | length) == 0' <<< "$validation" >/dev/null; then
    GREPTILE_GATE_DETAIL="open Greptile findings without a valid outcome: $(jq -r '
      ([.missing[] | "\(.) (missing)"] + [.invalid[] | "\(.thread_id) (\(.reason))"]) | join("; ")' <<< "$validation")"
    return 1
  fi
  if (( reply_status != 0 )); then
    GREPTILE_GATE_DETAIL='posting a Greptile outcome reply failed'
    return 1
  fi
  GREPTILE_GATE_STATUS='clear'
  GREPTILE_GATE_DETAIL="$(jq -r '"\(.valid | length) Greptile outcome(s) recorded"' <<< "$validation")"
  return 0
}

review_snapshot_failure_reason() {
  local observed="$1" expected="$2" pr="$3"
  if [[ -z "$observed" ]]; then
    printf '%s' 'semantic-review-head-read-failed'
  elif [[ "$observed" != "$expected" ]]; then
    printf '%s' 'semantic-review-head-changed'
  elif ! current_owner_is_self "$pr"; then
    printf '%s' 'semantic-review-lease-lost'
  fi
}

# Record a wrapper-gate downgrade in the review log the controller excerpts.
append_wrapper_gate_reason() {
  printf '\n# %s-factory-wrapper-gate\nThe trusted wrapper downgraded this approval to repair: %s\n' "${FACTORY_MARKER_PREFIX:?}" "$1" >> "$sanitized_review_log"
}

read_trusted_completion_decision() {
  local pr="$1" worker="$2" payload parsed action='' head=''
  JEV_ACTION=''
  JEV_ACTION_HEAD=''
  if ! payload="$(gh api --paginate "repos/${GITHUB_REPOSITORY}/issues/${pr}/comments?per_page=100" 2>/dev/null)"; then
    log "unable to read lease provenance for PR #${pr}; using generic PR mission"
    return 0
  fi
  parsed="$(jq -sr --arg worker "$worker" --arg prefix "${FACTORY_MARKER_PREFIX:?}" '
    [ .[][]?
      | select(.performed_via_github_app.slug == "github-actions")
      | .body
      | capture($prefix + "-factory-controller-claim-v1:pr-(?<pr>[0-9]+):(?<worker>[0-9]+):(?<epoch>[0-9]+)(?::source=(?<source>[a-z-]+))?(?::action=(?<action>[a-z-]+))?(?::head=(?<head>[0-9a-f]{7,40}))?")
      | select(.worker == $worker)
    ] | last // empty | [.action // "", .head // ""] | @tsv
  ' <<< "$payload" 2>/dev/null)" || true
  IFS=$'\t' read -r action head <<< "$parsed" || true
  JEV_ACTION="${action:-}"
  JEV_ACTION_HEAD="${head:-}"
  log "lease decision provenance for PR #${pr}: action=${JEV_ACTION:-none} head=${JEV_ACTION_HEAD:-none}"
}

select_controller_assignment() {
  local assignment="${FACTORY_ASSIGNMENT:-}" target
  [[ -n "$assignment" ]] || { log 'dispatcher assignment input is required'; return 3; }
  if ! jq -e --arg worker "$WORKER" '
    .worker == $worker and (.kind == "issue" or .kind == "pr")
    and (.number | type == "number" and . > 0 and floor == .)
  ' <<< "$assignment" >/dev/null; then
    log 'invalid dispatcher assignment'; return 3
  fi
  MODE="$(jq -r '.kind' <<< "$assignment")"
  NUMBER="$(jq -r '.number' <<< "$assignment")"
  target="$(gh api "repos/${GITHUB_REPOSITORY}/issues/${NUMBER}")" || return 3
  if ! jq -e --arg owner "$OWNER" '.state == "open" and ([.labels[].name] | index($owner) != null)' <<< "$target" >/dev/null; then
    log 'assigned target ownership changed'; return 3
  fi
  if [[ "$MODE" == pr ]]; then
    target="$(gh api "repos/${GITHUB_REPOSITORY}/pulls/${NUMBER}")" || return 3
    if ! jq -e --arg head "$(jq -r '.head' <<< "$assignment")" '.head.sha == $head' <<< "$target" >/dev/null; then
      log 'assigned PR head moved'; return 3
    fi
    BRANCH="$(jq -r '.head.ref' <<< "$target")"
    # The controller exports stage_of(live labels), which is null for a PR
    # the reconciler left stageless. Compare the same projection: a null
    # stage must still be stageless, never a label literally named "null".
    ASSIGNED_PR_STAGE="$(jq -r '.stage // empty' <<< "$assignment")"
    if ! jq -e --arg stage "$ASSIGNED_PR_STAGE" '
      [.labels[].name] as $labels
      | if $stage == "" then
          ($labels | map(select(IN("factory:building", "factory:review",
            "factory:changes-requested", "factory:ci", "factory:ready",
            "factory:blocked"))) | length) == 0
        else ($labels | index($stage)) != null end
    ' <<< "$target" >/dev/null; then
      log 'assigned PR stage changed'; return 3
    fi
    read_trusted_completion_decision "$NUMBER" "$WORKER"
  else
    BRANCH="factory/${WORKER}-${NUMBER}-${BRANCH_SUFFIX}"; FACTORY_SPLIT="$(jq -r 'if .action == "split" then 1 else 0 end' <<< "$assignment")"
  fi
  return 0
}
