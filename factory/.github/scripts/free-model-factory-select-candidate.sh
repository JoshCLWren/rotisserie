#!/usr/bin/env bash
set -Eeuo pipefail
discovery_outcome="$RUNNER_TEMP/factory-discovery-outcome"
# A pinned model is a preference unless the dispatcher marked the
# assignment exact-or-nothing; see factory_pinned_model.py.
exact_model="$(python3 .github/scripts/factory_pinned_model.py exact)"
effective_model="$REQUESTED_MODEL"
pin_reason=""
exclusions_file="$RUNNER_TEMP/factory-trusted-model-exclusions.json"
printf '%s\n' "$FACTORY_MODEL_EXCLUSIONS" > "$exclusions_file"
printf '%s\n' "$FACTORY_FLEET_SOURCES" > "$RUNNER_TEMP/factory-fleet-sources.json"
jq -e 'type == "object" and all(.[]; type == "array")' "$exclusions_file" >/dev/null || {
  printf 'control_plane_failure\tTrusted store model snapshot unavailable\n' > "$discovery_outcome"
  exit 1
}
selection=''
reserved_exact=false
source_wide=false
reserved_pairs="${FACTORY_RESERVED_PAIRS:-[]}"
reserved_count="$(jq 'length' <<< "$reserved_pairs" 2>/dev/null || echo 0)"
if [[ "$REQUESTED_MODEL" == auto ]]; then
  if [[ "$reserved_count" == 0 ]]; then
    printf 'no_capacity\tno provider/model pair was reserved by trusted preparation\n' > "$discovery_outcome"
    exit 1
  fi
  first_reserved="$(jq -c '.[0]' <<< "$reserved_pairs")"
  case "$(jq -r '.mode' <<< "$first_reserved")" in
    exact)
      reserved_source="$(jq -r '.source // empty' <<< "$first_reserved")"
      reserved_model="$(jq -r '.model // empty' <<< "$first_reserved")"
      # Owner pin: never dispatch a stale cross-pin reserved pair.
      if { [[ "$SOURCE" == meta && "$reserved_source" != meta ]] \
           || [[ "$SOURCE" != meta && "$reserved_source" == meta && "$REQUESTED_PROVIDER" != meta ]]; } \
         || { [[ "$reserved_source" == meta && "$reserved_model" != muse-ember-1.1 ]]; }; then
        printf 'no_capacity\tMeta lane is pinned to muse-ember-1.1; refusing reserved pair %s/%s\n' "$reserved_source" "$reserved_model" > "$discovery_outcome"
        exit 1
      fi
      selection="$first_reserved"
      reserved_exact=true
      ;;
    source)
      source_wide=true
      SOURCE="$(jq -r '.source' <<< "$first_reserved")"
      # A source-wide reservation serializes this source. Keep the
      # worker's own failover inside it; never cross to another pair.
      printf '%s\n' "$(jq -cn --arg s "$SOURCE" '[$s]')" > "$RUNNER_TEMP/factory-fleet-sources.json"
      ;;
    *)
      printf 'no_capacity\treserved model pair has an unknown mode\n' > "$discovery_outcome"
      exit 1
      ;;
  esac
