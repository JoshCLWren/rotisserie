#!/usr/bin/env bash
# Shared transient-failure handling for factory wake dispatches.
#
# Source it after the runtime overlay:
#   source .github/scripts/factory-wake-dispatch.sh
#
# `gh workflow run` reports one transient GitHub 5xx, timeout or network error
# as a hard failure. A wake is advisory: losing it must not fail an otherwise
# successful worker or entry session, and it must never be retried while the
# dispatcher holds its assignment or ingress lock.
#
# Environment:
#   FACTORY_WAKE_ATTEMPTS    total attempts, at least 1 (default 4)
#   FACTORY_WAKE_BASE_DELAY  first backoff in seconds (default 15)
#   FACTORY_WAKE_MAX_DELAY   backoff cap in seconds (default 120)
#   FACTORY_WAKE_NO_SLEEP    "1" retries immediately (lock-holding callers)
#
# factory_wake_dispatch returns:
#   0  dispatch accepted
#   1  transient failures exhausted the attempt budget
#   2  permanent failure; no retry is useful (404/422, missing trigger)
#   3  GitHub API rate limit; the caller should defer to a later tick
#   4  authentication/authorization failure; a human must fix it
#
# Output from a failed attempt is replayed on stderr. Retry warnings use stdout
# so the workflow heartbeat shows a pending wake instead of a green success.

factory_wake_error_kind() {
  local output="${1:-}"
  if grep -Eqi 'rate limit exceeded|secondary rate limit|abuse detection|HTTP 429' <<<"$output"; then
    printf 'rate_limit'
  elif grep -Eqi 'HTTP 40[13]|Bad credentials|Resource not accessible by integration' <<<"$output"; then
    printf 'auth'
  elif grep -Eqi 'HTTP 404|HTTP 422|does not have .*workflow_dispatch|unknown workflow' <<<"$output"; then
    printf 'permanent'
  else
    printf 'transient'
  fi
}

factory_wake_dispatch() {
  local attempts="${FACTORY_WAKE_ATTEMPTS:-4}"
  local delay="${FACTORY_WAKE_BASE_DELAY:-15}"
  local max_delay="${FACTORY_WAKE_MAX_DELAY:-120}"
  local no_sleep="${FACTORY_WAKE_NO_SLEEP:-0}"
  local attempt=1 output kind

  [[ "$attempts" =~ ^[1-9][0-9]*$ ]] || attempts=4
  [[ "$delay" =~ ^[0-9]+$ ]] || delay=15
  [[ "$max_delay" =~ ^[0-9]+$ ]] || max_delay=120

  while :; do
    if output="$("$@" 2>&1)"; then
      # Success output is normally empty for `gh workflow run`; replay anything
      # present so callers and tests keep the command's observable output.
      [[ -z "$output" ]] || printf '%s\n' "$output"
      return 0
    fi
    kind="$(factory_wake_error_kind "$output")"
    case "$kind" in
      permanent | auth | rate_limit)
        # Retrying cannot fix a missing workflow, a bad token or a quota.
        printf '%s\n' "$output" >&2
        echo "::warning::workflow dispatch failed (${kind}); not retrying: $(head -n 1 <<<"$output")"
        case "$kind" in
          permanent) return 2 ;;
          rate_limit) return 3 ;;
          *) return 4 ;;
        esac
        ;;
    esac
    if (( attempt >= attempts )); then
      printf '%s\n' "$output" >&2
      echo "::warning::workflow dispatch failed after ${attempt} attempt(s): $(head -n 1 <<<"$output")"
      return 1
    fi
    echo "::warning::workflow dispatch failed (attempt ${attempt}/${attempts}); retrying: $(head -n 1 <<<"$output")"
    if [[ "$no_sleep" != "1" ]]; then
      sleep "$delay"
      delay=$(( delay * 2 ))
      (( delay <= max_delay )) || delay=$max_delay
    fi
    attempt=$(( attempt + 1 ))
  done
}

# Echo how many not-yet-started runs of a dispatcher workflow for one
# display title are already queued (created in the last 15 minutes). A
# burst of events for one target coalesces onto the first queued dispatch,
# which re-reads fresh state when it runs.
#
# An in-progress run alone does NOT count: it read state when it started,
# so an event landing mid-pass is not covered by it. The caller dispatches,
# that dispatch becomes the one queued follow-up, and later wakes during
# the pass coalesce onto it; a wake during that follow-up likewise queues
# exactly one more. No wake during a pass leaves nothing queued, so no
# follow-up runs. Prints 0 when the count cannot be read, so suppression
# fails open to a (harmless) extra dispatch.
factory_wake_pending_count() {
  local workflow="$1" title="$2" since count
  since="$(date -u -d '-15 minutes' +%Y-%m-%dT%H:%M:%SZ)"
  count="$(FACTORY_WAKE_TITLE="$title" gh api "repos/${GITHUB_REPOSITORY}/actions/workflows/${workflow}/runs?created=>=${since}&per_page=100" \
    --jq '[.workflow_runs[] | select(.display_title == $ENV.FACTORY_WAKE_TITLE and (.status == "queued" or .status == "pending" or .status == "waiting" or .status == "requested" or .status == "action_required"))] | length' \
    2>/dev/null || echo 0)"
  printf '%s' "${count:-0}"
}

# Return 0 (and say so) when a not-yet-started dispatch for one target is
# already queued: the caller must not send another. That queued pass
# re-reads fresh state when it runs, so suppressing the duplicate loses
# nothing; a trigger that lands while only an in-progress pass (or no
# pass) exists returns 1 and the caller dispatches its follow-up.
factory_wake_pending_for() {
  local workflow="$1" title="$2" label="$3" pending
  pending="$(factory_wake_pending_count "$workflow" "$title")"
  if [[ "$pending" =~ ^[1-9][0-9]*$ ]] && (( pending > 0 )); then
    echo "A dispatch for ${label} is already waiting; not sending another"
    return 0
  fi
  return 1
}

# Record a wake that is still owed to a later scheduled tick. The step summary
# survives the run, and the warning keeps the heartbeat from looking green.
factory_wake_note_pending() {
  local workflow="$1" reason="${2:-dispatch_failed}"
  local summary="${GITHUB_STEP_SUMMARY:-/dev/null}"
  echo "::warning::Factory wake for ${workflow} is pending (${reason}); a later tick must recover it"
  printf 'Factory wake pending: `%s` (%s). A later scheduled tick must recover it.\n' \
    "$workflow" "$reason" >>"$summary"
}
