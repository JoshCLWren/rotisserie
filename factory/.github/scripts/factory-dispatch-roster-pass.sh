#!/usr/bin/env bash
set -Eeuo pipefail
controller='.github/scripts/factory-work-controller.py'
# Only advisory retry/loop history, model-exclusion rows,
# capacity-cooldown rows, worker-metrics rows, today's assignment
# counts and runtime-view rows are shared (raw rows for at most 60
# seconds; exact head/stage, deadlines, exemptions and ranking
# recomputed per worker). Each assignment still refreshes live
# claims/heads and changed comments before selecting its lease, and
# eligibility, budgets, WIP and leases always read live.
history_cache_dir="$(mktemp -d "$RUNNER_TEMP/factory-attempt-history.XXXXXX")"
export FACTORY_ATTEMPT_HISTORY_CACHE="$history_cache_dir/comments.json"
export FACTORY_ROSTER_REVIEW_ABORT_CACHE="$history_cache_dir/review-aborts.json"
mkdir -p "$RUNNER_TEMP/factory-roster-cache"
export FACTORY_ROSTER_HEALTH_CACHE="$RUNNER_TEMP/factory-roster-cache/model-health.json"
export FACTORY_ROSTER_DAILY_USAGE_CACHE="$history_cache_dir/daily-usage.json"
export FACTORY_ROSTER_STAGE_RETRY_CACHE="$history_cache_dir/stage-retry.json"
export FACTORY_ROSTER_LOOP_CACHE="$history_cache_dir/loop-holds.json"
export FACTORY_ROSTER_CAPACITY_CACHE="$history_cache_dir/capacity-cooldowns.json"
export FACTORY_ROSTER_EXCLUSIONS_CACHE="$history_cache_dir/model-exclusions.json"
export FACTORY_ROSTER_DAILY_CACHE="$history_cache_dir/daily-usage.json"
mkdir -p "$RUNNER_TEMP/factory-roster-cache"
export FACTORY_ROSTER_VIEW_CACHE="$RUNNER_TEMP/factory-roster-cache/runtime-view.json"
export FACTORY_ROSTER_METRICS_CACHE="$RUNNER_TEMP/factory-roster-cache/worker-metrics.json"
# Roster-pass telemetry (#273): assign processes append actual
# fetch counts here at exit; the record step after this one
# aggregates them with this step's start epoch into one store row.
export FACTORY_ROSTER_TELEMETRY_FILE="$history_cache_dir/roster-telemetry.jsonl"
echo "FACTORY_ROSTER_TELEMETRY_FILE=$FACTORY_ROSTER_TELEMETRY_FILE" >> "$GITHUB_ENV"
echo "FACTORY_ROSTER_PASSED_AT=$(date +%s)" >> "$GITHUB_ENV"
dispatch_assigned_worker() {
  local worker="$1"
  local assignment kind reason detail claim_id dispatch_output status entry_run_id

  if ! assignment="$(python3 "$controller" assign --worker "$worker" --batch-reconciled)"; then
    echo "Factory ${worker}: controller assignment failed" >&2
    return 1
  fi
  kind="$(jq -r '.kind // empty' <<< "$assignment" 2>/dev/null || true)"
  case "$kind" in
    none)
      reason="$(jq -r '.reason // "no_work"' <<< "$assignment" 2>/dev/null || echo no_work)"
      detail="$(jq -r '.detail // "no detail reported"' <<< "$assignment" 2>/dev/null || echo 'no detail reported')"
      if [[ "$reason" == budget_low || "$reason" == budget_exhausted ]]; then
        echo "Factory ${worker}: GitHub refused the budget (${detail}); ending this pass"
        return 2
      elif [[ "$reason" == retry_history_unavailable ]]; then
        echo "::warning::Factory ${worker}: ${detail}; deferring remaining assignments"
        return 3
      elif [[ "$reason" == "worker_unavailable" ]]; then
        unavailable_count=$(( ${unavailable_count:-0} + 1 ))
        echo "Factory ${worker}: unavailable this tick (${detail}); trying next worker"
      else
        echo "Factory ${worker}: no executable control-plane assignment (${reason}: ${detail})"
      fi
      return 0
      ;;
    issue|pr) ;;
    *)
      echo "Factory ${worker}: unusable controller response: ${assignment:-<empty>}" >&2
      # The response did not prove which claim (if any) this tick owns.
      return 1
      ;;
  esac

  claim_id="$(jq -r '.claim_id // empty' <<< "$assignment")"
  if [[ -z "$claim_id" ]]; then
    echo "Factory ${worker}: assignment lacks its claim receipt; refusing dispatch" >&2
    return 1
  fi
  echo "Factory ${worker} assignment: ${assignment}"
  echo "Starting Factory ${worker} (shared claim ${claim_id}; single dispatch)"
  # Submit exactly one POST. A transport failure may occur after GitHub
  # accepts it. Retrying or releasing on an unknown outcome could launch
  # another worker against the same target. GET/status reconciliation
  # owns recovery; the current store claim expires if no run exists.
  dispatch_output="$(gh api --include --method POST \
    "repos/${GITHUB_REPOSITORY}/actions/workflows/free-model-factory-entry.yml/dispatches" \
    -f ref=main -f "inputs[worker]=$worker" -f "inputs[assignment]=$assignment" 2>/dev/null)" || true
  # --include includes response headers. Never log them or the body.
  status="$(sed -n '1s/^HTTP\/[^ ]* \([0-9][0-9][0-9]\).*$/\1/p' <<< "$dispatch_output")"
  case "$status" in
    200|201|202|204)
      dispatched_count=$((dispatched_count + 1))
      entry_run_id="$(awk 'body { print } /^[[:space:]]*$/ { body=1 }' <<< "$dispatch_output" | jq -r '.workflow_run_id // empty' 2>/dev/null || true)"
      python3 .github/scripts/factory_active_workers.py note-dispatched --worker "$worker" --claim-id "$claim_id" --run-id "$entry_run_id" || true
      echo "Factory ${worker}: accepted shared claim ${claim_id} (HTTP ${status})"
      return 0
      ;;
    400|401|403|404|422)
      # A definite rejection of this one POST proves no Entry was queued.
      # Release the exact original claim using the fenced abort path;
      # never use the operator's worker-only release.
      echo "Factory ${worker}: rejected dispatch (HTTP ${status}), releasing claim ${claim_id}" >&2
      python3 "$controller" release --worker "$worker" --claim-id "$claim_id" \
        --reason "pre-session-abort-run-${GITHUB_RUN_ID}" || true
      ;;
    *)
      echo "Factory ${worker}: dispatch outcome unknown (HTTP ${status:-unavailable}); preserving claim ${claim_id} for liveness reconciliation" >&2
      python3 .github/scripts/factory_active_workers.py forget || true
      ;;
  esac
  return 1
}

