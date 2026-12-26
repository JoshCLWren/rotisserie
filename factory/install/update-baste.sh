#!/usr/bin/env bash
# Keep baste current: when origin/main moves, reinstall it from this checkout.
#
# Usage: update-baste.sh ADOPTER_DIR...
#
# Updates the `uv tool` install and each adopter's .venv, then refreshes the
# adopter's factory overlay. Does nothing when every install already matches.
# Refuses to touch a checkout that has local edits or is not on main.
set -Eeuo pipefail

main() {
  local checkout want adopter python stamp changed=0
  checkout="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
  # The label repair timer holds the same lock while it runs baste.
  exec 8>"${XDG_RUNTIME_DIR:-/tmp}/rotisserie-baste.lock"
  flock -w 300 8

  [[ "$(git -C "$checkout" branch --show-current)" == main ]] || fail "$checkout is not on main"
  [[ -z "$(git -C "$checkout" status --porcelain --untracked-files=no)" ]] ||
    fail "$checkout has local edits"
  # Never wait for a login prompt while holding the lock.
  GIT_TERMINAL_PROMPT=0 git -C "$checkout" pull -q --ff-only origin main ||
    fail "$checkout could not be updated from origin/main"
  want="$(git -C "$checkout" rev-parse HEAD)"
  [[ "$want" == "$(git -C "$checkout" rev-parse FETCH_HEAD)" ]] ||
    fail "$checkout has commits that are not on origin/main"

  if ! current "$(uv tool dir --bin)/baste" "$want"; then
    uv tool install -q --reinstall "$checkout"
    changed=1
  fi
  for adopter in "$@"; do
    python="$adopter/.venv/bin/python"
    # The overlay is recorded apart from baste, so a failed one runs again.
    stamp="$(git -C "$adopter" rev-parse --absolute-git-dir)/rotisserie-overlay"
    current "$adopter/.venv/bin/baste" "$want" && [[ "$(cat "$stamp" 2>/dev/null)" == "$want" ]] && continue
    uv pip install -q --python "$python" --reinstall-package rotisserie "$checkout"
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

# True when BASTE was built from the clean commit WANT.
current() {
  local built
  built="$("$1" --version 2>/dev/null | sed -nE 's/^built from ([0-9a-f]{7,40}) on .*clean.*/\1/p')"
  [[ -n "$built" && "$2" == "$built"* ]]
}

# One line, so a pull that rewrites this file cannot change the running copy.
main "$@"; exit
