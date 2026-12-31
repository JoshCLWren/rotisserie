#!/usr/bin/env bash
# Keep baste, the local factory checkout and adopter overlays on latest main.
#
# Usage: update-baste.sh ADOPTER_DIR...
#
# The checkout is forced onto origin/main (local tracked edits are not kept:
# factory code lives in Rotisserie main), the uv tool is reinstalled when the
# commit moves, and each adopter's factory overlay is refreshed. One Python:
# the uv tool's interpreter, not a per-adopter .venv.
set -Eeuo pipefail

main() {
  local checkout want adopter stamp changed=0
  checkout="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
  exec 8>"${XDG_RUNTIME_DIR:-/tmp}/rotisserie-baste.lock"
  flock -w 300 8
  GIT_TERMINAL_PROMPT=0 git -C "$checkout" fetch -q origin main ||
    fail "$checkout could not fetch origin/main"
  git -C "$checkout" checkout -q -f main ||
    fail "$checkout could not switch to main"
  git -C "$checkout" reset -q --hard origin/main ||
    fail "$checkout could not reset to origin/main"
  want="$(git -C "$checkout" rev-parse HEAD)"
  if ! current "$(uv tool dir --bin)/baste" "$want"; then
    uv tool install -q --reinstall "$checkout"
    changed=1
  fi
  for adopter in "$@"; do
    stamp="$(git -C "$adopter" rev-parse --absolute-git-dir)/rotisserie-overlay"
    if [[ "$(cat "$stamp" 2>/dev/null)" == "$want" ]]; then
      continue
    fi
    "$checkout/factory/install/overlay.sh" "$adopter"
    echo "$want" >"$stamp"
    changed=1
  done
  [[ $changed == 0 ]] || echo "baste is now ${want:0:9}"
}

fail() {
  echo "update-baste: $1; baste was not updated" >&2
  exit 1
}

current() {
  local built
  built="$("$1" --version 2>/dev/null | sed -nE 's/^built from ([0-9a-f]{7,40}) on .*clean.*/\1/p')"
  [[ -n "$built" && "$2" == "$built"* ]]
}

main "$@"; exit
