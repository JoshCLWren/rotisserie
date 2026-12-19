#!/usr/bin/env bash
set -Eeuo pipefail

# Preserve the worker's public fail-fast contract before loading shared
# primitives. Guard tests intentionally exercise these checks in isolation.
: "${FACTORY_WORKER:?FACTORY_WORKER is required}"
: "${FACTORY_SOURCE:?FACTORY_SOURCE is required}"
: "${FACTORY_MODEL:?FACTORY_MODEL is required}"
: "${FACTORY_RUNTIME_MODEL:?FACTORY_RUNTIME_MODEL is required}"

# Keep selection/lease handoff working when GitHub's GraphQL bucket is
# exhausted: route small gh list/view reads through REST, forward the rest.
install_factory_rest_gh() {
  local real_gh shim_dir
  # Keep a real gh resolved by an outer step: PATH may already start with the
  # usage-meter shim, and re-resolving here would point the meter at itself.
  real_gh="${FACTORY_REAL_GH:-$(command -v gh)}"
  shim_dir="$(mktemp -d /tmp/factory-gh.XXXXXX)"
  cp .github/scripts/factory-gh-rest-shim.sh "$shim_dir/gh"
  chmod +x "$shim_dir/gh"
  export FACTORY_REAL_GH="$real_gh"
  export PATH="$shim_dir:$PATH"
}
install_factory_rest_gh

# Tiny bridges for harnesses extracting helpers below; primitives replace them.
stage_trusted_guard() {
  local primitives definition
  primitives="$(dirname "${WORKER:-${BASH_SOURCE[0]}}")/free-model-factory-worker-primitives.sh"
  [[ -f "$primitives" ]] || primitives="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/free-model-factory-worker-primitives.sh"
  definition="$(sed -n '/^stage_trusted_guard() {/,/^}/p' "$primitives")"
  unset -f stage_trusted_guard
  eval "$definition"
  stage_trusted_guard "$@"
}

conflict_markers_present() {
  local primitives definition
  primitives="$(dirname "${WORKER:-${BASH_SOURCE[0]}}")/free-model-factory-worker-primitives.sh"
  [[ -f "$primitives" ]] || primitives="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/free-model-factory-worker-primitives.sh"
  definition="$(sed -n '/^conflict_markers_present() {/,/^}/p' "$primitives")"
  unset -f conflict_markers_present
  eval "$definition"
  conflict_markers_present "$@"
}

branch_folded_main_commits() {
  local primitives definition
  primitives="$(dirname "${WORKER:-${BASH_SOURCE[0]}}")/free-model-factory-worker-primitives.sh"
  [[ -f "$primitives" ]] || primitives="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/free-model-factory-worker-primitives.sh"
  definition="$(sed -n '/^branch_folded_main_commits() {/,/^}/p' "$primitives")"
  unset -f branch_folded_main_commits
  eval "$definition"
  branch_folded_main_commits "$@"
}

unclean_git_state_json() {
  local primitives definition
  primitives="$(dirname "${WORKER:-${BASH_SOURCE[0]}}")/free-model-factory-worker-primitives.sh"
  [[ -f "$primitives" ]] || primitives="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/free-model-factory-worker-primitives.sh"
  definition="$(sed -n '/^unclean_git_state_json() {/,/^}/p' "$primitives")"
  unset -f unclean_git_state_json
  eval "$definition"
  unclean_git_state_json "$@"
}

# Reuse the proven persistence/guard/provider/lease primitives as a tracked
# repository file, stopping before its legacy main loop.
# NOTE: This cut is intentional. The live wrapper imports declarations only and
# drops the primitives top-level loop starting at the exact ensure_owner_label
# sentinel. Shared definitions required here must stay above that sentinel;
# changes below it are not inherited by this worker.
# shellcheck disable=SC1090  # trimmed copy of free-model-factory-worker-primitives.sh
source <(sed '/^ensure_owner_label$/,$d' .github/scripts/free-model-factory-worker-primitives.sh)
source .github/scripts/factory-semantic-verdict.sh
source .github/scripts/factory-fork-worker.sh
source .github/scripts/factory-worker-outcome.sh && source .github/scripts/factory_crash_trap.sh
source .github/scripts/factory-kilo-stage.sh

TERMINAL_OUTCOME_FILE="${RUNNER_TEMP:-/tmp}/factory-discovery-outcome"

# A runner may repeat one durable worker: clear logs so a prior failure
# cannot be misclassified as this attempt's outcome.
worker_log="/tmp/opencode-factory-${WORKER}.log"
: > "$worker_log"
rm -f \
  "/tmp/opencode-factory-${WORKER}.sanitized.log" \
  "/tmp/opencode-factory-${WORKER}-verdict-recovery.log"