fi
# A lane whose own catalog is fully cooling, unreadable or empty
# must not fail the dispatch. Select the next eligible pair across
# the trusted store fleet admission instead, exactly as the worker
# does after a failed attempt, and log the trusted transition.
fleet_fallback() {
  local reason="$1" fallback
  # A source-wide reservation has no second source to fall back to.
  if [[ "$source_wide" == true ]]; then
    if [[ "$REQUESTED_PROVIDER" != auto ]]; then
      printf 'no_capacity\tPinned provider %s has no eligible model\n' "$SOURCE" > "$discovery_outcome"
    else
      printf 'no_capacity\t%s; source-wide reservation for %s has no eligible candidate\n' "$reason" "$SOURCE" > "$discovery_outcome"
    fi
    exit 1
  fi
  # Owner pin: a Meta lane with no eligible Meta model is
  # no_capacity; it never selects across the eligible fleet.
  if [[ "$SOURCE" == meta ]]; then
    printf 'no_capacity\tMeta lane is pinned to muse-ember-1.1; no eligible Meta model (%s)\n' "$reason" > "$discovery_outcome"
    exit 1
  fi
  # A pinned provider is never switched: an empty own catalog is no_capacity.
  if [[ -n "$pin_reason" || "$REQUESTED_PROVIDER" != auto ]]; then
    python3 .github/scripts/factory_pinned_model.py exhausted \
      --requested-model "$REQUESTED_MODEL" --source "$SOURCE" --reason "$reason" \
      --pin-reason "$pin_reason" --outcome-file "$discovery_outcome"
    exit 1
  fi
  if fallback="$(python3 .github/scripts/factory_model_failover.py \
      --source "$SOURCE" --worker "$WORKER" \
      --rotation "${GITHUB_RUN_ID:-0}" \
      --exclusions-file "$exclusions_file" \
      --eligible-sources-file "$RUNNER_TEMP/factory-fleet-sources.json" \
      --fleet-catalog-cache "$RUNNER_TEMP/factory-fleet-catalogs.json" \
      --blocked-provider "$SOURCE")"; then
    echo "Factory $WORKER lane $SOURCE: $reason; selecting across the eligible fleet"
    selection="$fallback"
    return 0
  fi
  printf 'no_capacity\t%s; no eligible fleet candidate\n' "$reason" > "$discovery_outcome"
  exit 1
}
if [[ "$REQUESTED_MODEL" != auto ]]; then
  pin_error="$RUNNER_TEMP/factory-pinned-model-error"
  if ! selection="$(python3 .github/scripts/factory_manual_model.py \
      --source "$SOURCE" --model "$REQUESTED_MODEL" \
      --exclusions-file "$exclusions_file" 2> "$pin_error")"; then
    selection=''
    pin_reason="$(python3 .github/scripts/factory_pinned_model.py unavailable \
      --requested-model "$REQUESTED_MODEL" --exact "$exact_model" \
      --error-file "$pin_error" --outcome-file "$discovery_outcome")" || {
      echo "::error::Exact requested model could not be selected; no provider fallback"
      exit 1
    }
    effective_model=auto
    echo "Factory $WORKER: pinned $REQUESTED_MODEL unavailable ($pin_reason); selecting the best eligible $SOURCE model"
  fi
fi
if [[ -z "$selection" ]]; then
# Selection happens after the relevant CLI is installed. Nothing
# uses a checked-in model ID, cost limit, or worker/model mapping.
case "$SOURCE" in
  kilo-auto)
    catalog="$RUNNER_TEMP/factory-kilo-catalog"
    if kilo models kilo --refresh > "$catalog"; then
      selection="$(python3 .github/scripts/factory_kilo_catalog.py \
        --catalog "$catalog" --worker "$WORKER" --rotation "${GITHUB_RUN_ID:-0}" \
        --exclusions-file "$exclusions_file")" \
        || fleet_fallback 'Kilo catalog has no eligible candidate'
    else
      fleet_fallback 'Kilo CLI catalog unavailable'
    fi
    ;;
  opencode-free)
    catalog="$RUNNER_TEMP/factory-go-catalog.json"
    required_model_args=()
    if [[ "$effective_model" != auto ]]; then
      required_model_args+=(--required-model "$effective_model")
    fi
    selection="$(python3 .github/scripts/factory_opencode_go.py \
      --worker "$WORKER" --rotation "${GITHUB_RUN_ID:-0}" \
      --exclusions-file "$exclusions_file" --catalog-output "$catalog" \
      "${required_model_args[@]}")" \
      || fleet_fallback 'Go key or free catalog unavailable'
    ;;
  openrouter-free|vercel-ai-gateway)
    selection="$(python3 .github/scripts/factory_published_model_catalog.py \
      --source "$SOURCE" --worker "$WORKER" --rotation "${GITHUB_RUN_ID:-0}" \
      --exclusions-file "$exclusions_file")" \
      || fleet_fallback 'published catalog has no eligible candidate'
    ;;
  omniroute-free)
    catalog="$RUNNER_TEMP/factory-omniroute-catalog.json"
    curl --silent --show-error --fail-with-body \
      --connect-timeout 5 --max-time 30 --retry 5 --retry-all-errors --retry-delay 5 \
      --header "Authorization: Bearer ${OMNIROUTE_API_KEY}" \
      "${OMNIROUTE_BASE_URL%/}/models" > "$catalog" || {
      printf 'provider_failure\tOmniRoute catalog unavailable\n' > "$discovery_outcome"
      exit 1
    }
    selection="$(python3 .github/scripts/factory_runtime_model_select.py \
      --source "$SOURCE" --worker "$WORKER" --rotation "${GITHUB_RUN_ID:-0}" --catalog-json "$catalog" \
      --exclusions-file "$exclusions_file")"
    ;;
  *)
    selection="$(python3 .github/scripts/factory_runtime_model_select.py \
      --source "$SOURCE" --worker "$WORKER" --rotation "${GITHUB_RUN_ID:-0}" \
      --exclusions-file "$exclusions_file")" \
      || fleet_fallback 'provider catalog has no eligible candidate'
    ;;
