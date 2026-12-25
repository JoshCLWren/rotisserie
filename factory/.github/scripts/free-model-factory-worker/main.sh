#!/usr/bin/env bash
# Assigned-work main flow (sourced last by the entry) — split from free-model-factory-worker.sh (sourced by the entry loader; do not run directly).
# New functions for this area belong in a new file in this directory.


agent_attempt=1
agent_status=0
transient_failure=0
FAST_FAILOVER_SECONDS="${FACTORY_FAST_FAILOVER_SECONDS:-180}"
while :; do
  factory_inference_jitter
  if [[ "$FACTORY_REDLINE_ATTEMPT" != 1 ]]; then
    log "FACTORY_EXECUTION_CANDIDATE: source=$SOURCE model=$MODEL runtime=$RUNTIME_MODEL"; mark_worker_via_task
  fi
  : > "/tmp/opencode-factory-${WORKER}.log"
  attempt_started_at="$SECONDS"
  set +e
  run_agent "$MODE" "$NUMBER" "$agent_timeout"
  agent_status=$?
  set -e
  attempt_elapsed=$((SECONDS - attempt_started_at))
  log "agent exit status ${agent_status} for ${MODE} #${NUMBER}"
  if (( agent_status == 0 )) && zero_exit_provider_refusal "$attempt_elapsed"; then
    log "agent exited 0 after a provider account refusal; treating it as a provider failure"
    agent_status=1
  fi

  if (( agent_status == 0 )); then
    # Earlier failed candidates must never poison the terminal outcome.
    rm -f "$TERMINAL_OUTCOME_FILE"
    transient_failure=0
    if no_change_failover_eligible; then
      log "FACTORY_NO_CHANGE_FAILOVER: source=$SOURCE model=$MODEL made no change to ${MODE} #${NUMBER}; trying the next model in this run"
      attempted_pairs+=("$(jq -nc --arg source "$SOURCE" --arg model "$MODEL" '[$source,$model]')")
      if select_next_eligible_model; then
        agent_attempt=1
        available="$(remaining)"
        agent_timeout=$((available - 240 - FAST_CHECK_RESERVE_SECONDS))
        (( agent_timeout >= 300 )) && continue
      fi
    fi
    break
  fi
  # The actual inference failed. For model-scoped provider failures, advance
  # through *all* discovered eligible models, not the same pinned model twice.
  # Never reassign a claimed issue/PR or discard changes already checkpointed.
  record_agent_failure_outcome "$agent_status"
  failure_class="$(cut -f1 "$TERMINAL_OUTCOME_FILE")"
  # An agent that exits non-zero within the first minutes, edits nothing and
  # leaves no narrower evidence never started real work: the candidate's
  # inference call failed. Treat it as a model-scoped provider failure so the
  # same lease advances to the next eligible pair instead of being released.
  if [[ "$failure_class" == unknown_failure ]] && (( attempt_elapsed < FAST_FAILOVER_SECONDS )) \
    && [[ -z "$(git status --porcelain)" ]] && (( agent_status != 124 )); then
    record_terminal_outcome provider_failure "candidate exited ${agent_status} after ${attempt_elapsed}s without edits or narrower evidence"
    failure_class=provider_failure
  fi
  if [[ "$SOURCE" != omniroute-free && "${FACTORY_FORK_STATIC_REVIEW:-0}" != 1 ]]; then
    case "$failure_class" in
      provider_quota|provider_throttle|provider_failure|model_unavailable|model_retired_410|model_policy_violation)
        if [[ -z "$(git status --porcelain)" ]] && (( $(remaining) > 540 )); then
          attempted_pairs+=("$(jq -nc --arg source "$SOURCE" --arg model "$MODEL" '[$source,$model]')")
          trip_exhausted_capacity "$SOURCE" "$MODEL" "$failure_class" "$attempt_elapsed"
          if ! record_model_failover_failure "$SOURCE" "$MODEL" "$failure_class" "$failure_scope"; then
            record_terminal_outcome control_plane_failure "failed to persist exact attempt before failover"
            break
          fi
          if select_next_eligible_model; then
            agent_attempt=1
            available="$(remaining)"
            agent_timeout=$((available - 240 - FAST_CHECK_RESERVE_SECONDS))
            (( agent_timeout >= 300 )) || break
            continue
          fi
          record_exhausted_capacity
        fi
        break
        ;;
    esac
  fi
  if ! is_transient_agent_failure "$agent_status"; then
    transient_failure=0
    break
  fi

  transient_failure=1
  log 'Non-attributable transient interruption; bounded retry of this model only'
  [[ -z "$(git status --porcelain)" ]] || break
  (( agent_attempt < MAX_AGENT_ATTEMPTS )) || break
  (( $(remaining) > 540 )) || break

  # Exponential retry delay, bounded by both the session and a ten-minute
  # maximum. Never retry after dirty worktree changes or exhausted budget.
  backoff_factor=$((1 << (agent_attempt - 1)))
  sleep_for=$(( TRANSIENT_BACKOFF_SECONDS * backoff_factor ))
  (( sleep_for > 600 )) && sleep_for=600
  max_sleep=$(( $(remaining) - 540 ))
  (( sleep_for > max_sleep )) && sleep_for="$max_sleep"
  (( sleep_for > 0 )) && sleep "$sleep_for"
  agent_attempt=$((agent_attempt + 1))
  available="$(remaining)"
  agent_timeout=$((available - 240 - FAST_CHECK_RESERVE_SECONDS))
  (( agent_timeout >= 300 )) || break