# INCIDENT 2026-09-06: OmniRoute stays dark unless FACTORY_OMNIROUTE_ENABLED is on.
# Honor the kill switch here so one-var re-enable works, and install the lease-release
# trap before exiting so a dispatcher-owned omniroute-free lease is not stranded.
if [[ "${FACTORY_SOURCE}" == 'omniroute-free' ]]; then
  case "$(printf '%s' "${FACTORY_OMNIROUTE_ENABLED:-off}" | tr '[:upper:]' '[:lower:]')" in
    1|on|true|yes) ;;
    *)
      printf 'OmniRoute Entry is disabled for this incident; refusing source %s\n' "${FACTORY_SOURCE}" >&2
      trap 'release_owned_targets omniroute-disabled-incident || true' EXIT
      exit 2
      ;;
  esac
fi

# A PR branch may predate the Kilo integration entirely. Stage the backend
# runner from trusted main before any checkout so cross-worker takeover never
# executes a missing or stale branch copy, mirroring the trusted guard model.
# Stage on every lane: same-run failover can move another provider's run into Kilo.
# Semantic state transitions are more privileged than the reviewed branch.
# Copy the controller and its pure policy module from trusted main before any
# checkout_target switch so a stale or contaminated PR cannot replace the
# authority code that interprets its model verdict.
stage_trusted_review_controller() {
  # Stage once from trusted main; later contribution calls run on the target branch.
  [[ -z "${TRUSTED_REVIEW_CONTROLLER:-}" ]] || return 0
  local trusted_dir
  trusted_dir="$(mktemp -d /tmp/factory-review-controller.XXXXXX)"
  cp .github/scripts/factory-review-controller.py "$trusted_dir/factory-review-controller.py"
  cp .github/scripts/factory_adopter.py .github/scripts/factory_merge_authority.py "$trusted_dir/"
  cp .github/scripts/factory_review_policy.py .github/scripts/factory_model_trailer.py "$trusted_dir/"
  cp .github/scripts/factory_issue_acceptance.py .github/scripts/factory_acceptance_criteria.py .github/scripts/factory_issue_references.py .github/scripts/factory_owner_provenance.py .github/scripts/factory_acceptance_escalation.py .github/scripts/factory_crash.py "$trusted_dir/"
  cp .github/scripts/factory_implementation_delivery.py "$trusted_dir/factory_implementation_delivery.py"
  cp .github/scripts/factory_post_merge_closure.py .github/scripts/factory_post_merge_closure_policy.py .github/scripts/factory_post_merge_closure_github.py .github/scripts/factory_merge_linkage.py .github/scripts/factory_issue_references.py .github/scripts/factory_owner_provenance.py .github/scripts/factory_review_exclusion.py .github/scripts/factory_review_findings.py .github/scripts/factory_review_blockers.py .github/scripts/factory_review_line_gate.py .github/scripts/factory_review_lease.py .github/scripts/factory_self_review_allowance.py .github/scripts/factory_gh_budget.py .github/scripts/factory_outside_approval.py .github/scripts/factory_semantic_carry.py .github/scripts/factory_semantic_carry_rules.py .github/scripts/factory_outside_verdict.py .github/scripts/factory_duplicate_context.py .github/scripts/factory_migration_versions.py .github/scripts/factory_migration_families.py .github/scripts/factory_partial_coverage.py .github/scripts/factory_partial_dispatch.py .github/scripts/factory_partial_reconciliation.py .github/scripts/factory_self_heal.py .github/scripts/factory_self_heal_rules.py .github/scripts/factory_verification_contract.py .github/scripts/factory_verification_evidence.py "$trusted_dir/"
  cp .github/scripts/factory_main_health.py "$trusted_dir/factory_main_health.py" && cp .github/scripts/factory_main_health_policy.py "$trusted_dir/factory_main_health_policy.py" && cp .github/scripts/factory_merge_guard.py "$trusted_dir/factory_merge_guard.py" && cp .github/scripts/factory_deploy_dispatch.py "$trusted_dir/factory_deploy_dispatch.py" && cp .github/scripts/factory_approval.py "$trusted_dir/factory_approval.py"
  # Bind model provenance to a trusted main checkout snapshot, not PR data.
  cp .github/scripts/factory_worker_slots.py "$trusted_dir/factory_worker_slots.py"
  cp .github/scripts/factory_provider_registry.py "$trusted_dir/factory_provider_registry.py"
  cp .github/scripts/factory_work_policy.py .github/scripts/factory_work_policy_assignment.py .github/scripts/factory_work_policy_backlog.py .github/scripts/factory_work_policy_base.py .github/scripts/factory_work_policy_candidates.py .github/scripts/factory_issue_intake_guard.py .github/scripts/factory_issue_pr_guard.py .github/scripts/factory_work_policy_priority.py .github/scripts/factory_work_policy_wip.py .github/scripts/factory_incident.py .github/scripts/factory_capacity_policy.py .github/scripts/factory_partial_reconciliation.py .github/scripts/factory_verification_contract.py .github/scripts/factory_verification_evidence.py "$trusted_dir/"
  cp .github/scripts/factory_settings.py "$trusted_dir/factory_settings.py"
  cp .github/scripts/factory_fork_control.py .github/scripts/factory_model_redline.py .github/scripts/factory_model_boost.py "$trusted_dir/"
  # factory-fork-worker.sh reads this from the environment.
  export TRUSTED_FORK_CONTROL="$trusted_dir/factory_fork_control.py"
  # Stage the eligibility policy and its extension from the trusted overlay.
  cp scripts/_rotisserie_native.abi3.so "$trusted_dir/"
  cp scripts/factory_eligibility.py "$trusted_dir/factory_eligibility.py"
  chmod +x "$trusted_dir/factory-review-controller.py"
  TRUSTED_REVIEW_CONTROLLER="$trusted_dir/factory-review-controller.py"
  export TRUSTED_REVIEW_CONTROLLER
}

