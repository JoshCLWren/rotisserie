#!/usr/bin/env bash
# Checkpoint, model-failover and provider-refresh helpers for the fixed-model
# factory worker.
#
# Extracted from free-model-factory-worker.sh so that file can shrink below its
# file-size baseline without moving startup logic: this module holds function
# definitions only. It is sourced beside the other worker helper modules, which
# supply log/remaining/record_terminal_outcome/adopt_persisted_work; functions
# resolve worker-local dependencies at call time.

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
account_wide_failure() {
  grep -Eqi "$ACCOUNT_REFUSAL_RE" "/tmp/opencode-factory-$WORKER.log"
}
# OpenCode prints some provider account refusals (Pollinations "doesn't have
# enough credits") and still exits 0. A fast, edit-free zero exit whose log
# carries such a refusal never reached the model: treat it as the provider
# failure it is so the lease fails over instead of burning a review attempt.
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
    next_source="$(jq -er '.source' <<< "$next_json")" || return 1
    next_model="$(jq -er '.model' <<< "$next_json")" || return 1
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

# A model that exits cleanly without touching the work gets replaced in this
# run, so each next model costs no new dispatch or worker setup. A PR repair
# that reports ready, any review, and any edit or commit keep the normal path.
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

# Spread automatic first-inference bursts without introducing a lease or a
# provider attempt. Jitter happens BEFORE the execution-candidate marker.
factory_inference_jitter() {
  [[ "${FACTORY_EXACT_MODEL:-auto}" == auto && "${FACTORY_EXACT_SOURCE:-auto}" == auto ]] || return 0
  (( agent_attempt == 1 )) || return 0
  [[ "${FACTORY_FORK_STATIC_REVIEW:-0}" != 1 ]] || return 0
  local jitter_ms
  jitter_ms=$(( (RANDOM * 32768 + RANDOM) % 5001 ))
  log "FACTORY_INFERENCE_JITTER: delay_ms=${jitter_ms}"
  sleep "$(printf '%d.%03d' "$((jitter_ms / 1000))" "$((jitter_ms % 1000))")"
}