done
[[ "${FACTORY_SPLIT:-0}" != 1 ]] || { source "$(dirname "${BASH_SOURCE[0]}")/../factory-split-worker.sh"; factory_finish_split; exit 0; }

# Flush pending model edits before checks while keeping periodic protection for the
# optional correction run; EXIT performs the final snapshot on other handoff paths.
[[ -z "$CHECKPOINT_PID" ]] || kill -USR2 "$CHECKPOINT_PID" 2>/dev/null || true

# Flush synchronously and adopt the saved parent chain before overlap detection.
# EXPECTED_HEAD stays the initial base so validation covers the entire attempt.
stop_work_checkpoint
if ! adopt_persisted_work; then
  record_terminal_outcome control_plane_failure 'persisted ancestry moved; work retained'
  exit 2
fi; [[ "$MODE" != 'pr' || "${ASSIGNED_PR_STAGE:-}" != 'factory:review' ]] || factory_discard_review_lane_edits "$EXPECTED_HEAD" || true

if [[ "$MODE" == issue ]] && ! redirect_issue_to_overlapping_pr "$NUMBER"; then
  record_terminal_outcome control_plane_failure 'overlapping PR is owned, unreadable, or needs conflict recovery; no duplicate opened'
  exit 2
fi

if [[ "$MODE" == 'pr' ]]; then
  pr_lifecycle="$(gh api "repos/${GITHUB_REPOSITORY}/pulls/${NUMBER}" 2>/dev/null || true)"
  if [[ -n "$pr_lifecycle" ]]; then
    pr_state="$(jq -r '.state // empty' <<< "$pr_lifecycle")"
    merged_at="$(jq -r '.merged_at // empty' <<< "$pr_lifecycle")"
    observed_head="$(jq -r '.head.sha // empty' <<< "$pr_lifecycle")"
    if [[ -n "$merged_at" ]]; then
      if [[ "$observed_head" == "$EXPECTED_HEAD" ]]; then
        log "factory_work_result_merged: PR #${NUMBER} merged at reviewed head ${EXPECTED_HEAD} during worker execution; skipping review controller"
        record_terminal_outcome success "PR #${NUMBER} merged at the reviewed head during worker execution"
        exit 0
      fi
      log "control_plane_failure: PR #${NUMBER} merged after its reviewed head changed from ${EXPECTED_HEAD} to ${observed_head}"
      record_terminal_outcome control_plane_failure "PR #${NUMBER} merged after reviewed head changed"
      exit 2
    fi
    if [[ "$pr_state" != 'open' ]]; then
      log "control_plane_failure: PR #${NUMBER} closed before trusted review-controller handoff"
      record_terminal_outcome control_plane_failure "PR #${NUMBER} closed before trusted review-controller handoff"
      exit 2
    fi
  fi