esac

fi
selected_source="$(jq -r '.source // empty' <<< "$selection")"
selected_source="${selected_source:-$SOURCE}"
# Prefer an eligible model whose last real outcome proved coding
# work on this lane's provider. Advisory: any failure keeps the
# lane's own pick, and cooled models stay excluded either way.
if [[ "$effective_model" == auto && "$reserved_exact" != true && "$selected_source" == "$SOURCE" ]]; then
  proven_args=(--source "$SOURCE" --worker "$WORKER" --proven-only
    --rotation "${GITHUB_RUN_ID:-0}" --exclusions-file "$exclusions_file")
  case "$SOURCE" in
    opencode-free) proven_args+=(--catalog-json "${catalog:-/nonexistent}") ;;
    kilo-auto) proven_args+=(--catalog-file "${catalog:-/nonexistent}") ;;
    *) proven_args+=(--catalog-cache "$RUNNER_TEMP/factory-proven-catalog.json") ;;
  esac
  if proven="$(python3 .github/scripts/factory_model_failover.py "${proven_args[@]}" 2>/dev/null)"; then
    selection="$proven"
    echo "Factory $WORKER prefers proven $(jq -r '.model' <<< "$selection") on $SOURCE"
  fi
fi
# Prefer authenticated Go free models across the existing fleet.
# No extra OpenCode route, worker identity, or provider-wide ban.
if [[ "$effective_model" == auto && "$reserved_exact" != true && "$source_wide" != true && "$REQUESTED_PROVIDER" == auto && "$SOURCE" != meta && "$selected_source" != meta && -n "${OPENCODE_API_KEY:-}" ]] &&
   jq -e 'index("opencode-free") != null' "$RUNNER_TEMP/factory-fleet-sources.json" >/dev/null; then
  go_args=(--worker "$WORKER" --rotation "${GITHUB_RUN_ID:-0}"
    --exclusions-file "$exclusions_file")
  if [[ -f "$RUNNER_TEMP/factory-go-catalog.json" ]]; then
    go_args+=(--catalog-json "$RUNNER_TEMP/factory-go-catalog.json")
  fi
  if go_pick="$(python3 .github/scripts/factory_opencode_go.py "${go_args[@]}" 2>/dev/null)"; then
    selection="$go_pick"
    selected_source=opencode-free
  fi
