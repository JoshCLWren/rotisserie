#!/usr/bin/env bash
set -Eeuo pipefail
slot="$(python3 .github/scripts/factory_worker_slots.py resolve --worker "$REQUESTED_WORKER")"
worker="$(jq -er '.worker' <<< "$slot")"
source="$(jq -er '.source' <<< "$slot")"
minute="$(jq -er '.minute' <<< "$slot")"
scheduler="$(jq -er '.scheduler' <<< "$slot")"
display="$(jq -er '.display_name' <<< "$slot")"
model=''
runtime_model=''
deepseek_mode=normal
branch_suffix="$source"
configure_adapter=false
case "$source" in
  opencode-free)
    # Keep already-leased work eligible for fleet fallback when
    # authentication fails. The dispatcher gates new Go claims.
    configured=true
    if [[ "${FACTORY_GO_TOKEN_READY:-}" == true ]]; then
      reason='Go-service-account-authenticated'
    else
      reason='Go-service-account-oidc-unavailable-try-fleet'
    fi
    ;;
  openrouter-free|kilo-auto)
    configured=true
    reason='catalog-discovery-at-execution'
    ;;
  omniroute-free)
    if [[ "${FACTORY_OMNIROUTE_ENABLED:-off}" =~ ^(1|on|true|yes)$ ]] &&
       [[ -n "${OMNIROUTE_API_KEY:-}" && -n "${OMNIROUTE_BASE_URL:-}" ]]; then
      configured=true
      reason='configured-omniroute'
    else
      configured=false
      reason='omniroute-unconfigured'
    fi
    ;;
  *)
    # The integration registry checks credentials without any model ID.
    resolution="$(python3 .github/scripts/factory_provider_registry.py credentials --source "$source")"
    configured="$(jq -er '.configured | tostring' <<< "$resolution")"
    reason="$(jq -er '.reason' <<< "$resolution")"
    configure_adapter="$(jq -er '.configure_adapter | tostring' <<< "$resolution")"
    ;;
esac
{
  echo "deepseek_mode=$deepseek_mode"
  echo "worker=$worker"
  echo "source=$source"
  echo "model=$model"
  echo "runtime_model=$runtime_model"
  echo "minute=$minute"
  echo "scheduler=$scheduler"
  echo "display=$display"
  echo "branch_suffix=$branch_suffix"
  echo "configure_adapter=$configure_adapter"
  echo "configured=$configured"
  echo "reason=$reason"
} >> "$GITHUB_OUTPUT"
if [[ "$REQUESTED_MODEL" != auto && "$source" == opencode-free && "${FACTORY_GO_TOKEN_READY:-}" != true ]]; then
  configured=false
  reason='exact-Go-request-requires-valid-OIDC'
  echo "configured=false" >> "$GITHUB_OUTPUT"
  echo "reason=$reason" >> "$GITHUB_OUTPUT"
fi
printf 'Factory %s assigned dynamic provider slot: source=%s configured=%s\n' \
  "$worker" "$source" "$configured"
