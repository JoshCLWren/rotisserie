#!/usr/bin/env bash
set -Eeuo pipefail

WORKER="${FACTORY_WORKER:?FACTORY_WORKER is required}"
SOURCE="${FACTORY_SOURCE:?FACTORY_SOURCE is required}"
MODEL="${FACTORY_MODEL:?FACTORY_MODEL is required}"
RUNTIME_MODEL="${FACTORY_RUNTIME_MODEL:?FACTORY_RUNTIME_MODEL is required}"
DISPLAY="${FACTORY_DISPLAY:-$MODEL}"
BRANCH_SUFFIX="${FACTORY_BRANCH_SUFFIX:-free-model}"
OWNER="factory:${WORKER}"
WORKER_ID="opencode-free-model-factory-${WORKER}"
BUDGET_SECONDS="${FACTORY_BUDGET_SECONDS:-6000}"
MAX_AGENT_ATTEMPTS="${FREE_MODEL_AGENT_MAX_ATTEMPTS:-2}"
TRANSIENT_BACKOFF_SECONDS="${FREE_MODEL_TRANSIENT_BACKOFF_SECONDS:-20}"
STARTED="$(date +%s)"
DEADLINE=$((STARTED + BUDGET_SECONDS))
OWNER_RE='^factory:(unowned|local|[1-9][0-9]*)$'
STAGE_RE='^factory:(building|review|changes-requested|ci|ready|blocked)$'
SKIP_PRS=()

# Stage the trusted review-findings helper from main before any PR checkout.
# shellcheck source=factory-review-findings.sh
if [[ -f "$(dirname "${BASH_SOURCE[0]}")/factory-review-findings.sh" ]]; then
  source "$(dirname "${BASH_SOURCE[0]}")/factory-review-findings.sh"; source "$(dirname "${BASH_SOURCE[0]}")/factory-review-mission.sh"
else
  source .github/scripts/factory-review-findings.sh; source .github/scripts/factory-review-mission.sh
fi
# Deploy dispatch after a GITHUB_TOKEN merge (see factory-dispatch-production-deploy.sh).
# shellcheck source=factory-dispatch-production-deploy.sh
if [[ -f "$(dirname "${BASH_SOURCE[0]}")/factory-dispatch-production-deploy.sh" ]]; then
  source "$(dirname "${BASH_SOURCE[0]}")/factory-dispatch-production-deploy.sh"
else
  source .github/scripts/factory-dispatch-production-deploy.sh
fi
# Trusted pre-push fast checks, staged the same way (see factory-fast-checks.sh).
# shellcheck source=factory-fast-checks.sh
if [[ -f "$(dirname "${BASH_SOURCE[0]}")/factory-fast-checks.sh" ]]; then
  source "$(dirname "${BASH_SOURCE[0]}")/factory-fast-checks.sh"
else
  source .github/scripts/factory-fast-checks.sh
fi
# Canonical current-commit merge route, loaded before any PR checkout (worker merges run only trusted gates).
# shellcheck source=factory-canonical-merge-route.sh
if [[ -f "$(dirname "${BASH_SOURCE[0]}")/factory-canonical-merge-route.sh" ]]; then
  source "$(dirname "${BASH_SOURCE[0]}")/factory-canonical-merge-route.sh"
else
  source .github/scripts/factory-canonical-merge-route.sh
fi
# Exact retry-generation fields for claim-release markers, pinned to the head
# the work item was reviewed at (see factory-claim-release-generation.sh), and
# the placeholder CI-repair guard (see factory-placeholder-ci-repair.sh).
# shellcheck source=factory-claim-release-generation.sh
if [[ -f "$(dirname "${BASH_SOURCE[0]}")/factory-claim-release-generation.sh" ]]; then
  source "$(dirname "${BASH_SOURCE[0]}")/factory-claim-release-generation.sh"; source "$(dirname "${BASH_SOURCE[0]}")/factory-placeholder-ci-repair.sh"
else
  source .github/scripts/factory-claim-release-generation.sh; source .github/scripts/factory-placeholder-ci-repair.sh
fi
FACTORY_PUSH_BLOCKED_REASON=''

# Function areas live beside this entry and are collected in sorted order; add a
# new area as a new file here instead of growing this entry. The line
# `ensure_owner_label` below is a sentinel: free-model-factory-worker.sh sources
# everything above it (process substitution), so declarations here must stay
# above it and the legacy main loop must stay below it.
# shellcheck source=/dev/null
_factory_modules_dir="$(dirname "${BASH_SOURCE[0]}")/free-model-factory-worker-primitives"
[[ -d "$_factory_modules_dir" ]] || _factory_modules_dir=".github/scripts/free-model-factory-worker-primitives"
for _factory_module in "$_factory_modules_dir"/[0-9]*.sh; do
  [[ -e "$_factory_module" ]] || continue
  source "$_factory_module"
