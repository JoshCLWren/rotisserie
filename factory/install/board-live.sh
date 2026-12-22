#!/usr/bin/env bash
# Keep the factory board and /claim answers live from a computer, without
# waiting for a GitHub Actions runner.
#
# Usage: board-live.sh ADOPTER_DIR DISCUSSION_NUMBER
#
# Asks GitHub whether any issue or pull request changed; an unchanged answer
# (304) does not use the rate limit. On a change it answers waiting commands,
# repairs labels (including ready demotions in the store) and republishes the
# board from the claim database. The rotisserie-board workflow stays as the
# fallback for when the computer is off.
set -uo pipefail

main() {
  local adopter="$1" discussion="$2" etag='"none"' new out self version failures=0 pause
  self="$(realpath "${BASH_SOURCE[0]}")"
  version="$(cksum <"$self")"
  cd "$adopter" || exit 1
  local lock="${XDG_RUNTIME_DIR:-/tmp}/rotisserie-baste.lock"
  exec 9>"${XDG_RUNTIME_DIR:-/tmp}/rotisserie-board-live-$(cksum <<<"$PWD" | cut -d" " -f1)-$discussion.lock"
  flock -n 9 || { echo "already running"; exit 1; }

  # An updated script ends this copy; the service starts the new one.
  while [[ "$(cksum <"$self")" == "$version" ]]; do
    new="$(changed_since "$etag")"
    if [[ -n "$new" && "$new" != "$etag" ]]; then
      out="$(flock "$lock" timeout 120 .venv/bin/baste answer 2>&1 | tail -4 | cut -c1-250)"
      [[ "$out" == "No command is waiting." ]] || say "$out"
      out="$(flock "$lock" timeout 100 .venv/bin/baste labels --repair 2>&1 | tail -4 | cut -c1-250)"
      [[ "$out" == *"No label changes needed."* ]] || say "${out:-label repair failed}"
      if out="$(flock "$lock" timeout 100 .venv/bin/baste board --refresh \
        --discussion "$discussion" --via direct 2>&1)"; then
        etag="$new"
        failures=0
        say "board refreshed"
      else
        failures=$((failures < 6 ? failures + 1 : 6))
        say "board refresh failed: $(tail -1 <<<"$out" | cut -c1-200)"
      fi
    fi
    # A failed refresh is retried more and more slowly: 10 s up to 5 minutes.
    pause="${BOARD_LIVE_INTERVAL:-5}"
    sleep "$((pause * (1 << failures)))"
  done
  say "script updated, restarting"
}

say() { echo "$(date '+%F %T') $*"; }

# Prints the ETag when something changed since $1, nothing when it did not.
changed_since() {
  timeout 20 gh api -i 'repos/{owner}/{repo}/issues?state=all&sort=updated&direction=desc&per_page=1' \
    -H "If-None-Match: $1" 2>/dev/null | tr -d '\r' |
    awk 'NR==1 && $2!=200 {exit} tolower($1)=="etag:" {print $2; exit}'
}

main "$@"; exit