fi

if [[ "$MODE" == 'issue' ]]; then
  if pr="$(persist_issue_pr "$NUMBER" "$BRANCH")"; then
    if ! record_pr_provenance "$pr" "$NUMBER"; then
      log "PR #${pr} provenance needs reconciliation; preserving the work PR"
      release_target "$pr" factory:changes-requested provenance-incomplete pr || true
      record_terminal_outcome control_plane_failure "PR #${pr} could not prove durable issue assignment provenance"
      log "assignment complete; remaining budget $(remaining)s"
      exit 0
    fi
    replace_labels "$pr" "$OWNER" 'factory:review'
    # The controller records this producer against the exact head it just
    # created so a later repair cannot make it an eligible reviewer. A newly
    # created PR is unlabeled, and record_contribution refuses anything that is
    # not a factory pull request, so this must follow the label write.
    record_head_contribution "$pr" 'pr-opened-handoff' || true
    log "opened/updated PR #${pr} for issue #${NUMBER}"
    release_target "$NUMBER" 'factory:review' 'pr-opened-handoff' 'issue'
    release_target "$pr" 'factory:review' 'pr-opened-handoff' 'pr'
    # Trusted markers above stay on github-actions[bot]. Worker 48 may add a
    # separate plain-prose handoff as its App (#3135); others post nothing.
    mark_worker_via "$pr"
    post_readable_handoff implementation "$pr" "$(git rev-parse HEAD)" "Opened from issue #${NUMBER}."
    record_terminal_outcome success "issue #${NUMBER} produced PR #${pr} and handed it to review"
    discard_delivered_checkpoint "$pr"
  elif [[ -n "${CHECKPOINT_REF_FILE:-}" && -s "$CHECKPOINT_REF_FILE" ]]; then
    record_terminal_outcome work_failure "issue #${NUMBER} work is preserved; final validation/delivery failed"
  elif (( transient_failure == 1 )); then
    log "issue #${NUMBER} produced no changes because the model was interrupted; releasing the lease"
    release_target "$NUMBER" 'factory:building' 'transient-model-interruption' 'issue'
  elif (( agent_status != 0 )); then
    # The trusted loop already recorded the terminal class, including any
    # exhausted failover or failure to persist its exact attempt. Do not
    # reclassify from agent output, or charge infrastructure to the issue.
    failure_class="$(cut -f1 "$TERMINAL_OUTCOME_FILE" 2>/dev/null || true)"
    case "$failure_class" in
      work_failure|unknown_failure) release_reason=agent-failed-handoff ;;
      provider_quota|provider_throttle|provider_failure|model_unavailable|model_retired_410|model_policy_violation|environment_failure|control_plane_failure|agent_timeout)
        release_reason=non-attributable-failure-handoff ;;
      *)
        record_terminal_outcome control_plane_failure 'missing or invalid recorded terminal failure class'
        release_reason=non-attributable-failure-handoff ;;
    esac
    log "issue #${NUMBER} agent failed without persisted changes; releasing the lease ($release_reason)"
    release_target "$NUMBER" 'factory:building' "$release_reason" 'issue'
  else
    log "issue #${NUMBER} produced no persisted change; releasing the lease for another worker/model attempt"
    release_target "$NUMBER" 'factory:building' 'no-persisted-change-handoff' 'issue'
    record_terminal_outcome no_work "issue #${NUMBER} produced no persisted change"
  fi
  log "assignment complete; remaining budget $(remaining)s"
  exit 0