# Pin the checkpoint writer to trusted main before loading arbitrary PR code.
# The model may edit repository scripts but cannot replace this running helper.
stage_trusted_checkpoint_helper() {
  TRUSTED_WORK_CHECKPOINT="$(mktemp "${RUNNER_TEMP:-/tmp}/factory-work-checkpoint.XXXXXXXX")"
  cp .github/scripts/factory-work-checkpoint.sh "$TRUSTED_WORK_CHECKPOINT" && cp .github/scripts/factory_crash_trap.sh "$(dirname "$TRUSTED_WORK_CHECKPOINT")/"
  chmod +x "$TRUSTED_WORK_CHECKPOINT"
  TRUSTED_CHECKPOINT_HANDOFF="$(mktemp -d "${RUNNER_TEMP:-/tmp}/factory-checkpoint-handoff.XXXXXXXX")/factory_checkpoint_handoff.py"
  cp .github/scripts/factory_checkpoint_handoff.py .github/scripts/factory_adopter.py .github/scripts/factory_crash.py .github/scripts/factory_issue_pr_guard.py .github/scripts/factory_lease_first.py "$(dirname "$TRUSTED_CHECKPOINT_HANDOFF")/"
  export TRUSTED_CHECKPOINT_HANDOFF
}

FACTORY_REDLINE_ATTEMPT=0
if jq -e 'type == "object" and has("redline")' <<< "${FACTORY_ASSIGNMENT:-null}" >/dev/null || jq -e 'any(.[]; .redline == true)' <<< "${FACTORY_RESERVED_PAIRS:-[]}" >/dev/null; then FACTORY_REDLINE_ATTEMPT=1; fi
factory_verify_redline() {
  [[ "$FACTORY_REDLINE_ATTEMPT" == 1 ]] || return 0
  python3 "$FACTORY_TRUSTED_FAILOVER_DIR/factory_model_redline.py" launch --source "$SOURCE" --model "$MODEL" --runtime-model "$RUNTIME_MODEL" || { record_terminal_outcome no_capacity 'exact free redline no longer available'; exit 1; }
  log "FACTORY_EXECUTION_CANDIDATE: source=$SOURCE model=$MODEL runtime=$RUNTIME_MODEL"
  mark_worker_via_task
}
eval "$(declare -f run_agent | sed '1s/^run_agent /legacy_run_agent /')"
run_agent() {
  local mode="$1" number="$2" timeout_seconds="$3"
  local target mission prompt findings status=0
  if [[ "${FACTORY_FORK_STATIC_REVIEW:-0}" == 1 ]]; then
    factory_verify_redline; factory_run_fork_static_review "$timeout_seconds"
    return $?
  fi
  if [[ "$SOURCE" != 'kilo-auto' ]]; then
    if [[ "$SOURCE" == opencode-free ]] && ! factory_opencode_go_refresh; then
      log 'OpenCode Go OIDC renewal failed before real work; no Zen fallback' >&2
      return 75
    fi
    legacy_run_agent "$@"
    return $?
  fi

  if [[ "$mode" == 'pr' ]]; then
    target="pull request #${number}"
    mission="Resume this PR. Inspect the exact current head, required CI, review submissions, and every inline review thread. Greptile (greptile-apps[bot]) review findings are HIGH PRIORITY, must-address feedback: fix each open one in code or rebut it with concrete evidence, and record every outcome in the outcome file described below; the wrapper posts those outcomes as the thread replies and blocks FACTORY_GATE_READY while any open Greptile finding lacks one. Never resolve a Greptile thread yourself. Fix closure-critical defects and resolve or concretely rebut actionable threads. If no edits are required, decide whether the PR fully completes its declared scope and is safe to merge. End your final response with FACTORY_GATE_READY only for semantic approval, FACTORY_GATE_REJECT only when the PR is clearly unsalvageable, contaminated, obsolete, duplicate, or fundamentally incomplete, otherwise end with FACTORY_GATE_NOT_READY."
    findings="$(factory_review_findings_mission "$number" "${EXPECTED_HEAD:-$(git rev-parse HEAD)}")"
    factory_review_lane "${ASSIGNED_PR_STAGE:-}" && mission="$(factory_review_mission_text "$number" "${EXPECTED_HEAD:-$(git rev-parse HEAD)}")" || mission+=" ${findings}"
    if completion_line="$(trusted_completion_action_line)"; then
      mission+=" ${completion_line}"
    fi
  else
    target="issue #${number}"
    mission="$(python3 "$(dirname "${TRUSTED_REVIEW_CONTROLLER:?}")/factory_issue_intake_guard.py" issue-mission "$number" --repo "$GITHUB_REPOSITORY")" || { record_terminal_outcome control_plane_failure "issue #${number} intake guard deferred the assignment (exit $?); reacquire it" || true; return 1; }
  fi

  if [[ "$mode" == 'pr' && -n "${FACTORY_FAST_CHECK_FEEDBACK_FILE:-}" ]]; then
    mission+=" This is a same-lease fast-check repair, not a fresh review. The prior unpushed edits are still in this worktree. Read the local trusted fast-check log at ${FACTORY_FAST_CHECK_FEEDBACK_FILE}, correct the concrete failures while retaining valid changes, and run focused validation. The wrapper will independently rerun scope and pre-push checks. Do not commit or push."
  fi

  prompt="Read AGENTS.md first and follow its instructions, including any policy documents it names. Follow this repository's factory policy.  $(factory_lane_instruction "${ASSIGNED_PR_STAGE:-}") Do not commit or push; a trusted wrapper owns persistence and lifecycle. Do not merge or close the assigned pull request; the trusted wrapper and review controller own the final lifecycle transition after your terminal verdict. Do not switch models, providers, or routes. A provider failure is a result for this lane, not permission to fall back to another paid or unrequested route. Do not enable auto-merge, push main, touch production databases, or alter automation schedules. Run context: Worker: ${WORKER_ID}; source: ${SOURCE}; model: ${MODEL}; runtime: ${RUNTIME_MODEL}; target: ${target}. ${mission}${FACTORY_CI_REPAIR_MISSION:+ ${FACTORY_CI_REPAIR_MISSION}}"

  bash "$TRUSTED_KILO_HELPER" \
    "$timeout_seconds" \
    "Factory ${WORKER} · ${DISPLAY}" \
    "$prompt" \
    "/tmp/opencode-factory-${WORKER}.log" || status=$?
  return "$status"
}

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

