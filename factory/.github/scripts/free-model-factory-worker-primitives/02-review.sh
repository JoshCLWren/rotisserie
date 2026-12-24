#!/usr/bin/env bash
# Review staging, checkout, and agent runner — split from free-model-factory-worker-primitives.sh (sourced by the entry loader; do not run directly).
# New functions for this area belong in a new file in this directory.


stage_trusted_review_controller() {
  # Review independence is only meaningful when the contributor record is written
  # by trusted controller code, so copy the controller and its policy module to a
  # stable location BEFORE any checkout_target switches onto an adopted PR
  # branch. A stale PR-branch copy must never be able to record provenance.
  if [[ -z "${TRUSTED_REVIEW_CONTROLLER:-}" ]]; then
    local trusted_dir
    trusted_dir="$(mktemp -d "${RUNNER_TEMP:-/tmp}/factory-review-controller.XXXXXX")"
    cp .github/scripts/factory-review-controller.py "$trusted_dir/factory-review-controller.py"
    cp .github/scripts/factory_adopter.py .github/scripts/factory_merge_authority.py "$trusted_dir/"
    cp .github/scripts/factory_review_policy.py .github/scripts/factory_model_trailer.py "$trusted_dir/"
  cp .github/scripts/factory_issue_acceptance.py .github/scripts/factory_acceptance_criteria.py .github/scripts/factory_issue_references.py .github/scripts/factory_owner_provenance.py .github/scripts/factory_acceptance_escalation.py .github/scripts/factory_crash.py "$trusted_dir/"
  cp .github/scripts/factory_implementation_delivery.py "$trusted_dir/factory_implementation_delivery.py"
    cp .github/scripts/factory_post_merge_closure.py .github/scripts/factory_post_merge_closure_policy.py .github/scripts/factory_post_merge_closure_github.py .github/scripts/factory_merge_linkage.py .github/scripts/factory_issue_references.py .github/scripts/factory_owner_provenance.py .github/scripts/factory_review_exclusion.py .github/scripts/factory_review_findings.py .github/scripts/factory_review_blockers.py .github/scripts/factory_review_line_gate.py .github/scripts/factory_review_controller_checks.py .github/scripts/factory_quick_checks.py .github/scripts/factory_review_lease.py .github/scripts/factory_self_review_allowance.py .github/scripts/factory_gh_budget.py .github/scripts/factory_outside_approval.py .github/scripts/factory_semantic_carry.py .github/scripts/factory_semantic_carry_rules.py .github/scripts/factory_strict_pagination.py .github/scripts/factory_outside_verdict.py .github/scripts/factory_duplicate_context.py .github/scripts/factory_migration_versions.py .github/scripts/factory_migration_families.py scripts/_rotisserie_native.abi3.so .github/scripts/factory_issue_intake_guard.py .github/scripts/factory_partial_coverage.py .github/scripts/factory_partial_dispatch.py .github/scripts/factory_partial_reconciliation.py .github/scripts/factory_self_heal.py .github/scripts/factory_self_heal_rules.py .github/scripts/factory_verification_contract.py .github/scripts/factory_verification_evidence.py "$trusted_dir/"
    cp .github/scripts/factory_main_health.py "$trusted_dir/factory_main_health.py" && cp .github/scripts/factory_main_health_policy.py "$trusted_dir/factory_main_health_policy.py" && cp .github/scripts/factory_merge_guard.py "$trusted_dir/factory_merge_guard.py" && cp .github/scripts/factory_deploy_dispatch.py "$trusted_dir/factory_deploy_dispatch.py" && cp .github/scripts/factory_approval.py "$trusted_dir/factory_approval.py" && cp .github/scripts/factory_approval_policy.py "$trusted_dir/factory_approval_policy.py" && cp .github/scripts/factory_approval_evidence.py "$trusted_dir/factory_approval_evidence.py" && cp .github/scripts/factory_review_history.py "$trusted_dir/factory_review_history.py" && cp .github/scripts/factory_merge_independence.py "$trusted_dir/factory_merge_independence.py"
    cp scripts/factory_eligibility.py "$trusted_dir/factory_eligibility.py"
    # Bind model provenance to a trusted main checkout snapshot, not PR data.
    cp .github/scripts/factory_worker_slots.py "$trusted_dir/factory_worker_slots.py"
    cp .github/scripts/factory_provider_registry.py "$trusted_dir/factory_provider_registry.py"
    chmod +x "$trusted_dir/factory-review-controller.py"
    TRUSTED_REVIEW_CONTROLLER="$trusted_dir/factory-review-controller.py"
    export TRUSTED_REVIEW_CONTROLLER
  fi
}