# Existing sessions keep their pinned workflow and checkpoints across
# controller deployments. Lease expiry/liveness reconciliation recovers
# interruptions; a new main SHA is not a worker failure.

# Worker IDs are derived from provider integration metadata, never
# checked-in model pins. Catalog lookup happens inside the runner.
slots='.github/scripts/factory_worker_slots.py'
if [[ "$EVENT_NAME" == workflow_dispatch && -n "${DISPATCH_WORKER:-}" ]]; then
  python3 "$slots" resolve --worker "$DISPATCH_WORKER" >/dev/null
  workers="$(jq -nc --arg worker "$DISPATCH_WORKER" '[$worker]' \
    | python3 .github/scripts/factory_dispatch_credential_filter.py filter \
    | python3 .github/scripts/factory_quota_pause.py filter \
    | python3 .github/scripts/factory_source_budget.py filter \
    | python3 .github/scripts/factory_state_operations.py filter)"
  if [[ "$workers" == '[]' ]]; then
    echo "Requested worker ${DISPATCH_WORKER} is not currently dispatchable; no claim"
    echo "dispatched_count=0" >> "$GITHUB_OUTPUT"
    echo "dispatch_failed=false" >> "$GITHUB_OUTPUT"
    exit 0
  fi
elif [[ "$EVENT_NAME" == schedule || ( "$EVENT_NAME" == workflow_dispatch && "$DISPATCH_MODE" == roster ) ]]; then
  max_per_tick="${MAX_WORKERS_PER_TICK:-12}"
  [[ "$max_per_tick" =~ ^[1-9][0-9]*$ ]] || {
    echo 'MAX_WORKERS_PER_TICK must be positive' >&2
    exit 1
  }
  # The source-diverse offer is generated, not frozen in a TSV.
  # Filter-then-cap: fetch a generous bounded window (200 =
  # OFFER_FETCH_LIMIT in factory_worker_slots.py, roughly one
  # default slot round across all offered sources), run the
  # credential, quota, health and budget filters over the whole
  # window, rank, then apply per-source caps derived from store
  # budgets (advisory pacing; the atomic claim batch re-validates)
  # before the global tick ceiling. FACTORY_ENTRY_CAP further
  # down stays a safety ceiling, not a target.
  workers="$(python3 "$slots" offer --tick "${GITHUB_RUN_NUMBER:-0}" \
    --limit 200 \
    | python3 .github/scripts/factory_dispatch_credential_filter.py filter \
    | python3 .github/scripts/factory_quota_pause.py filter \
    | python3 .github/scripts/factory_source_budget.py filter \
    | python3 .github/scripts/factory_state_operations.py filter \
    | python3 .github/scripts/factory_state_operations.py rank \
    | python3 .github/scripts/factory_dispatch_caps.py filter \
    | jq -c --argjson cap "$max_per_tick" '.[:$cap]')"
  echo "Source-diverse dispatch: $(jq -r length <<< "$workers") eligible workers"