ensure_owner_label
stage_trusted_guard
stage_trusted_checkpoint_helper
stage_trusted_kilo_helper

# Keep all selection and configuration code on the trusted main snapshot.
stage_trusted_model_failover() {
  FACTORY_TRUSTED_FAILOVER_DIR="$(mktemp -d "$RUNNER_TEMP/factory-model-failover.XXXXXXXX")"
  local module
  # Stage the complete trusted import graph before checking out the target.
  for module in .github/scripts/*.py; do
    case "${module##*/}" in test_*|*_test.py) continue ;; esac
    cp "$module" "$FACTORY_TRUSTED_FAILOVER_DIR/"
  done
  cp scripts/factory_eligibility.py "$FACTORY_TRUSTED_FAILOVER_DIR/factory_eligibility.py"
  cp .github/scripts/wait-opencode-model.sh scripts/_rotisserie_native.abi3.so "$FACTORY_TRUSTED_FAILOVER_DIR/"
  cp .github/scripts/factory_opencode_go_oidc.sh "$FACTORY_TRUSTED_FAILOVER_DIR/factory_opencode_go_oidc.sh"
  export FACTORY_TRUSTED_FAILOVER_DIR
}

stage_trusted_review_controller
stage_trusted_worker_app_helper
stage_trusted_model_failover