record_head_contribution() {
  # Every push that changes a PR head must bind this worker to that exact head,
  # including when the worker leaves no resume packet or other comment. Losing
  # this record is not fatal here: review independence then fails closed and the
  # head needs two distinct reviewers instead.
  local pr="$1" reason="$2" head
  stage_trusted_review_controller
  head="$(git rev-parse HEAD)"
  if ! python3 "$TRUSTED_REVIEW_CONTROLLER" record-contribution \
    --worker "$WORKER" --pr "$pr" --head "$head" >/dev/null; then
    log "unable to record trusted contributor provenance for PR #${pr} (${reason}); review will require two distinct reviewers" >&2
    return 1
  fi
}

checkout_target() {
  local mode="$1" number="$2" branch="$3" pr_json head
  PR_HEAD_REPOSITORY=''
  git fetch --prune origin
  git switch --detach origin/main >/dev/null 2>&1 || true
  git reset --hard origin/main >/dev/null
  git clean -fd >/dev/null
  if [[ "$mode" == pr ]]; then
    # PR refs exist in the base repository even when the head is on a fork.
    # Never fall back to main (or an unrelated same-named base branch).
    pr_json="$(gh api "repos/${GITHUB_REPOSITORY}/pulls/${number}")" || return 1
    PR_HEAD_REPOSITORY="$(jq -er '.head.repo.full_name' <<< "$pr_json")" || return 1
    [[ "$PR_HEAD_REPOSITORY" =~ ^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$ ]] || return 1
    [[ "$(jq -r '.base.repo.full_name' <<< "$pr_json")" == "$GITHUB_REPOSITORY" ]] || return 1
    if [[ "$PR_HEAD_REPOSITORY" != "$GITHUB_REPOSITORY" ]]; then
      log 'refusing fork checkout in a credentialed worker; use the secretless execution workflow' >&2
      return 1
    fi
    head="$(jq -er '.head.sha' <<< "$pr_json")" || return 1
    [[ "$head" =~ ^[a-f0-9]{40}$ ]] || return 1
    git fetch origin "refs/pull/${number}/head" || return 1
    [[ "$(git rev-parse FETCH_HEAD)" == "$head" ]] || return 1
    git switch -C "$branch" "$head" || return 1
  elif git ls-remote --exit-code --heads origin "$branch" >/dev/null 2>&1; then
    git fetch origin "$branch:$branch" --force
    git switch "$branch"
    git reset --hard "origin/$branch" >/dev/null
  else
    git switch -C "$branch" origin/main
  fi
  EXPECTED_HEAD="$(git rev-parse HEAD)"
  log "checked out ${mode} #${number} on ${branch} at ${EXPECTED_HEAD}"
}

current_head_review_blockers() {
  local pr="$1" head="$2"
  local changes unresolved
  changes="$(gh api --paginate "repos/${GITHUB_REPOSITORY}/pulls/${pr}/reviews?per_page=100" \
    | jq -s --arg head "$head" '[.[][] | select(.state == "CHANGES_REQUESTED" and .commit_id == $head)] | length')"
  [[ "$changes" == "0" ]] || return 1
  # Pages through every review thread; fails closed when a page is missing
  # or pagination is incomplete.
  unresolved="$(factory_count_unresolved_review_threads "$pr")" || return 1
  [[ "$unresolved" == "0" ]]
}