fi

if persist_pr_changes "$NUMBER" "$BRANCH"; then
  log "pushed repairs to PR #${NUMBER}; recording contributor provenance"
  record_head_contribution "$NUMBER" 'repairs-pushed-handoff' || true
  pushed_stage='factory:review'
  pushed_reason='repairs-pushed-handoff'
  if greptile_outcome_gate "$(git rev-parse HEAD)"; then
    log "greptile outcome gate clear for PR #${NUMBER}: ${GREPTILE_GATE_DETAIL}"
  else
    # Pushed, but an open Greptile finding has no recorded outcome (or new
    # findings arrived): re-dispatch for repair instead of review.
    log "greptile outcome gate ${GREPTILE_GATE_STATUS} for PR #${NUMBER}: ${GREPTILE_GATE_DETAIL}; releasing as factory:changes-requested"
    pushed_stage='factory:changes-requested'
    pushed_reason='repairs-pushed-greptile-findings-open'
  fi
  log "pushed repairs to PR #${NUMBER}; handing it to the merge controller as ${pushed_stage}"
  release_pr_and_issue "$NUMBER" "$BRANCH" "$pushed_stage" "$pushed_reason"
  mark_worker_via "$NUMBER"
  post_readable_handoff repair "$NUMBER" "$(git rev-parse HEAD)" "Repairs were pushed and the lease was released for independent review."
  record_terminal_outcome success "PR #${NUMBER} repairs were persisted and handed to review"
  discard_delivered_checkpoint "$NUMBER"
  log "assignment complete; remaining budget $(remaining)s"
  exit 0
fi

if (( transient_failure == 1 )); then
  release_pr_and_issue "$NUMBER" "$BRANCH" "$ASSIGNED_PR_STAGE" 'transient-model-interruption'
  record_agent_failure_outcome "$agent_status"
  log "assignment complete; remaining budget $(remaining)s"
  exit 0
fi

if (( agent_status != 0 )); then
  # Mirror issue mode: a provider/infrastructure refusal says nothing about
  # this PR's code, so it must not record a bounded review-agent-failed
  # retry marker against the exact head. Only work/unknown failures do.
  failure_class="$(cut -f1 "$TERMINAL_OUTCOME_FILE" 2>/dev/null || true)"
  case "$failure_class" in
    provider_quota|provider_throttle|provider_failure|model_unavailable|model_retired_410|model_policy_violation|environment_failure|control_plane_failure|agent_timeout)
      release_reason=non-attributable-failure-handoff ;;
    *) release_reason="$(pr_agent_failure_reason "$ASSIGNED_PR_STAGE")" ;;
  esac
  release_pr_and_issue "$NUMBER" "$BRANCH" "$ASSIGNED_PR_STAGE" "$release_reason"
  record_agent_failure_outcome "$agent_status"
  log "assignment complete; remaining budget $(remaining)s"
  exit 0
fi

if [[ -n "$FACTORY_PUSH_BLOCKED_REASON" && "$ASSIGNED_PR_STAGE" != 'factory:review' ]]; then
  release_pr_and_issue "$NUMBER" "$BRANCH" factory:changes-requested failed-validation
  record_terminal_outcome work_failure "PR #${NUMBER} failed trusted checks; work retained"
  exit 0
fi