factory_opencode_go_refresh() {
  [[ -n "${OPENCODE_GO_CLIENT_ID:-}" ]] || return 1
  local helper="${FACTORY_TRUSTED_FAILOVER_DIR:-}/factory_opencode_go_oidc.sh"
  [[ -f "$helper" ]] || return 1
  # This helper was staged from trusted main before any PR checkout.
  # shellcheck source=/dev/null
  source "$helper"
  factory_opencode_go_oidc
}

# Issue snapshots are the normal work PR; repairs advance the assigned PR atomically.
# A separate Git index avoids interfering with an agent editing files.
CHECKPOINT_PID=''
CHECKPOINT_LOG=''
CHECKPOINT_REF_FILE=''
start_work_checkpoint() {
  [[ "${FACTORY_FORK_STATIC_REVIEW:-0}" != 1 && "${FACTORY_SPLIT:-0}" != 1 ]] || return 0
  [[ -n "${GITHUB_RUN_ID:-}" ]] || return 0
  local checkpoint_issue
  if [[ "$MODE" == issue ]]; then
    checkpoint_issue="$NUMBER"
  else
    checkpoint_issue="$(linked_issue_from_pr "$NUMBER")" || checkpoint_issue=''
    if [[ -z "$checkpoint_issue" ]]; then
      log "checkpoint issue linkage unavailable for PR #${NUMBER}; preserving explicit unknown-issue identity"
    fi
  fi
  CHECKPOINT_REF_FILE="$(mktemp "${RUNNER_TEMP:-/tmp}/factory-persisted-ref.XXXXXXXX")"
  export FACTORY_CHECKPOINT_REF_FILE="$CHECKPOINT_REF_FILE"
  CHECKPOINT_LOG="${RUNNER_TEMP:-/tmp}/factory-work-checkpoint-${GITHUB_RUN_ID}.log"
  FACTORY_CHECKPOINT_ISSUE="$checkpoint_issue" FACTORY_CHECKPOINT_MODEL="$MODEL" \
    FACTORY_CHECKPOINT_SOURCE="$SOURCE" FACTORY_CHECKPOINT_RUNTIME_MODEL="$RUNTIME_MODEL" \
    bash "$TRUSTED_WORK_CHECKPOINT" "$MODE" "$NUMBER" "$WORKER" "$GITHUB_RUN_ID" >"$CHECKPOINT_LOG" 2>&1 &
  CHECKPOINT_PID="$!"
  log "automatic persisted work enabled for run $GITHUB_RUN_ID (every 45s)"
}

stop_work_checkpoint() {
  [[ -n "$CHECKPOINT_PID" ]] || return 0
  kill -USR1 "$CHECKPOINT_PID" 2>/dev/null || true
  wait "$CHECKPOINT_PID" || log 'persisted work writer did not exit cleanly'
  CHECKPOINT_PID=''
  [[ ! -f "$CHECKPOINT_LOG" ]] || tail -n 8 "$CHECKPOINT_LOG" || true
}

discard_delivered_checkpoint() {
  [[ -n "${GITHUB_RUN_ID:-}" ]] || return 0
  stop_work_checkpoint
  # Record exact-head validation; canonical open work branches are retained.
  python3 "$TRUSTED_CHECKPOINT_HANDOFF" --repo "$GITHUB_REPOSITORY" \
    --run-id "$GITHUB_RUN_ID" --delivered-pr "$1" --cleanup || \
    log 'checkpoint cleanup deferred to independent reconciliation'
}

finish_persisted_work() {
  stop_work_checkpoint
  release_owned_targets session-end-handoff || true
  # Release the saved PR as well as its source issue, after execution really ends.
  [[ -z "${GITHUB_RUN_ID:-}" ]] || python3 "$TRUSTED_CHECKPOINT_HANDOFF" \
    --repo "$GITHUB_REPOSITORY" --run-id "$GITHUB_RUN_ID" --source-ended || true
}
trap 'finish_persisted_work' EXIT

MODE=''
NUMBER=''
BRANCH=''
ASSIGNED_PR_STAGE=''
JEV_ACTION=''
JEV_ACTION_HEAD=''; FACTORY_CI_REPAIR_MISSION=''

set +e
select_controller_assignment
assignment_status=$?
set -e

if (( assignment_status == 1 )); then
  log 'no control-plane assignment is leased to this worker; exiting without repo-wide selection'
  record_terminal_outcome no_work 'no control-plane assignment was leased to this worker'
  exit 0
