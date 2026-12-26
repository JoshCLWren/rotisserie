#!/usr/bin/env bash
# Keep the factory board and /claim answers live from a computer, without
# waiting for a GitHub Actions runner.
#
# Usage: board-live.sh ADOPTER_DIR DISCUSSION_NUMBER
#
# Asks GitHub whether any issue or pull request changed; an unchanged answer
# (304) does not use the rate limit. On a change it answers waiting commands
# and republishes the board from the claim database.
# The board is rebuilt at most every BOARD_LIVE_REFRESH_INTERVAL seconds, and
# neither it nor the repair runs while less than a third of the hourly GitHub
# limit is left: that part is kept for claims. It
# starts a label repair (including ready demotions in the store) in the
# background, at most once every 10 minutes. The rotisserie-board workflow
# stays as the fallback for when the computer is off.
set -uo pipefail

main() {
  local adopter="$1" discussion="$2" etag='"none"' new out self version failures=0 pause
  local stale="" refreshed="" refresh_every unanswered=0 slower
  local key repair_lock repair_stamp repair_every
  self="$(realpath "${BASH_SOURCE[0]}")"
  version="$(cksum <"$self")"
  cd "$adopter" || exit 1
  local lock="${XDG_RUNTIME_DIR:-/tmp}/rotisserie-baste.lock"
  key="$(cksum <<<"$PWD" | cut -d" " -f1)"
  exec 9>"${XDG_RUNTIME_DIR:-/tmp}/rotisserie-board-live-$key-$discussion.lock"
  flock -n 9 || { echo "already running"; exit 1; }
  repair_lock="${XDG_RUNTIME_DIR:-/tmp}/rotisserie-board-live-$key-$discussion-repair.lock"
  repair_stamp="${XDG_RUNTIME_DIR:-/tmp}/rotisserie-board-live-$key-$discussion-repair.stamp"
  repair_every="${BOARD_LIVE_REPAIR_INTERVAL:-600}"
  refresh_every="${BOARD_LIVE_REFRESH_INTERVAL:-120}"

  # Start a repair at a bounded rate, never two at once. The stamp is written
  # before the run, so a failed run also waits for the next window.
  start_repair() {
    (
      flock -n 8 || exit 0
      local now last out
      now="$(date +%s)"
      last="$(cat "$repair_stamp" 2>/dev/null || echo 0)"
      [[ "$last" =~ ^[0-9]+$ ]] || last=0
      (( now - last >= repair_every )) || exit 0
      spare || exit 0
      echo "$now" >"$repair_stamp"
      out="$(flock -s "$lock" timeout 100 .venv/bin/baste labels --repair 2>&1 | tail -4 | cut -c1-250)"
      [[ "$out" == *"No label changes needed."* ]] || say "${out:-label repair failed}"
    ) 8>"$repair_lock" 9>&- &
  }

  # An updated script ends this copy; the service starts the new one.
  while [[ "$(cksum <"$self")" == "$version" ]]; do
    new="$(changed_since "$etag")"
    if [[ -n "$new" && "$new" != "$etag" ]]; then
      # A failed answer keeps the old ETag, so the next pass tries it again.
      if out="$(flock -s "$lock" timeout 120 .venv/bin/baste answer 2>&1 | tail -4 | cut -c1-250)"; then
        etag="$new"
        unanswered=0
      else
        unanswered=$((unanswered < 6 ? unanswered + 1 : 6))
      fi
      [[ "$out" == "No command is waiting." ]] || say "$out"
      stale=1
    fi
    if [[ -n "$stale" ]] && { [[ -z "$refreshed" ]] || (( SECONDS - refreshed >= refresh_every )); } && spare; then
      refreshed="$SECONDS"
      if out="$(flock -s "$lock" timeout 100 .venv/bin/baste board --refresh \
        --discussion "$discussion" --via direct 2>&1)"; then
        stale=""
        failures=0
        say "board refreshed"
      else
        failures=$((failures < 6 ? failures + 1 : 6))
        say "board refresh failed: $(tail -1 <<<"$out" | cut -c1-200)"
      fi
    fi
    start_repair
    # A failed answer or refresh is retried more and more slowly: 10 s up to 5 minutes.
    slower=$((failures > unanswered ? failures : unanswered))
    pause="${BOARD_LIVE_INTERVAL:-5}"
    sleep "$((pause * (1 << slower)))"
  done
  say "script updated, restarting"
}

say() { echo "$(date '+%F %T') $*"; }

# Whether more than a third of the hourly GitHub limit is left. Reading it is free.
spare() {
  timeout 20 gh api rate_limit --jq '.resources.core | .remaining * 3 > .limit' 2>/dev/null | grep -qx true
}

# Prints the ETag when something changed since $1, nothing when it did not.
changed_since() {
  timeout 20 gh api -i 'repos/{owner}/{repo}/issues?state=all&sort=updated&direction=desc&per_page=1' \
    -H "If-None-Match: $1" 2>/dev/null | tr -d '\r' |
    awk 'NR==1 && $2!=200 {exit} tolower($1)=="etag:" {print $2; exit}'
}

main "$@"; exit