if [[ "$ASSIGNED_PR_STAGE" != 'factory:review' ]]; then
  repair_log="/tmp/opencode-factory-${WORKER}.log"
  repair_verdict="$(factory_extract_semantic_verdict "$repair_log" || true)"
  if [[ "$repair_verdict" == 'approve' && -n "$FACTORY_PUSH_BLOCKED_REASON" ]]; then
    log "repair attempt for PR #${NUMBER} reported ready but its edits were not pushed (${FACTORY_PUSH_BLOCKED_REASON}); preserving ${ASSIGNED_PR_STAGE}"
    release_pr_and_issue "$NUMBER" "$BRANCH" "$ASSIGNED_PR_STAGE" "repair-${FACTORY_PUSH_BLOCKED_REASON}"
    record_terminal_outcome work_failure "repair attempt for PR #${NUMBER} failed pre-push fast checks"
  elif [[ "$repair_verdict" == 'approve' ]] && ! greptile_outcome_gate ''; then
    log "repair attempt for PR #${NUMBER} reported ready but the greptile outcome gate is ${GREPTILE_GATE_STATUS}: ${GREPTILE_GATE_DETAIL}; preserving ${ASSIGNED_PR_STAGE}"
    release_pr_and_issue "$NUMBER" "$BRANCH" "$ASSIGNED_PR_STAGE" "repair-greptile-gate-${GREPTILE_GATE_STATUS}"
    record_terminal_outcome no_work "repair attempt for PR #${NUMBER} left Greptile findings without outcomes"
  elif [[ "$repair_verdict" == 'approve' ]]; then
    log "repair attempt for PR #${NUMBER} found no persisted change and reports ready; handing off for independent review"
    release_pr_and_issue "$NUMBER" "$BRANCH" 'factory:review' 'repair-no-change-ready-handoff'
    record_terminal_outcome no_work "repair attempt for PR #${NUMBER} required no persisted change and handed off for review"
  else
    # Still post any outcomes (e.g. rebuttals) the agent recorded.
    greptile_outcome_gate '' || true
    log "repair attempt for PR #${NUMBER} produced no persisted change; preserving ${ASSIGNED_PR_STAGE} without invoking the review controller"
    release_pr_and_issue "$NUMBER" "$BRANCH" "$ASSIGNED_PR_STAGE" 'repair-no-persisted-change-handoff'
    record_terminal_outcome no_work "repair attempt for PR #${NUMBER} produced no persisted change"
  fi
  log "assignment complete; remaining budget $(remaining)s"
  exit 0
fi

review_log="/tmp/opencode-factory-${WORKER}.log"
sanitized_review_log="/tmp/opencode-factory-${WORKER}.sanitized.log"
factory_sanitize_review_log "$review_log" "$sanitized_review_log"
# Read the authoritative diff and record a compact proof, never its body.
# Appended source previously evicted semantic findings from the controller's
# bounded excerpt, turning legitimate REPAIR verdicts into useless handoffs.
# A failed diff read must not masquerade as inspection evidence.
diff_evidence=''
if gh pr diff "$NUMBER" >/dev/null; then
  diff_evidence="gh pr diff ${NUMBER}"
# GitHub refuses diffs over 300 files (HTTP 406); its file listing covers 3000.
elif gh api "repos/${GITHUB_REPOSITORY}/pulls/${NUMBER}/files" --paginate --jq '.[].filename' >/dev/null; then
  diff_evidence="gh api repos/${GITHUB_REPOSITORY}/pulls/${NUMBER}/files"
  log "PR #${NUMBER} diff is too large for gh pr diff; inspected its file listing instead"
fi
if [[ -z "$diff_evidence" ]]; then
  log "control_plane_failure: authoritative diff read failed for PR #${NUMBER}"
  release_pr_and_issue "$NUMBER" "$BRANCH" 'factory:review' 'authoritative-diff-read-failed'
  record_terminal_outcome control_plane_failure "PR #${NUMBER} diff inspection unavailable"
  exit 2
fi
{
  printf '\n# %s-factory-authoritative-diff-evidence\n' "${FACTORY_MARKER_PREFIX:?}"
  printf '%s\n' "$diff_evidence"
} >> "$sanitized_review_log"
# Retain the terminal token for diagnostics; the merge controller remains the
# only component authorized to decide whether a PR can merge.
last_token="$(factory_terminal_marker "$review_log" || true)"
log "agent terminal token for PR #${NUMBER}: ${last_token:-none}"

