#!/usr/bin/env bash
set -Eeuo pipefail
validated="$(printf '%s' "$FACTORY_ASSIGNMENT" | python3 .github/scripts/factory-work-controller.py validate-assignment --worker "$FACTORY_WORKER")"
# Dispatch leases from a snapshot; a PR can enter CI or change stage
# before this trusted read. That race is a clean skip: the pre-session
# cleanup discharges the lease and no model starts.
if [[ "$(jq -r '.kind // empty' <<< "$validated")" == none ]]; then
  skip_reason="$(jq -r '.detail // "assignment is no longer executable"' <<< "$validated")"
  echo "::notice::Skipping the assignment: $skip_reason"
  echo "skip=true" >> "$GITHUB_OUTPUT"
  echo "skip_reason=$skip_reason" >> "$GITHUB_STEP_SUMMARY"
  exit 0
fi
# A review's CI receipt is a trusted output, never copied from the raw input.
review_ci="$(jq -c '.review_ci // empty' <<< "$validated")"; if [[ -n "$review_ci" ]]; then echo "review_ci=$review_ci" >> "$GITHUB_OUTPUT"; fi
lease_verdict="$(jq -r '.lease_verdict // empty' <<< "$validated")"; [[ "$lease_verdict" == clear ]] || { echo "::error::Trusted assignment omitted a verified clear lease verdict (${lease_verdict:-missing})" >&2; exit 1; }; echo "lease_verdict=$lease_verdict" >> "$GITHUB_OUTPUT"
# Only a verified operator claim (baste run --force, baste unstick) is forced.
operator_forced="$(jq -r 'if .operator_forced == true then "true" else "false" end' <<< "$validated" 2>/dev/null || echo false)"
if [[ "$REQUESTED_MODEL" != auto || "$REQUESTED_PROVIDER" != auto ]]; then
  slot="$(python3 .github/scripts/factory_worker_slots.py resolve --worker "$FACTORY_WORKER")"
  worker_source="$(jq -er '.source' <<< "$slot")"
  if [[ "$REQUESTED_PROVIDER" != auto && "$worker_source" != "$REQUESTED_PROVIDER" ]]; then
    echo '::error::Operator-pinned provider differs from leased worker' >&2
    exit 1
  fi
  if [[ "$REQUESTED_MODEL" != auto ]]; then
    python3 - "$worker_source" "$REQUESTED_MODEL" <<'PY'
import sys
sys.path.insert(0, '.github/scripts')
from factory_manual_model import validate_model_syntax
validate_model_syntax(sys.argv[1], sys.argv[2])
PY
  fi
fi
forced_note="$RUNNER_TEMP/factory-forced-exclusion-note"
snapshot="$(python3 .github/scripts/factory_state_operations.py export-model-exclusions --repo "$GITHUB_REPOSITORY" --worker "$FACTORY_WORKER" --requested-model "$REQUESTED_MODEL" --operator-forced "$operator_forced" 2> "$forced_note")" || {
  cat "$forced_note" >&2
  exit 1
}
if [[ "$operator_forced" == true && -s "$forced_note" ]]; then
  echo "::notice::$(head -c 400 "$forced_note" | tr '\n' ' ')"
  { echo "### Operator-forced model"; echo; head -c 400 "$forced_note"; echo; } >> "$GITHUB_STEP_SUMMARY"
fi
jq -e 'type == "object"' <<< "$snapshot" >/dev/null
echo "exclusions=$snapshot" >> "$GITHUB_OUTPUT"
# Compact proven-only copy: this travels as a job output and then one
# FACTORY_CANDIDATE_HEALTH env string, which Linux caps at 131072 bytes.
# The full export outgrew that and bash could not start the reserve step.
candidate_health="$(python3 .github/scripts/factory_state_operations.py export-candidate-health --compact-for-env --repo "$GITHUB_REPOSITORY")"
jq -e '.models | type == "array"' <<< "$candidate_health" >/dev/null
if [[ "${#candidate_health}" -ge 100000 ]]; then
  echo '::warning::candidate health snapshot too large for env transport; dropping advisory proven-model evidence' >&2
  candidate_health='{"models":[]}'
fi
echo "candidate_health=$candidate_health" >> "$GITHUB_OUTPUT"
fleet_sources="$(python3 .github/scripts/factory_state_operations.py export-fleet-failover-sources --repo "$GITHUB_REPOSITORY" --worker "$FACTORY_WORKER")"
jq -e 'type == "array" and all(.[]; type == "string")' <<< "$fleet_sources" >/dev/null
echo "fleet_sources=$fleet_sources" >> "$GITHUB_OUTPUT"
# A review must not run on the model that authored the current head.
# Resolve it once here and hand the excluded models to selection.
review_authors='[]'
if jq -e '.kind == "pr" and .stage == "factory:review"' <<< "$FACTORY_ASSIGNMENT" >/dev/null; then
  review_pr="$(jq -er '.number' <<< "$FACTORY_ASSIGNMENT")"
  review_authors="$(python3 .github/scripts/factory_review_model_guard.py authors --repo "$GITHUB_REPOSITORY" --pr "$review_pr")" \
    || review_authors='[]'
  # A model whose repair verdict named no finding sits out the next review.
  if avoided="$(python3 .github/scripts/factory_self_heal.py --repo "$GITHUB_REPOSITORY" avoided-reviewers --pr "$review_pr")" &&
     jq -e 'type == "array"' <<< "$avoided" >/dev/null 2>&1; then
    review_authors="$(jq -cn --argjson a "$review_authors" --argjson b "$avoided" '($a + $b) | unique' 2>/dev/null || echo "$review_authors")"
  fi
fi
jq -e 'type == "array" and all(.[]; type == "string")' <<< "$review_authors" >/dev/null || review_authors='[]'
echo "review_authors=$(jq -c . <<< "$review_authors")" >> "$GITHUB_OUTPUT"