machine_merge_gates_pass() {
  local pr="$1" expected_head="$2" info head
  info="$(gh pr view "$pr" --json state,isDraft,mergeable,headRefOid)"
  [[ "$(jq -r .state <<< "$info")" == "OPEN" ]] || return 1
  [[ "$(jq -r .isDraft <<< "$info")" == "false" ]] || return 1
  [[ "$(jq -r .mergeable <<< "$info")" == "MERGEABLE" ]] || return 1
  head="$(jq -r .headRefOid <<< "$info")"
  [[ "$head" == "$expected_head" ]] || return 1
  gh pr checks "$pr" --required >/tmp/factory-required-checks 2>&1 || return 1
  current_head_review_blockers "$pr" "$head" || return 1
}

is_transient_agent_failure() {
  local status="$1"
  [[ "$status" == "124" ]] && return 0
  grep -Eiq '429|Too Many Requests|rate.?limit|overloaded|temporar(il)?y unavailable|cooling down|model_cooldown|stream_early_eof|stream[^[:space:]]*[[:space:]]+timeout|stream_timeout|STREAM_READINESS_TIMEOUT|bad gateway|gateway timeout|service unavailable|HTTP[^0-9]*(502|503|504)|ECONNRESET|ETIMEDOUT|connection reset' \
    "/tmp/opencode-factory-${WORKER}.log"
}

is_model_cooldown_failure() {
  grep -Eiq 'cooling down|model_cooldown' "/tmp/opencode-factory-${WORKER}.log"
}

completion_action_for_stage() {
  case "${1:-}" in
    factory:conflict) printf '%s' 'merge-conflict' ;;
    factory:ci) printf '%s' 'ci-repair' ;;
    factory:changes-requested) printf '%s' 'review-findings' ;;
    factory:review) printf '%s' 'review' ;;
    *) printf '' ;;
  esac
}

completion_action_matches_stage() {
  case "${1:-}:${2:-}" in
    merge-conflict:factory:conflict|merge-conflict:factory:changes-requested) return 0 ;;
    ci-repair:factory:ci|ci-repair:factory:changes-requested) return 0 ;;
    review-findings:factory:changes-requested) return 0 ;;
    review:factory:review) return 0 ;;
    *) return 1 ;;
  esac
}

trusted_completion_action_line() {
  [[ -n "${JEV_ACTION:-}" ]] || return 1
  [[ -n "${JEV_ACTION_HEAD:-}" ]] || return 1
  [[ -n "${EXPECTED_HEAD:-}" && "${JEV_ACTION_HEAD}" == "${EXPECTED_HEAD}" ]] || return 1
  completion_action_matches_stage "${JEV_ACTION}" "${ASSIGNED_PR_STAGE:-}" || return 1
  printf 'The trusted factory decision for this lease selected the %s action at exact head %s. Focus this session on that action and do not re-plan unrelated PR work.' "$JEV_ACTION" "$JEV_ACTION_HEAD"
}

