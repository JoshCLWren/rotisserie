#!/usr/bin/env bash
# Model failover staging and work checkpoints — split from free-model-factory-worker.sh (sourced by the entry loader; do not run directly).
# New functions for this area belong in a new file in this directory.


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

factory_opencode_go_refresh() {
  [[ -n "${OPENCODE_GO_CLIENT_ID:-}" ]] || return 1
  local helper="${FACTORY_TRUSTED_FAILOVER_DIR:-}/factory_opencode_go_oidc.sh"
  [[ -f "$helper" ]] || return 1
  # This helper was staged from trusted main before any PR checkout.
  # shellcheck source=/dev/null
  source "$helper"
  factory_opencode_go_oidc
}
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
  # Record current-commit validation; canonical open work branches are retained.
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