current_head="$(gh pr view "$NUMBER" --json headRefOid --jq .headRefOid 2>/dev/null || true)"
snapshot_failure="$(review_snapshot_failure_reason "$current_head" "$EXPECTED_HEAD" "$NUMBER")"
if [[ -n "$snapshot_failure" ]]; then
  log "${FACTORY_SEMANTIC_STATUS_HEAD_CHANGED}: PR #${NUMBER} review invalidated (expected ${EXPECTED_HEAD}, observed ${current_head:-unavailable}, or lease revoked)"
  # A revoked lease belongs to its new owner; never release that worker.
  if [[ "$snapshot_failure" != semantic-review-lease-lost ]]; then
    release_pr_and_issue "$NUMBER" "$BRANCH" 'factory:review' "$snapshot_failure"
  fi
  record_terminal_outcome control_plane_failure "PR #${NUMBER} head or lease changed during semantic review"
  exit 0
fi

if factory_review_has_conflicting_terminal_markers "$review_log"; then
  log "${FACTORY_SEMANTIC_STATUS_CONFLICTING}: PR #${NUMBER} emitted contradictory semantic markers"
  release_pr_and_issue "$NUMBER" "$BRANCH" 'factory:review' 'conflicting-semantic-verdict'
  record_terminal_outcome work_failure "PR #${NUMBER} semantic review emitted contradictory terminal markers"
  exit 0
fi

# Line-anchored findings decide the verdict; no parseable record is a failed run.
verdict="$(factory_line_review_verdict "$sanitized_review_log" "$NUMBER" "$EXPECTED_HEAD")" || verdict=''
line_review_verdict="$verdict"
acceptance_policy="$(dirname "$TRUSTED_REVIEW_CONTROLLER")/factory_issue_acceptance.py"
# Obtain the trusted linked-issue rubric before checking primary evidence.
# A parseable report with only A1 is not a complete acceptance report.
acceptance_mission="$(factory_issue_acceptance_mission "$NUMBER" "$EXPECTED_HEAD")"
if [[ "$verdict" == 'approve' ]] \
  && ! factory_has_acceptance_report "$sanitized_review_log" "$acceptance_policy" "$acceptance_mission"; then
  log "review findings approve without a parseable acceptance report; requesting bounded evidence recovery"
  verdict=''
fi
recovery_attempted=0
recovery_status=0

