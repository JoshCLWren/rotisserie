#!/usr/bin/env bash
# Heartbeat main flow (sourced last by the entry) — split from opencode-factory-heartbeat.sh (sourced by the entry loader; do not run directly).
# New functions for this area belong in a new file in this directory.


# ===========================================================================
# PRE-FLIGHT
# ===========================================================================
git -C "$SOURCE_REPO" rev-parse --show-toplevel >/dev/null 2>&1 || die "not a Git repository: $SOURCE_REPO"
gh auth status >/dev/null 2>&1 || die "GitHub CLI is not authenticated; run: gh auth login"

[[ -x "$MANIFEST_HELPER" ]] || die "manifest helper is not executable: $MANIFEST_HELPER"
mkdir -p "$STATE_DIR"
"$MANIFEST_HELPER" init "$STATE_DIR"

if [[ "$WAIT_FOR_SCOUT" == "1" ]]; then
  printf 'Waiting for the model scout to complete its initial pass...\n'
  while [[ ! -f "$SCOUT_READY_FILE" ]]; do
    if [[ -n "$SCOUT_PID_FILE" && -f "$SCOUT_PID_FILE" ]]; then
      scout_pid="$(cat "$SCOUT_PID_FILE" 2>/dev/null || true)"
      if [[ "$scout_pid" =~ ^[0-9]+$ ]] && ! kill -0 -- "-$scout_pid" 2>/dev/null; then
        die "model scout exited before completing its initial pass"
      fi
    fi
    sleep 2
  done
  printf 'Model scout initial pass complete; using the confirmed-model manifest.\n'
fi

if [[ -z "$MODEL" ]]; then
  if [[ -n "${OPENCODE_MODEL:-}" ]]; then
    MODEL="$OPENCODE_MODEL"
  else
    MODEL="$("$MANIFEST_HELPER" next "$DEFAULT_MODEL" "$STATE_DIR")"
    printf 'Rotating to model from manifest: %s\n' "$MODEL" >&2
  fi
fi
export OPENCODE_MODEL="$MODEL"

if ! opencode models 2>/dev/null | grep -Fq "$MODEL"; then
  die "configured model was not found in opencode models: $MODEL"
fi

if ! git -C "$WORKTREE" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
  printf 'Creating dedicated factory worktree: %s\n' "$WORKTREE"
  git -C "$SOURCE_REPO" fetch --prune origin
  mkdir -p "$(dirname "$WORKTREE")"
  git -C "$SOURCE_REPO" worktree add --detach "$WORKTREE" origin/main
fi

mkdir -p "$WORKTREE/.opencode_logs" "$WORKTREE/.opencode_handoff"

# ===========================================================================
# LOCK — shared state dir lock, not worktree lock
# ===========================================================================
exec 9>"$STATE_DIR/factory.lock"
flock -n 9 || die "another local factory process already holds the factory lock"

# ===========================================================================
# RECOVERY + ASSERT + RESET
# ===========================================================================
# Sequence must be atomic: fetch -> recover -> assert -> reset -> run agent.
# The lock is held throughout.
printf 'Fetching latest origin...\n'
git -C "$SOURCE_REPO" fetch --prune origin

printf 'Running recovery pass...\n'
run_recovery "$SOURCE_REPO" "$WORKTREE"

printf 'Asserting no unpersisted work...\n'
if ! assert_no_unpersisted_work "$SOURCE_REPO" "$WORKTREE"; then
  die "Cannot reset: unpersisted factory work exists. Fix manually or run recovery."
fi

printf 'Refreshing factory worktree to latest origin/main...\n'
git -C "$WORKTREE" switch -f --detach origin/main
printf 'Factory worktree is now at %s (%s).\n' \
  "$(git -C "$WORKTREE" rev-parse --short origin/main)" \
  "$(git -C "$WORKTREE" log -1 --format='%s' origin/main)"


FACTORY_PROMPT="${FACTORY_PROMPT//__WORKER_ID__/$WORKER_ID}"
FACTORY_PROMPT="${FACTORY_PROMPT//__MODEL_ID__/$MODEL}"
FACTORY_PROMPT="${FACTORY_PROMPT//__REPOSITORY__/$REPOSITORY}"
FACTORY_PROMPT="${FACTORY_PROMPT//__MARKER_PREFIX__/$FACTORY_MARKER_PREFIX}"

printf 'Local factory v22 (delivery-ledger) for %s\n' "$REPOSITORY"
printf '  Source repo: %s\n' "$SOURCE_REPO"
printf '  Worktree:    %s\n' "$WORKTREE"
printf '  Ledger:      %s\n' "$LEDGER"
printf '  Model:       %s\n' "$MODEL"
printf '  Agent:       %s\n' "${AGENT:-<default>}"
printf '  Mode:        %s\n' "$MODE"
printf '  Run once:    %s\n' "$([[ "$RUN_ONCE" == "1" ]] && printf yes || printf no)"
printf '  Worker ID:   %s\n' "$WORKER_ID"

report_counts
consecutive_failures=0
heartbeat=0

