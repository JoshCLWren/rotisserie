#!/usr/bin/env bash
set -Eeuo pipefail
# OpenCode Go free models still use the OIDC exchange. A failure only
# removes the Go catalog from this selection; it is not a provider ban.
source .github/scripts/factory_opencode_go_oidc.sh
factory_opencode_go_oidc || true
exclusions_file="$RUNNER_TEMP/factory-trusted-model-exclusions.json"
printf '%s\n' "$EXCLUSIONS_JSON" > "$exclusions_file"
fleet_file="$RUNNER_TEMP/factory-fleet-sources.json"
printf '%s\n' "$FLEET_SOURCES_JSON" > "$fleet_file"
claim_id="$(jq -r '.claim_id // empty' <<< "$FACTORY_ASSIGNMENT")"
[[ -n "$claim_id" ]] || { echo '::error::assignment has no claim id' >&2; exit 1; }
if ! pairs="$(python3 .github/scripts/factory_model_reservation.py \
    --repo "$GITHUB_REPOSITORY" --worker "$FACTORY_WORKER" --claim-id "$claim_id" \
    --source auto --fleet-sources-file "$fleet_file" \
    --exclusions-file "$exclusions_file" \
    --review-authors "$REVIEW_AUTHORS_JSON" \
    --requested-model "$REQUESTED_MODEL" --requested-provider "$REQUESTED_PROVIDER" \
    --count 2 --rotation "${GITHUB_RUN_ID:-0}" \
    --catalog-cache "$RUNNER_TEMP/factory-fleet-catalogs.json")"; then
  pairs='{"pairs":[],"reason":"trusted model reservation failed"}'
fi
if ! jq -e '.pairs | type == "array"' <<< "$pairs" >/dev/null 2>&1; then
  pairs='{"pairs":[],"reason":"trusted model reservation returned invalid JSON"}'
fi
echo "reserved_pairs=$(jq -c '.pairs' <<< "$pairs")" >> "$GITHUB_OUTPUT"
mode="$(jq -r '.pairs[0].mode // "none"' <<< "$pairs")"
echo "reserved_mode=$mode" >> "$GITHUB_OUTPUT"
echo "Reserved model pairs: $(jq -c '.pairs' <<< "$pairs")"
if [[ "$mode" == none && "$REQUESTED_MODEL" == auto ]]; then
  echo '::warning::No provider/model pair was reserved; the model job will report no_capacity'
fi