else
  source_count="$(python3 "$slots" sources | jq -r length)"
  # Same filter-then-cap pipeline as roster dispatch: generous
  # bounded fetch, filters over the whole window, per-source caps,
  # then the one-per-source smoke ceiling.
  workers="$(python3 "$slots" offer --tick "${GITHUB_RUN_NUMBER:-0}" \
    --limit 200 \
    | python3 .github/scripts/factory_dispatch_credential_filter.py filter \
    | python3 .github/scripts/factory_quota_pause.py filter \
    | python3 .github/scripts/factory_source_budget.py filter \
    | python3 .github/scripts/factory_state_operations.py filter \
    | python3 .github/scripts/factory_state_operations.py rank \
    | python3 .github/scripts/factory_dispatch_caps.py filter \
    | jq -c --argjson cap "$source_count" '.[:$cap]')"
  echo "Smoke/control-plane batch: $(jq -r length <<< "$workers") eligible workers"
fi

if [[ "$workers" == '[]' ]]; then
  # A nonempty roster can legitimately have zero executable workers:
  # every free provider may be cooling, out of daily budget, or
  # missing credentials. This is idle capacity, not a controller
  # failure, and must not trigger an unnecessary successor chain.
  if [[ "$EVENT_NAME" == schedule || ( "$EVENT_NAME" == workflow_dispatch && "$DISPATCH_MODE" == roster ) ]]; then
    echo 'No executable workers in this roster tick; cooldowns, quota and credentials remain authoritative'
    echo "dispatched_count=0" >> "$GITHUB_OUTPUT"
    echo "dispatch_failed=false" >> "$GITHUB_OUTPUT"
    exit 0
  fi
  # An explicit smoke run should never have an empty provider roster.
  echo 'Dispatcher resolved no workers for smoke run' >&2
  exit 1
fi

# All dispatch paths are filtered for credentials, quota, budget and
# runtime health before any worker is offered a lease.
if [[ "$workers" == '[]' ]]; then
  echo 'No eligible provider slots; retaining cooldown and lease safeguards'
  echo "dispatched_count=0" >> "$GITHUB_OUTPUT"
  echo "dispatch_failed=false" >> "$GITHUB_OUTPUT"
  exit 0
fi

echo 'Reconciling abandoned factory leases before assignment'
python3 "$controller" reconcile

capacity="$(python3 "$controller" capacity)"
echo "Entry capacity: ${capacity}"
remaining="$(jq -r '.remaining // empty' <<< "$capacity")"
[[ "$remaining" =~ ^[0-9]+$ ]] || {
  echo "Entry capacity snapshot is unusable; refusing dispatch" >&2
  exit 1
}
workers="$(jq -c --argjson n "$remaining" '.[0:$n]' <<< "$workers")"

if [[ "$workers" == '[]' ]]; then
  echo 'Entry capacity is exhausted; not starting additional Entry sessions'
  echo "dispatched_count=0" >> "$GITHUB_OUTPUT"
  echo "dispatch_failed=false" >> "$GITHUB_OUTPUT"
  exit 0
fi

echo "Dispatching workers through centralized assignment: $workers"
dispatched_count=0
unavailable_count=0
dispatch_failures=0
budget_deferred=false
budget_unreadable=false
retry_history_deferred=false
while IFS= read -r worker; do
  # The controller makes several authenticated reads per assignment.
  # Stop a batch before exhausting the installation for everyone.
  if ! remaining_core="$(gh api rate_limit --jq '.resources.core.remaining' 2>/dev/null)"; then
    echo "::warning::Cannot confirm remaining REST quota; failing closed without roster retry"
    budget_unreadable=true
    break
  fi
  if ! [[ "$remaining_core" =~ ^[0-9]+$ ]]; then
    echo "::warning::Invalid remaining REST quota; failing closed without roster retry"
    budget_unreadable=true
    break
  fi
  if (( remaining_core < 450 )); then
    echo "::warning::REST quota reached worker reserve; deferring remaining workers"
    budget_deferred=true
    break
  fi
  outcome=0
  dispatch_assigned_worker "$worker" || outcome=$?
  # Every later worker would be refused too, and each try spends requests.
  if (( outcome == 2 )); then
    budget_deferred=true
    break
  fi
  if (( outcome == 3 )); then
    retry_history_deferred=true
    break
  fi
  (( outcome == 0 )) || dispatch_failures=$((dispatch_failures + 1))
done < <(jq -r '.[]' <<< "$workers")

echo "budget_deferred=${budget_deferred}" >> "$GITHUB_OUTPUT"
echo "budget_unreadable=${budget_unreadable}" >> "$GITHUB_OUTPUT"
echo "retry_history_deferred=${retry_history_deferred}" >> "$GITHUB_OUTPUT"
echo "Dispatched ${dispatched_count} worker entry workflow(s)"
# The status page shows the top of this pass's pool; reads come from this job's caches.
if [[ "$retry_history_deferred" == false ]]; then
  python3 "$controller" ready --publish > /dev/null || echo '::warning::Ready list not published'
fi
echo "dispatched_count=${dispatched_count}" >> "$GITHUB_OUTPUT"
echo "unavailable_count=${unavailable_count}" >> "$GITHUB_OUTPUT"
if (( dispatch_failures > 0 )); then
  echo "dispatch_failed=true" >> "$GITHUB_OUTPUT"
  echo "${dispatch_failures} worker dispatch(es) were rejected or unconfirmed; later workers were still attempted" >&2
  exit 1
fi
echo "dispatch_failed=false" >> "$GITHUB_OUTPUT"