# Fork reviews run tool-free from a data snapshot. The recovery pass starts a
# normal tool-enabled agent in this credentialed checkout, so it must never run
# for a fork: a prompt-injected contributor could otherwise fetch and execute
# its own branch here. A missing fork verdict is released for re-dispatch.
if [[ -z "$verdict" ]] && [[ "$SOURCE" != 'kilo-auto' ]] \
  && [[ "${FACTORY_FORK_STATIC_REVIEW:-0}" != 1 ]] \
  && factory_review_deserves_verdict_recovery "$line_review_verdict" "$sanitized_review_log" "$NUMBER" "$EXPECTED_HEAD"; then
  recovery_attempted=1
  recovery_log="/tmp/opencode-factory-${WORKER}-verdict-recovery.log"
  # Recovery is records-only over the first pass's output (no second review),
  # so a short cap suffices; the old from-scratch re-review timed out at 600s
  # (exit 124) on READY reviews that merely lacked machine records.
  recovery_timeout=240
  available="$(remaining)"
  (( recovery_timeout > available - 45 )) && recovery_timeout=$((available - 45))

  if (( recovery_timeout >= 20 )); then
    log "semantic review needs a verdict or acceptance report; attempting one bounded same-session evidence recovery"
    recovery_status=0
    factory_recover_semantic_verdict "$RUNTIME_MODEL" "$GITHUB_WORKSPACE" "$recovery_timeout" "$recovery_log" \
      "$NUMBER" "$EXPECTED_HEAD" "$acceptance_mission" "$sanitized_review_log" || recovery_status=$?

    current_head="$(gh pr view "$NUMBER" --json headRefOid --jq .headRefOid 2>/dev/null || true)"
    snapshot_failure="$(review_snapshot_failure_reason "$current_head" "$EXPECTED_HEAD" "$NUMBER")"
    if [[ -n "$snapshot_failure" ]]; then
      log "${FACTORY_SEMANTIC_STATUS_HEAD_CHANGED}: PR #${NUMBER} recovery invalidated (expected ${EXPECTED_HEAD}, observed ${current_head:-unavailable}, or lease revoked)"
      # A revoked lease belongs to its new owner; never release that worker.
      if [[ "$snapshot_failure" != semantic-review-lease-lost ]]; then
        release_pr_and_issue "$NUMBER" "$BRANCH" 'factory:review' "$snapshot_failure"
      fi
      record_terminal_outcome control_plane_failure "PR #${NUMBER} head or lease changed during semantic verdict recovery"
      exit 0
    fi

    if (( recovery_status == 0 )); then
      sanitized_recovery_log="/tmp/opencode-factory-${WORKER}-verdict-recovery.sanitized.log"
      factory_sanitize_review_log "$recovery_log" "$sanitized_recovery_log"
      if factory_review_has_conflicting_terminal_markers "$sanitized_recovery_log"; then
        recovered_verdict=''
        log "${FACTORY_SEMANTIC_STATUS_RECOVERY_FAILED}: recovery returned contradictory terminal markers"
      else
        recovered_verdict="$(factory_recovery_verdict \
          "$sanitized_review_log" "$sanitized_recovery_log" "$NUMBER" "$EXPECTED_HEAD" \
          "$TRUSTED_REVIEW_CONTROLLER" "$acceptance_policy" "$acceptance_mission" || true)"
        if [[ -n "$recovered_verdict" ]]; then
          verdict="$recovered_verdict"
          log "${FACTORY_SEMANTIC_STATUS_RECOVERED}: recovered ${recovered_verdict} from a structured current-head record for PR #${NUMBER}"
        else
          log "${FACTORY_SEMANTIC_STATUS_RECOVERY_FAILED}: recovery did not produce a structured current-head verdict"
        fi
      fi
    else
      log "${FACTORY_SEMANTIC_STATUS_RECOVERY_FAILED}: same-session recovery exited ${recovery_status}"
    fi
  fi
fi

if [[ -z "$verdict" ]]; then
  if (( recovery_attempted == 1 )); then
    semantic_status="$FACTORY_SEMANTIC_STATUS_RECOVERY_FAILED"
    release_reason='semantic-review-recovery-failed'
  else
    semantic_status="$FACTORY_SEMANTIC_STATUS_MISSING"
    release_reason='missing-semantic-verdict'
  fi
  log "${semantic_status}: review model did not produce an authoritative terminal verdict for PR #${NUMBER}"

  diagnostic="$(mktemp /tmp/factory-semantic-diagnostic.XXXXXX.md)"
  {
    printf '<!-- %s-factory-semantic-diagnostic:v1 -->\n' "${FACTORY_MARKER_PREFIX:?}"
    printf '### Factory semantic review diagnostic\n\n'
    printf 'Status: `%s`  \n' "$semantic_status"
    printf 'Factory: `%s`  \n' "$WORKER"
    printf 'Run: `%s`  \n' "${GITHUB_RUN_ID:-unknown}"
    printf 'Reviewed head: `%s`\n\n' "$EXPECTED_HEAD"
    printf '<details><summary>Sanitized review tail</summary>\n\n```text\n'
    tail -n 120 "$sanitized_review_log"
    printf '\n```\n</details>\n'
  } > "$diagnostic"
  gh issue comment "$NUMBER" --body-file "$diagnostic" >/dev/null 2>&1 || true
  release_pr_and_issue "$NUMBER" "$BRANCH" 'factory:review' "$release_reason"
  record_terminal_outcome work_failure "PR #${NUMBER} semantic review did not produce an authoritative terminal verdict"
  log "assignment complete; remaining budget $(remaining)s"
  exit 0