fi

if (( assignment_status != 0 )); then
  # Exit 2 and 3 are reserved for controller invariant/read failures. The
  # trusted workflow wrapper persists this source result after the process exits.
  release_owned_targets 'controller-assignment-read-failed' || true
  exit "$assignment_status"
fi

# Dispatch and worker execution each check the authoritative leased stage.
# If the lease was repurposed while Entry started, the composite review model
# must never run implementation, review-findings repairs, or CI repairs.
if [[ "$RUNTIME_MODEL" == 'openrouter/free' ]] \
  && [[ "$MODE" != pr || "$ASSIGNED_PR_STAGE" != 'factory:review' ]]; then
  log "control_plane_failure: dedicated review model cannot execute ${MODE} #${NUMBER} stage ${ASSIGNED_PR_STAGE:-none}"
  record_terminal_outcome control_plane_failure 'composite semantic review route lost its review-stage assignment'
  release_owned_targets 'composite-review-stage-changed' || true
  exit 2
fi

log "executing control-plane assignment: ${MODE} #${NUMBER}; runtime ${RUNTIME_MODEL}; budget ${BUDGET_SECONDS}s"
fork_route=1
if factory_route_fork_assignment; then fork_route=0; else fork_route=$?; fi
if (( fork_route == 10 )); then
  exit 0
elif (( fork_route != 0 && fork_route != 1 )); then
  record_terminal_outcome control_plane_failure 'safe fork routing failed before source execution'
  exit 2
fi
if [[ "${FACTORY_FORK_STATIC_REVIEW:-0}" != 1 ]]; then
  checkout_target "$MODE" "$NUMBER" "$BRANCH"
  if [[ "$MODE" == pr && "$(git rev-parse HEAD)" != "$(jq -r '.head' <<< "$FACTORY_ASSIGNMENT")" ]]; then
    log 'assigned PR moved during checkout; refusing stale execution'
    record_terminal_outcome control_plane_failure 'assigned PR head moved during checkout'
    exit 2
  fi
  start_work_checkpoint
fi
if factory_ci_repair_lane "$MODE" "$ASSIGNED_PR_STAGE" "${EXPECTED_HEAD:-}" "$JEV_ACTION" "$JEV_ACTION_HEAD"; then FACTORY_CI_REPAIR_MISSION="$(factory_ci_repair_mission "$NUMBER" "${EXPECTED_HEAD:-}")"; fi
available="$(remaining)"
# Reserve post-agent time for pre-push fast checks, atop the handoff reserve.
FAST_CHECK_RESERVE_SECONDS="${FACTORY_FAST_CHECK_RESERVE_SECONDS:-240}"
agent_timeout=$((available - 240 - FAST_CHECK_RESERVE_SECONDS))
if (( agent_timeout < 300 )); then
  log 'insufficient remaining budget for assigned work'
  record_terminal_outcome environment_failure 'insufficient remaining runner budget for assigned work'
  exit 1
fi