fi
model="$(jq -er '.model' <<< "$selection")"
runtime_model="$(jq -er '.runtime_model' <<< "$selection")"
# Known self-review cannot count at the merge gate, so never spend a
# review session on it: re-pick across the eligible fleet, treating
# each head-author pick as attempted. Operator pins are respected,
# but a fallback from an unavailable pin is not a pin.
if [[ "$effective_model" == auto && "$reserved_exact" != true ]]; then
  avoided=()
  while why="$(python3 .github/scripts/factory_review_model_guard.py check \
      --authors-json "${FACTORY_REVIEW_AUTHORS:-[]}" --model "$runtime_model")"; do
    echo "Factory $WORKER: $why; selecting a different reviewer model"
    if [[ "$REQUESTED_PROVIDER" == auto && "$source_wide" != true && "$SOURCE" != meta && "$selected_source" != meta ]]; then
      avoided+=(--attempted-pair "$(jq -cn --arg s "$selected_source" --arg m "$model" '[$s, $m]')")
      repick=(--eligible-sources-file "$RUNNER_TEMP/factory-fleet-sources.json"
        --fleet-catalog-cache "$RUNNER_TEMP/factory-fleet-catalogs.json")
    else
      # An operator-pinned provider stays pinned: re-pick inside its
      # own catalog only, never across the fleet.
      avoided+=(--attempted "$model")
      case "$SOURCE" in
        opencode-free) repick=(--catalog-json "${catalog:-/nonexistent}") ;;
        kilo-auto) repick=(--catalog-file "${catalog:-/nonexistent}") ;;
        *) repick=(--catalog-cache "$RUNNER_TEMP/factory-proven-catalog.json") ;;
      esac
    fi
    if (( ${#avoided[@]} > 32 )) || ! selection="$(python3 .github/scripts/factory_model_failover.py \
        --source "$SOURCE" --worker "$WORKER" \
        --rotation "${GITHUB_RUN_ID:-0}" \
        --exclusions-file "$exclusions_file" \
        "${repick[@]}" "${avoided[@]}")"; then
      # Each avoided pick was an eligible model outside exclusions that
      # authored the current head; failover exhaustion means none other remains.
      picked=$(( ${#avoided[@]} / 2 ))
      scope="$picked"
      if (( ${#avoided[@]} > 32 )); then scope="at least $picked"; fi
      authors="$(jq 'length' <<< "${FACTORY_REVIEW_AUTHORS:-[]}" 2>/dev/null || echo unknown)"
      reason="No reviewer model: ${scope} model(s) outside exclusions are eligible and all ${picked} authored the current head (${authors} head author model(s) recorded); the review waits for a non-author model"
      printf 'no_capacity\t%s\n' "$reason" > "$discovery_outcome"
      echo "::error::$reason"
      exit 1
    fi
    selected_source="$(jq -r '.source // empty' <<< "$selection")"
    selected_source="${selected_source:-$SOURCE}"
    model="$(jq -er '.model' <<< "$selection")"
    runtime_model="$(jq -er '.runtime_model' <<< "$selection")"
  done
fi
if [[ "$effective_model" != auto && "$runtime_model" != "$REQUESTED_MODEL" ]]; then
  echo '::error::Selected model differs from explicit requested model'
  exit 1
fi
selection_reason="$(jq -r '.selection_reason // "requested model"' <<< "$selection")"
echo "[factory-model-selection] $(jq -cn --arg s "$selected_source" --arg m "$model" \
  --arg k "${FACTORY_ACTION_KIND:-}" --arg r "$selection_reason" \
  '{source: $s, model: $m, kind: $k, reason: $r}')"
# Markdown backticks in this printf format are intentional.
# shellcheck disable=SC2016
printf '### Model selection\n\n`%s` / `%s` for `%s`: %s\n' \
  "$selected_source" "$model" "${FACTORY_ACTION_KIND:-unknown}" "$selection_reason" \
  >> "$GITHUB_STEP_SUMMARY"
configure_adapter="$(python3 - "$selected_source" <<'PY'
import sys
sys.path.insert(0, ".github/scripts")
from factory_provider_registry import PROVIDERS
print("true" if sys.argv[1] in PROVIDERS else "false")
PY
)"
if [[ "$selected_source" != "$SOURCE" ]]; then
  # Same trusted marker the worker emits on an in-lease switch; the
  # outcome projector only accepts a final source it can attest.
  echo "[factory:$WORKER][source:$selected_source][model:$model] FACTORY_FLEET_TRANSITION: source=$selected_source model=$model runtime=$runtime_model target=dispatch"
fi
{
  echo "source=$selected_source"
  echo "configure_adapter=$configure_adapter"
  echo "model=$model"
  echo "runtime_model=$runtime_model"
  echo "display=$selected_source · $model"
  echo "branch_suffix=$LANE_BRANCH_SUFFIX"
  echo "reason=selected-from-live-runtime-catalog"
  echo "requested_model=$REQUESTED_MODEL"
  echo "used_model=$runtime_model"
} >> "$GITHUB_OUTPUT"
echo "Factory $WORKER discovered $runtime_model; real work verifies callability"
fallback="$(python3 .github/scripts/factory_pinned_model.py note \
  --requested-model "$REQUESTED_MODEL" --used-model "$runtime_model" \
  --pin-reason "$pin_reason" \
  --run-url "${GITHUB_SERVER_URL:-https://github.com}/${GITHUB_REPOSITORY:-}/actions/runs/${GITHUB_RUN_ID:-0}")"
model_note="$(jq -r '.note' <<< "$fallback")"
echo "model_note=$model_note" >> "$GITHUB_OUTPUT"
if [[ -n "$model_note" ]]; then
  echo "::notice::$model_note"
  printf '### Model fallback\n\nRequested: `%s`\n\nUsed: `%s`\n\n%s\n' \
    "$REQUESTED_MODEL" "$runtime_model" "$model_note" >> "$GITHUB_STEP_SUMMARY"
  jq -r '.comment' <<< "$fallback" > "$RUNNER_TEMP/factory-model-fallback.md"
fi
