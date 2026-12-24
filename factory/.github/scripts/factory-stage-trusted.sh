#!/usr/bin/env bash
# Shared trusted-bundle staging (sourced by worker scripts; do not run directly).
# The bundle contents live in one canonical manifest beside this file in the
# trusted checkout; workers name groups, never individual modules.

stage_trusted_bundle() {
  local trusted_dir="$1"
  shift
  local manifest=".github/scripts/factory-staging-manifest.txt"
  [[ -f "$manifest" ]] || return 1
  local group path wanted
  while read -r group path; do
    [[ -n "${group:-}" && "$group" != \#* ]] || continue
    for wanted in "$@"; do
      if [[ "$group" == "$wanted" ]]; then
        cp "$path" "$trusted_dir/" || return 1
        break
      fi
    done
  done < "$manifest"
}