fi

# Wrapper gates on approval. A push blocked by the fast checks, or an open
# Greptile finding without a recorded outcome, can never be declared ready.
if [[ "$verdict" == 'approve' && -n "$FACTORY_PUSH_BLOCKED_REASON" ]]; then
  log "downgrading approval for PR #${NUMBER}: the agent's edits were not pushed (${FACTORY_PUSH_BLOCKED_REASON})"
  append_wrapper_gate_reason "the agent edited the branch but its diff failed the pre-push fast checks and was not pushed (see the fast-check comment)."
  verdict='repair'
elif [[ "$verdict" == 'approve' ]] && ! greptile_outcome_gate ''; then
  case "$GREPTILE_GATE_STATUS" in
    new-findings)
      log "greptile outcome gate: ${GREPTILE_GATE_DETAIL}; releasing PR #${NUMBER} for re-dispatch instead of declaring ready"
      release_pr_and_issue "$NUMBER" "$BRANCH" 'factory:changes-requested' 'new-greptile-findings-during-run'
      record_terminal_outcome no_work "PR #${NUMBER} received new Greptile findings during the review run"
      log "assignment complete; remaining budget $(remaining)s"
      exit 0
      ;;
    unknown)
      log "greptile outcome gate: ${GREPTILE_GATE_DETAIL}; releasing PR #${NUMBER} for another review attempt"
      release_pr_and_issue "$NUMBER" "$BRANCH" 'factory:review' 'greptile-findings-fetch-failed'
      record_terminal_outcome control_plane_failure "PR #${NUMBER} Greptile findings could not be fetched before the gate"
      log "assignment complete; remaining budget $(remaining)s"
      exit 0
      ;;
  esac
  log "downgrading approval for PR #${NUMBER}: ${GREPTILE_GATE_DETAIL}"
  append_wrapper_gate_reason "${GREPTILE_GATE_DETAIL}"
  verdict='repair'
elif [[ "$verdict" != 'approve' ]]; then
  # Post any outcomes the agent recorded even when it did not approve.
  greptile_outcome_gate '' || true
fi

case "$verdict" in
  approve) semantic_status="$FACTORY_SEMANTIC_STATUS_APPROVED" ;;
  repair|reject) semantic_status="$FACTORY_SEMANTIC_STATUS_BLOCKED" ;;
  *) semantic_status="$FACTORY_SEMANTIC_STATUS_MISSING" ;;
esac
log "${semantic_status}: submitting ${verdict} semantic verdict for PR #${NUMBER} at reviewed head ${EXPECTED_HEAD}"
set +e
python3 "$TRUSTED_REVIEW_CONTROLLER" review \
  --worker "$WORKER" \
  --pr "$NUMBER" \
  --reviewed-head "$EXPECTED_HEAD" \
  --verdict "$verdict" \
  --review-log "$sanitized_review_log"
controller_status=$?
set -e
if (( controller_status != 0 )); then
  record_terminal_outcome control_plane_failure "trusted review controller failed for PR #${NUMBER} with exit status ${controller_status}"
  exit "$controller_status"
fi
# Trusted review marker/comment stayed on github-actions[bot] above. Worker 48
# may additionally post a plain-prose review handoff as its App. Never widen
# TRUSTED_FACTORY_APP_SLUGS and never pass the App token into the controller.
mark_worker_via "$NUMBER"
post_readable_handoff review "$NUMBER" "$EXPECTED_HEAD" "Semantic verdict: ${verdict}."
record_terminal_outcome success "PR #${NUMBER} semantic verdict completed through the trusted review controller"

log "assignment complete; remaining budget $(remaining)s"