while true; do
  heartbeat=$((heartbeat + 1))
  timestamp="$(date +%Y%m%d_%H%M%S)"
  log_file="$WORKTREE/.opencode_logs/factory_${timestamp}_heartbeat_${heartbeat}.log"
  printf '\n[%s] Starting heartbeat %d (model %s)\n' "$(date --iso-8601=seconds)" "$heartbeat" "$MODEL"

  opencode_args=(run -m "$MODEL" --title "Factory heartbeat ${timestamp}")
  [[ -n "$AGENT" ]] && opencode_args+=(--agent "$AGENT")
  [[ "$USE_AUTO" == "1" ]] && opencode_args+=(--auto)

  hb_file="$STATE_DIR/heartbeats/factory_heartbeat_${heartbeat}.hb"
  watchdog_kill_file="$STATE_DIR/heartbeats/watchdog_kill_${heartbeat}"
  mkdir -p "$STATE_DIR/heartbeats"
  touch "$hb_file"
  rm -f "$watchdog_kill_file"

  set +e
  setsid bash -c '
    LOG="$1"; HB="$2"; WT="$3"; shift 3
    # OpenCode 2 rejects `opencode run --dir`; run from the worktree instead.
    (cd "$WT" && exec opencode "$@") 2>&1 | while IFS= read -r line; do
      touch "$HB"
      printf "%s\n" "$line"
    done | tee "$LOG"
    exit "${PIPESTATUS[0]}"
  ' _ "$log_file" "$hb_file" "$WORKTREE" "${opencode_args[@]}" "$FACTORY_PROMPT" &
  run_pid=$!
  (
    while kill -0 "$run_pid" 2>/dev/null; do
      age=$(( $(date +%s) - $(stat -c %Y "$hb_file" 2>/dev/null || printf '%s' "$(date +%s)") ))
      if grep -Eiq 'Tokens per minute limit exceeded|too many tokens processed' "$log_file" 2>/dev/null; then
        printf 'WATCHDOG: stopping heartbeat %d immediately after token-per-minute limit.\n' "$heartbeat" >&2
        kill -TERM -- "-$run_pid" 2>/dev/null || kill -TERM "$run_pid" 2>/dev/null || true
        sleep 1
        kill -KILL -- "-$run_pid" 2>/dev/null || kill -KILL "$run_pid" 2>/dev/null || true
        touch "$watchdog_kill_file"
        break
      fi
      if ((age > HEARTBEAT_TIMEOUT)); then
        printf 'WATCHDOG: killing heartbeat %d run %s because no output arrived for %ss\n' "$heartbeat" "$run_pid" "$age" >&2
        kill -9 -- "-$run_pid" 2>/dev/null || kill -9 "$run_pid" 2>/dev/null || true
        touch "$watchdog_kill_file"
        break
      fi
      sleep 1
    done
  ) &
  watchdog_pid=$!
  wait "$run_pid"
  opencode_status=$?
  kill "$watchdog_pid" 2>/dev/null || true
  watchdog_killed=0
  [[ -f "$watchdog_kill_file" ]] && watchdog_killed=1
  rm -f "$watchdog_kill_file"
  set -e

  # =========================================================================
  # POST-RUN: immediate recovery if abnormal termination
  # =========================================================================
  if ((opencode_status != 0)) || ((watchdog_killed == 1)); then
    reason="exit=$opencode_status"
    ((watchdog_killed == 1)) && reason="watchdog-kill"
    immediate_recovery "$SOURCE_REPO" "$WORKTREE" "$reason"
    # Verify durability after recovery — hard-fail if persistence failed
    if ! assert_no_unpersisted_work "$SOURCE_REPO" "$WORKTREE"; then
      die "IMMEDIATE RECOVERY FAILED: cannot make work durable. Stopping rotation."
    fi
  fi

  if ((opencode_status == 0)); then
    if ! "$MANIFEST_HELPER" record "$MODEL" "$STATE_DIR" >/dev/null 2>&1; then
      consecutive_failures=$((consecutive_failures + 1))
      printf 'Heartbeat succeeded but failed to record model usage (%d/%d): %s\n' "$consecutive_failures" "$MAX_FAILURES" "$log_file" >&2
      ((consecutive_failures < MAX_FAILURES)) || die "stopping after $consecutive_failures consecutive OpenCode failures"
      sleep "$FAILURE_BACKOFF_SECONDS"
      continue
    fi
    post_run_bookkeeping "$log_file"
  fi

  if ((opencode_status != 0)); then
    consecutive_failures=$((consecutive_failures + 1))
    printf 'Heartbeat failed with status %d (%d/%d): %s\n' "$opencode_status" "$consecutive_failures" "$MAX_FAILURES" "$log_file" >&2
    ((consecutive_failures < MAX_FAILURES)) || die "stopping after $consecutive_failures consecutive OpenCode failures"
    sleep "$FAILURE_BACKOFF_SECONDS"
    continue
  fi

  if grep -Fq 'FACTORY_RESULT: needs-human' "$log_file"; then
    printf 'Factory needs human judgment. See %s\n' "$log_file" >&2
    exit 2
  fi

  if grep -Fq 'FACTORY_RESULT: changed' "$log_file"; then
    consecutive_failures=0
    report_counts
    if ((RUN_ONCE == 1)); then
      printf 'One-heartbeat mode completed after making progress.\n'
      exit 0
    fi
    printf 'Heartbeat made progress. Starting the next heartbeat immediately.\n'
    sleep 1
    continue
  fi

  if grep -Fq 'FACTORY_RESULT: idle' "$log_file"; then
    consecutive_failures=0
    report_counts
    if ((RUN_ONCE == 1)) || [[ "$MODE" == "drain" ]]; then
      printf 'Factory is currently idle. Stopping cleanly.\n'
      exit 0
    fi
    printf 'Factory is idle or waiting on CI. Checking again in %s seconds.\n' "$IDLE_SECONDS"
    sleep "$IDLE_SECONDS"
    continue
  fi

  consecutive_failures=$((consecutive_failures + 1))
  printf 'Heartbeat returned no terminal marker (%d/%d): %s\n' "$consecutive_failures" "$MAX_FAILURES" "$log_file" >&2
  ((consecutive_failures < MAX_FAILURES)) || die "stopping because OpenCode repeatedly omitted its terminal result marker"
  sleep "$FAILURE_BACKOFF_SECONDS"
done