run_agent() {
  local mode="$1" number="$2" timeout_seconds="$3"
  local target mission prompt findings status=0
  if [[ "$mode" == "pr" ]]; then
    target="pull request #${number}"
    mission="Resume this PR. Inspect the exact current head, required CI, review submissions, and every inline review thread. Greptile (greptile-apps[bot]) review findings are HIGH PRIORITY, must-address feedback: fix each open one in code or rebut it with concrete evidence, and record every outcome in the outcome file described below; the wrapper posts those outcomes as the thread replies and blocks FACTORY_GATE_READY while any open Greptile finding lacks one. Never resolve a Greptile thread yourself. Fix closure-critical defects and resolve or concretely rebut actionable threads. If no edits are required, decide whether the PR fully completes its declared scope and is safe to merge. End your final response with FACTORY_GATE_READY only when no semantic blocker remains; otherwise end with FACTORY_GATE_NOT_READY."
    findings="$(factory_review_findings_mission "$number" "${EXPECTED_HEAD:-$(git rev-parse HEAD)}")"
    factory_review_lane "${ASSIGNED_PR_STAGE:-}" && mission="$(factory_review_mission_text "$number" "${EXPECTED_HEAD:-$(git rev-parse HEAD)}")" || mission+=" ${findings}"
    mission+="$(python3 "$(dirname "${TRUSTED_REVIEW_CONTROLLER:-.github/scripts/x}")/factory_duplicate_context.py" "$number" --repo "$GITHUB_REPOSITORY" 2>/dev/null || true)"
    if completion_line="$(trusted_completion_action_line)"; then
      mission+=" ${completion_line}"
    else
      log "no trusted Jev completion action for PR #${number} (action=${JEV_ACTION:-none}, head=${JEV_ACTION_HEAD:-none}, stage=${ASSIGNED_PR_STAGE:-none}); using generic PR mission"
    fi
  elif [[ "${FACTORY_SPLIT:-0}" == 1 ]]; then
    target="issue #${number}"; mission="$(python3 .github/scripts/factory_split_plan.py mission "$number")"
  else
    target="issue #${number}"
    mission="$(python3 "$(dirname "${TRUSTED_REVIEW_CONTROLLER:?}")/factory_issue_intake_guard.py" issue-mission "$number" --repo "$GITHUB_REPOSITORY")" || { record_terminal_outcome control_plane_failure "issue #${number} intake guard deferred the assignment (exit $?); reacquire it" || true; return 1; }
  fi

  if [[ "$mode" == 'pr' && -n "${FACTORY_FAST_CHECK_FEEDBACK_FILE:-}" ]]; then
    mission+=" This is a same-lease fast-check repair, not a fresh review. The prior unpushed edits are still in this worktree. Read the local trusted fast-check log at ${FACTORY_FAST_CHECK_FEEDBACK_FILE}, correct the concrete failures while retaining valid changes, and run focused validation. The wrapper will independently rerun scope and pre-push checks. Do not commit or push."
  fi

  prompt="Read AGENTS.md first and follow its instructions, including any policy documents it names. Follow this repository's factory policy.  $(factory_lane_instruction "${ASSIGNED_PR_STAGE:-}") Do not commit or push; a trusted wrapper owns persistence and lifecycle. OmniRoute may switch upstream models, providers, or routes within the configured policy; do not bypass OmniRoute or request paid or unconfigured capacity. Do not enable auto-merge, push main, touch production databases, or alter automation schedules. Run context: Worker: ${WORKER_ID}; source: ${SOURCE}; model: ${MODEL}; runtime: ${RUNTIME_MODEL}; target: ${target}. ${mission}${FACTORY_CI_REPAIR_MISSION:+ ${FACTORY_CI_REPAIR_MISSION}}"

  if [[ "$SOURCE" == 'kilo-auto' ]]; then
    # Do not toggle errexit: callers capture this status under `set +e`.
    bash .github/scripts/kilo-auto-factory-run.sh \
      "$timeout_seconds" \
      "Factory ${WORKER} · ${DISPLAY}" \
      "$prompt" \
      "/tmp/opencode-factory-${WORKER}.log" || status=$?
    return "${status:-0}"
  fi

  if declare -F factory_verify_redline >/dev/null; then factory_verify_redline; fi
  timeout --signal=TERM --kill-after=30s "${timeout_seconds}s" \
    opencode run --standalone -m "$RUNTIME_MODEL" --agent build \
    "$prompt" \
    2>&1 | tee "/tmp/opencode-factory-${WORKER}.log" || status=${PIPESTATUS[0]}
  return "$status"
}

target_scope_text() {
  local mode="$1" number="$2" issue title body
  if [[ "$mode" == 'issue' ]]; then
    gh issue view "$number" --json title,body --jq '{title,body}'
    return 0
  fi
  title="$(gh pr view "$number" --json title --jq .title)"
  body="$(gh pr view "$number" --json body --jq .body)"
  issue="$(linked_issue_from_pr "$number")" || return 3
  if [[ -n "$issue" ]]; then
    title="$(gh issue view "$issue" --json title --jq .title)"
    body="$(gh issue view "$issue" --json body --jq .body)"
  fi
  jq -nc --arg title "$title" --arg body "$body" '{title:$title,body:$body}'
}