# Iterate eligible provider/model pairs within this lease.
ORIGINAL_SOURCE="$SOURCE"
attempted_pairs=()
blocked_providers=()
exhausted_pools=() exhausted_accounts=() exhausted_account_details=()
ACCOUNT_REFUSAL_RE='out of credits|insufficient balance or no resource package|please recharge|add usage credits or subscribe|api key budget (limit )?exceeded|account (credits|balance) (depleted|exhausted)|billing_api_budget_exhausted|payment required|no resource package|(does|do)(n.t| not) have enough credits'
account_wide_failure() {
  grep -Eqi "$ACCOUNT_REFUSAL_RE" <<< "$(python3 "$FACTORY_TRUSTED_FAILOVER_DIR/classify_fixed_model_patterns.py" "/tmp/opencode-factory-$WORKER.log")"
}
# A fast, edit-free zero exit carrying a provider account refusal never
# reached the model: treat it as a provider failure so the lease fails over.
zero_exit_provider_refusal() {
  local elapsed="$1"
  (( elapsed < FAST_FAILOVER_SECONDS )) || return 1
  [[ -z "$(git status --porcelain)" ]] || return 1
  account_wide_failure
}
record_model_failover_failure() {
  local failed_source="$1" failed_model="$2" classification="$3" scope="$4"
  # Timestamped markers are the attested records the trusted Entry persister writes to the factory store.
  log "FACTORY_TRUSTED_FAILOVER: source=$failed_source model=$failed_model outcome=$classification scope=$scope"
  [[ "$classification" == provider_quota || "$classification" == provider_throttle ]] && log "FACTORY_QUOTA_RESET: $(python3 "$FACTORY_TRUSTED_FAILOVER_DIR/factory_quota_reset.py" hint --source "$failed_source" --model "$failed_model" --outcome "$classification" --log "/tmp/opencode-factory-$WORKER.log" --probe --probe-cache "$RUNNER_TEMP/factory-quota-probe.json" 2>/dev/null)" || true
}
select_next_eligible_model() {
  if [[ "${FACTORY_EXACT_MODEL:-auto}" != auto || "${FACTORY_EXACT_SOURCE:-auto}" != auto ]]; then
    log "Explicit operator provider/model selection; no automatic cross-provider fallback"
    return 1
  fi
  local next_json next_source next_model next_runtime candidate_status pair provider
  local reserved_index="${FACTORY_RESERVED_INDEX:-1}" reserved_json
  local -a select_args=(--source "$ORIGINAL_SOURCE" --worker "$WORKER" \
    --rotation "${GITHUB_RUN_ID:-0}" \
    --exclusions-file "$RUNNER_TEMP/factory-trusted-model-exclusions.json" \
    --eligible-sources-file "$RUNNER_TEMP/factory-fleet-sources.json" \
    --fleet-catalog-cache "$RUNNER_TEMP/factory-fleet-catalogs.json")
  for pair in "${attempted_pairs[@]}"; do select_args+=(--attempted-pair "$pair"); done
  for provider in "${blocked_providers[@]}"; do select_args+=(--blocked-provider "$provider"); done
  for provider in "${exhausted_pools[@]}"; do select_args+=(--exhausted-credit-pool "$provider"); done
  for provider in "${exhausted_accounts[@]}"; do select_args+=(--exhausted-account "$provider"); done
  while :; do
    (( $(remaining) > 540 )) || return 1
    if [[ "${FACTORY_RESERVED_MODE:-none}" == exact ]]; then
      reserved_json="$(jq -c --argjson i "$reserved_index" '.[$i] // empty' <<< "${FACTORY_RESERVED_PAIRS:-[]}")"
      reserved_index=$((reserved_index + 1)); export FACTORY_RESERVED_INDEX="$reserved_index"
      [[ -n "$reserved_json" ]] || { log "No further reserved provider/model pairs"; return 1; }
      [[ "$(jq -r '.mode' <<< "$reserved_json")" == exact ]] || continue
      next_json="$reserved_json"
    else
      if [[ -n "${OPENCODE_GO_CLIENT_ID:-}" ]]; then
        if ! factory_opencode_go_refresh; then
          # Scoped to this one lease. An identity-exchange outage is not
          # evidence that free models or the provider's paid pool are exhausted.
          unset OPENCODE_API_KEY
          blocked_providers+=(opencode-free)
          select_args+=(--blocked-provider opencode-free)
          log 'Go OIDC refresh unavailable; trying other admitted sources' >&2
        fi
      fi
      if ! next_json="$(python3 "$FACTORY_TRUSTED_FAILOVER_DIR/factory_model_failover.py" "${select_args[@]}")"; then
        log "No further currently eligible fleet provider/model candidates"
        return 1
      fi
    fi
    next_source="$(jq -er '.source' <<< "$next_json")" || return 1
    next_model="$(jq -er '.model' <<< "$next_json")" || return 1
    # Owner pin: never cross Meta in either direction, never a non-Ember
    # Meta model; returning 1 fails this lease closed for its lane.
    if [[ "$ORIGINAL_SOURCE" == meta && "$next_source" != meta ]] \
      || [[ "$ORIGINAL_SOURCE" != meta && "$next_source" == meta ]] \
      || [[ "$next_source" == meta && "$next_model" != muse-ember-1.1 ]]; then
      log "Meta lane is pinned to muse-ember-1.1; refusing cross-pin failover to $next_source/$next_model"
      return 1
    fi
    next_runtime="$(jq -er '.runtime_model' <<< "$next_json")" || return 1
    pair="$(jq -nc --arg source "$next_source" --arg model "$next_model" '[$source,$model]')"
    attempted_pairs+=("$pair")
    select_args+=(--attempted-pair "$pair")
    if [[ "$next_source" != opencode-free && "$next_source" != openrouter-free && "$next_source" != kilo-auto ]]; then
      local config_file="$HOME/.config/opencode/opencode.json"
      local candidate_config="$RUNNER_TEMP/factory-failover-config.json"
      if ! python3 "$FACTORY_TRUSTED_FAILOVER_DIR/factory_provider_registry.py" config --source "$next_source" --model "$next_model" > "$candidate_config"; then
        record_terminal_outcome control_plane_failure "canonical provider configuration failed during failover"
        return 1
      fi
      jq -s '.[0] * .[1]' "$config_file" "$candidate_config" > "$candidate_config.merged" || return 1
      mv "$candidate_config.merged" "$config_file"
      chmod 600 "$config_file"
    fi
    if [[ "$next_source" != kilo-auto ]]; then
      candidate_status=0
      bash "$FACTORY_TRUSTED_FAILOVER_DIR/wait-opencode-model.sh" "$next_runtime" || candidate_status=$?
      if (( candidate_status == 3 )); then
        record_model_failover_failure "$next_source" "$next_model" model_unavailable model || return 1
        continue
      fi
      if (( candidate_status != 0 )); then
        record_terminal_outcome control_plane_failure "executable catalog unreadable during failover"
        return 1
      fi
    fi
    # The trusted FACTORY_FLEET_TRANSITION log marker below (attested from
    # the completed job log into the factory store) is the only transition record.
    stop_work_checkpoint
    SOURCE="$next_source"
    MODEL="$next_model"
    RUNTIME_MODEL="$next_runtime"
    # An in-lease failover must update the default used by auxiliary agents
    # as well as the explicitly selected main model.
    local model_config="$HOME/.config/opencode/opencode.json" model_tmp
    if [[ -f "$model_config" ]]; then
      model_tmp="$(mktemp)"
      if ! jq --arg runtime "$RUNTIME_MODEL" '.model = $runtime | .agents.title.model = $runtime' "$model_config" > "$model_tmp"; then
        rm -f "$model_tmp"
        record_terminal_outcome control_plane_failure "could not update selected model after failover"
        return 1
      fi
      mv "$model_tmp" "$model_config"
      chmod 600 "$model_config"
    fi
    DISPLAY="$SOURCE · $MODEL"
    start_work_checkpoint
    log "FACTORY_FLEET_TRANSITION: source=$SOURCE model=$MODEL runtime=$RUNTIME_MODEL target=$MODE/$NUMBER"
    return 0
  done
}

