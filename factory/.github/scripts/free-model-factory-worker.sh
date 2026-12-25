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
  if [[ -z "$definition" ]]; then
    for candidate in "$(dirname "$primitives")"/free-model-factory-worker-primitives/*.sh; do
      [[ -e "$candidate" ]] || continue
      definition="$(sed -n '/^stage_trusted_guard() {/,/^}/p' "$candidate")"
      [[ -n "$definition" ]] && break
    done
  fi
  unset -f stage_trusted_guard
  eval "$definition"
  stage_trusted_guard "$@"
}

conflict_markers_present() {
  local primitives definition
  primitives="$(dirname "${WORKER:-${BASH_SOURCE[0]}}")/free-model-factory-worker-primitives.sh"
  [[ -f "$primitives" ]] || primitives="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/free-model-factory-worker-primitives.sh"
  definition="$(sed -n '/^conflict_markers_present() {/,/^}/p' "$primitives")"
  if [[ -z "$definition" ]]; then
    for candidate in "$(dirname "$primitives")"/free-model-factory-worker-primitives/*.sh; do
      [[ -e "$candidate" ]] || continue
      definition="$(sed -n '/^conflict_markers_present() {/,/^}/p' "$candidate")"
      [[ -n "$definition" ]] && break
    done
  fi
  unset -f conflict_markers_present
  eval "$definition"
  conflict_markers_present "$@"
}

branch_folded_main_commits() {
  local primitives definition
  primitives="$(dirname "${WORKER:-${BASH_SOURCE[0]}}")/free-model-factory-worker-primitives.sh"
  [[ -f "$primitives" ]] || primitives="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/free-model-factory-worker-primitives.sh"
  definition="$(sed -n '/^branch_folded_main_commits() {/,/^}/p' "$primitives")"
  if [[ -z "$definition" ]]; then
    for candidate in "$(dirname "$primitives")"/free-model-factory-worker-primitives/*.sh; do
      [[ -e "$candidate" ]] || continue
      definition="$(sed -n '/^branch_folded_main_commits() {/,/^}/p' "$candidate")"
      [[ -n "$definition" ]] && break
    done
  fi
  unset -f branch_folded_main_commits
  eval "$definition"
  branch_folded_main_commits "$@"
}

unclean_git_state_json() {
  local primitives definition
  primitives="$(dirname "${WORKER:-${BASH_SOURCE[0]}}")/free-model-factory-worker-primitives.sh"
  [[ -f "$primitives" ]] || primitives="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/free-model-factory-worker-primitives.sh"
  definition="$(sed -n '/^unclean_git_state_json() {/,/^}/p' "$primitives")"
  if [[ -z "$definition" ]]; then
    for candidate in "$(dirname "$primitives")"/free-model-factory-worker-primitives/*.sh; do
      [[ -e "$candidate" ]] || continue
      definition="$(sed -n '/^unclean_git_state_json() {/,/^}/p' "$candidate")"
      [[ -n "$definition" ]] && break
    done
  fi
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

# Worker function areas are collected in sorted order from the sibling directory.
# install_factory_rest_gh, the primitives bridges, factory_verify_redline, and
# run_agent stay in this entry: the first must run before primitives are sourced,
# and the eval below must capture the primitives run_agent before the wrapper's
# run_agent is defined. The main flow module is sourced last, at the end.
# shellcheck source=/dev/null
_factory_worker_dir="$(dirname "${BASH_SOURCE[0]}")/free-model-factory-worker"
[[ -d "$_factory_worker_dir" ]] || _factory_worker_dir=".github/scripts/free-model-factory-worker"
for _factory_module in "$_factory_worker_dir"/[0-9]*.sh; do
  [[ -e "$_factory_module" ]] || continue
  source "$_factory_module"
done
unset _factory_module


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

ensure_owner_label
stage_trusted_guard
stage_trusted_checkpoint_helper
stage_trusted_kilo_helper

stage_trusted_review_controller
stage_trusted_worker_app_helper
stage_trusted_model_failover

# Issue snapshots are the normal work PR; repairs advance the assigned PR atomically.
# A separate Git index avoids interfering with an agent editing files.
CHECKPOINT_PID=''
CHECKPOINT_LOG=''
CHECKPOINT_REF_FILE=''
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
ACCOUNT_REFUSAL_RE='authentication (failed|error)|invalid api[ _-]?key|unauthorized|forbidden|out of credits|insufficient balance or no resource package|please recharge|add usage credits or subscribe|api key budget (limit )?exceeded|account (credits|balance) (depleted|exhausted)|billing_api_budget_exhausted|payment required|no resource package|(does|do)(n.t| not) have enough credits'

# shellcheck source=/dev/null
source "$_factory_worker_dir/main.sh"
