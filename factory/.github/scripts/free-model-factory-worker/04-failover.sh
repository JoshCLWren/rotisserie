#!/usr/bin/env bash
# Provider failover selection — split from free-model-factory-worker.sh (sourced by the entry loader; do not run directly).
# New functions for this area belong in a new file in this directory.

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
      # An account-scoped refusal (auth, account quota) blocks the whole
      # source: never burn a reserved same-source sibling on it.
      local reserved_source blocked_source
      reserved_source="$(jq -r '.source' <<< "$reserved_json")"
      for blocked_source in "${blocked_providers[@]}" "${exhausted_accounts[@]}"; do
        if [[ "$reserved_source" == "$blocked_source" ]]; then
          log "Skipping reserved $reserved_source pair: source blocked by an account-scoped refusal"
          reserved_json=""
          break
        fi
      done
      [[ -n "$reserved_json" ]] || continue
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