done
unset _factory_module _factory_modules_dir


ensure_owner_label
stage_trusted_guard
stage_trusted_review_controller
release_owned_targets 'previous-run-stale-lease'
trap 'release_owned_targets session-end-handoff || true' EXIT
log "starting fixed-model session with runtime ${RUNTIME_MODEL}; budget ${BUDGET_SECONDS}s"

while (( $(remaining) > 480 )); do
  MODE=''
  NUMBER=''
  BRANCH=''

  while IFS= read -r candidate; do
    [[ -n "$candidate" ]] || continue
    contains_skip_pr "$candidate" && continue
    NUMBER="$candidate"
    MODE='pr'
    BRANCH="$(gh pr view "$NUMBER" --json headRefName --jq .headRefName)"
    break
  done < <(choose_existing_pr)

  if [[ -z "$NUMBER" ]]; then
    for selector in 'user-reported bug' 'bug' 'ralph-task'; do
      read -r -a labels <<< "$selector"
      while IFS= read -r candidate; do
        [[ -n "$candidate" ]] || continue
        if claim_issue "$candidate"; then
          NUMBER="$candidate"
          MODE='issue'
          BRANCH="factory/${WORKER}-${NUMBER}-${BRANCH_SUFFIX}"
          break 2
        fi
      done < <(choose_issue "${labels[@]}")
    done
  fi

  if [[ -z "$NUMBER" ]]; then
    while IFS= read -r candidate; do
      [[ -n "$candidate" ]] || continue
      contains_skip_pr "$candidate" && continue
      if claim_unowned_pr "$candidate"; then
        NUMBER="$candidate"
        MODE='pr'
        BRANCH="$(gh pr view "$NUMBER" --json headRefName --jq .headRefName)"
        log "adopted unowned PR #${NUMBER} on ${BRANCH}"
        break
      fi
    done < <(choose_unowned_pr)
  fi

  if [[ -z "$NUMBER" ]]; then
    while IFS= read -r candidate; do
      [[ -n "$candidate" ]] || continue
      if claim_issue "$candidate"; then
        NUMBER="$candidate"
        MODE='issue'
        BRANCH="factory/${WORKER}-${NUMBER}-${BRANCH_SUFFIX}"
        log "ordinary executable backlog unavailable; entering required #679 child #${NUMBER}"
        break
      fi
    done < <(choose_backlog_zero_child)
  fi

  if [[ -z "$NUMBER" ]]; then
    log 'no selectable ordinary target or unowned #679 child is currently available; refusing to report this as productive work'
    break
  fi

  checkout_target "$MODE" "$NUMBER" "$BRANCH"
  available="$(remaining)"
  agent_timeout=$((available - 240))
  (( agent_timeout < 300 )) && break

  agent_attempt=1
  agent_status=0
  transient_failure=0
  while :; do
    set +e
    run_agent "$MODE" "$NUMBER" "$agent_timeout"
    agent_status=$?
    set -e
    log "agent exit status ${agent_status} for ${MODE} #${NUMBER}"

    if (( agent_status == 0 )); then
      transient_failure=0
      break
    fi
    if ! is_transient_agent_failure "$agent_status"; then
      transient_failure=0
      break
    fi

  transient_failure=1
  if is_model_cooldown_failure; then
    log 'OmniRoute reported model cooldown; ending this assignment without another retry'
    break
  fi
  log 'transient provider/runtime interruption; allowing OmniRoute to adapt the upstream route'
    [[ -z "$(git status --porcelain)" ]] || break
    (( agent_attempt < MAX_AGENT_ATTEMPTS )) || break
    (( $(remaining) > 540 )) || break

    sleep_for="$TRANSIENT_BACKOFF_SECONDS"
    max_sleep=$(( $(remaining) - 540 ))
    (( sleep_for > max_sleep )) && sleep_for="$max_sleep"
    (( sleep_for > 0 )) && sleep "$sleep_for"
    agent_attempt=$((agent_attempt + 1))
    available="$(remaining)"
    agent_timeout=$((available - 240))
      (( agent_timeout >= 300 )) || break
  done

  if [[ "$MODE" == 'issue' ]]; then
    if pr="$(persist_issue_pr "$NUMBER" "$BRANCH")"; then
      if ! record_pr_provenance "$pr" "$NUMBER"; then
        log "PR #${pr} could not prove the issue assignment survived through persistence; closing it fail-closed"
        gh pr close "$pr" --comment 'Closed because durable factory provenance could not be established before handoff.' >/dev/null 2>&1 || true
        SKIP_PRS+=("$pr")
        continue
      fi
      replace_labels "$pr" "$OWNER" 'factory:review'
      # record_contribution only accepts a factory pull request, and a freshly
      # created PR has no labels yet. Record after the label write so the
      # producer's own head is covered by trusted provenance.
      record_head_contribution "$pr" 'pr-opened-handoff' || true
      log "opened/updated PR #${pr} for issue #${NUMBER}"
      release_target "$NUMBER" 'factory:review' 'pr-opened-handoff' 'issue'
      release_target "$pr" 'factory:review' 'pr-opened-handoff' 'pr'
      SKIP_PRS+=("$pr")
    elif (( transient_failure == 1 )); then
      log "issue #${NUMBER} produced no changes because the OmniRoute upstream was interrupted; releasing without marking the issue blocked"
      release_target "$NUMBER" 'factory:building' 'transient-model-interruption' 'issue'
    else
      log "issue #${NUMBER} produced no persisted change; recording a bounded retry attempt"
      release_target "$NUMBER" 'factory:building' 'no-persisted-change-handoff' 'issue'
    fi
    continue
  fi

  if persist_pr_changes "$NUMBER" "$BRANCH"; then
    log "pushed repairs to PR #${NUMBER}; review/CI must refresh"
    record_head_contribution "$NUMBER" 'repairs-pushed-handoff' || true
    release_pr_and_issue "$NUMBER" "$BRANCH" 'factory:review' 'repairs-pushed-handoff'
    SKIP_PRS+=("$NUMBER")
    continue
  fi

  current="$(git rev-parse HEAD)"
  if [[ "$SOURCE" != 'kilo-auto' ]] && \
    grep -q 'FACTORY_GATE_READY' "/tmp/opencode-factory-${WORKER}.log"; then
    # Merge only through the canonical current-commit route: the trusted controller
    # gates (issue acceptance, exact-commit review/CI, substantive delivery and a
    # fresh declared/native dependency check) must return JSON decision "pass",
    # the head is pinned with --match-head-commit, and closure must use the
    # trusted staged post-merge policy. Never run a PR-branch-controlled gate and
    # never close the issue with a raw issue-close command.
    if factory_merge_with_canonical_gates "$NUMBER" "$current"; then
      log "trusted controller gates passed for PR #${NUMBER}; merged ${current}; post-merge closure ${FACTORY_CLOSURE_STATUS}: ${FACTORY_CLOSURE_OUTCOME}"
    else
      merge_route_status=$?
      case "$merge_route_status" in
        3)
          # The merge landed but the canonical closure policy did not complete.
          # Leave the issue open with the durable closure reason instead of
          # treating the merge as feature acceptance.
          log "merged PR #${NUMBER}, but post-merge closure did not complete (${FACTORY_CLOSURE_STATUS}: ${FACTORY_CLOSURE_OUTCOME}); issue left open"
          # The merge landed, so the PR is closed; skip it anyway so this
          # session never re-enters the merge route for the same target.
          SKIP_PRS+=("$NUMBER")
          ;;
        2)
          log "merge command failed for PR #${NUMBER} at ${current}; leaving it open for another route"
          # The PR is still open and still leased to this worker. Release the
          # lease first so a peer can retry without waiting for this session to
          # end, then skip it so choose_existing_pr does not hand it straight
          # back for another full agent run.
          if [[ "$SOURCE" != 'kilo-auto' ]]; then
            release_pr_and_issue "$NUMBER" "$BRANCH" 'factory:review' 'merge-failed'
          fi
          SKIP_PRS+=("$NUMBER")
          ;;
        *)
          log "trusted controller gates for PR #${NUMBER} decision=${FACTORY_MERGE_GATE_DECISION:-empty}; not merging (reason: ${FACTORY_MERGE_GATE_REASON:-no reason})"
          # Do not merge: release lease and select other work. A retry decision
          # (for example pending required CI) is not a reason to run this PR
          # again in the same session, and the released lease lets
          # choose_unowned_pr hand it straight back. Record it in SKIP_PRS so
          # the session spends its budget on other targets instead.
          reason="gate-denied: ${FACTORY_MERGE_GATE_REASON:-no reason}"
          stage='factory:review'
          if [[ "$FACTORY_MERGE_GATE_DECISION" == 'deny' ]]; then
            stage='factory:blocked'
          fi
          if [[ "$SOURCE" != 'kilo-auto' ]]; then
            release_pr_and_issue "$NUMBER" "$BRANCH" "$stage" "$reason"
          fi
          SKIP_PRS+=("$NUMBER")
          ;;
      esac
    fi
    continue
  fi

  if (( transient_failure == 1 )); then
    log "PR #${NUMBER} was interrupted transiently with no persisted edits; releasing the lease and selecting other work"
    release_pr_and_issue "$NUMBER" "$BRANCH" 'factory:review' 'transient-model-interruption'
  else
    log "PR #${NUMBER} is not merge-eligible now; releasing the lease for cross-worker takeover"
    release_pr_and_issue "$NUMBER" "$BRANCH" 'factory:review' 'not-merge-eligible-handoff'
  fi
  SKIP_PRS+=("$NUMBER")
done

log "session complete; remaining budget $(remaining)s"