# A clean exit that touched no work is replaced in this run; a ready repair,
# any review, and any edit or commit keep the normal path.
no_change_failover_eligible() {
  [[ "$SOURCE" != omniroute-free && "${FACTORY_FORK_STATIC_REVIEW:-0}" != 1 && "${FACTORY_SPLIT:-0}" != 1 ]] || return 1
  [[ -z "${FACTORY_PUSH_BLOCKED_REASON:-}" ]] || return 1
  [[ "$MODE" == issue || "${ASSIGNED_PR_STAGE:-}" != 'factory:review' ]] || return 1
  [[ -z "$(git status --porcelain)" && "$(git rev-parse HEAD)" == "$EXPECTED_HEAD" ]] || return 1
  if [[ "$MODE" == pr ]] \
    && [[ "$(factory_extract_semantic_verdict "/tmp/opencode-factory-${WORKER}.log" || true)" == approve ]]; then
    return 1
  fi
  (( $(remaining) > 540 ))
}

factory_inference_jitter() {
  [[ "${FACTORY_EXACT_MODEL:-auto}" == auto && "${FACTORY_EXACT_SOURCE:-auto}" == auto ]] || return 0
  (( agent_attempt == 1 )) || return 0
  [[ "${FACTORY_FORK_STATIC_REVIEW:-0}" != 1 ]] || return 0
  local jitter_ms
  jitter_ms=$(( (RANDOM * 32768 + RANDOM) % 5001 ))
  log "FACTORY_INFERENCE_JITTER: delay_ms=${jitter_ms}"
  sleep "$(printf '%d.%03d' "$((jitter_ms / 1000))" "$((jitter_ms % 1000))")"
}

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
[[ "${FACTORY_SPLIT:-0}" != 1 ]] || { source "$(dirname "${BASH_SOURCE[0]}")/factory-split-worker.sh"; factory_finish_split; exit 0; }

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
    record_agent_failure_outcome "$agent_status"
  elif (( agent_status != 0 )); then
    log "issue #${NUMBER} agent failed without persisted changes; releasing the lease"
    release_target "$NUMBER" 'factory:building' 'agent-failed-handoff' 'issue'
    record_agent_failure_outcome "$agent_status"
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
  release_pr_and_issue "$NUMBER" "$BRANCH" "$ASSIGNED_PR_STAGE" "$(pr_agent_failure_reason "$ASSIGNED_PR_STAGE")"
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
