#!/usr/bin/env bash
# Conditional-request read cache for the factory gh shim. Sourced by
# factory-gh-rest-shim.sh (which provides factory_gh_live,
# factory_gh_is_read, factory_gh_cache_tag and factory_gh_invalidate);
# defines the caching factory_gh_real on top of them.
#
# Each entry is ONE record file: a `#factory-gh-cache-v1` header block
# (ETag validator + presenting credential fingerprint) followed by a
# blank line and the exact response body. Body and validator are
# written together to a temp file and renamed into place under a
# per-key exclusive flock, and readers take ONE snapshot of the whole
# record (a single open/read into memory) and parse + serve from that
# snapshot only — never re-opening the path between reading the header
# and serving the body — so no reader can ever observe one fetch's
# body paired with another fetch's ETag across a concurrent rename
# (the baste read-cache discipline from #580). Legacy body-only files
# (pre-header caches restored by actions/cache) still serve as bodies
# with no validator, detected from the same snapshot's first lines.
#
# The fingerprint is a truncated SHA-256 of the exact credential this
# invocation will send: FACTORY_READ_TOKEN when the meter's token swap
# applies to this call (factory_gh_uses_read_token — pure reads swap
# GH_TOKEN to the read-only App token), else the ambient env token,
# else the gh hosts file (mirroring baste's `_auth_fingerprint`). The
# raw secret is hashed in memory and never stored. An entry is served
# or replayed only to the fingerprint that stored it (legacy entries
# without one serve as before, matching baste).
#
# Adaptation: `pr checks` is not an `api` read and cannot
# conditional-request, so it keeps TTL-only behavior: persisted across
# runs it simply expires by age and refetches live, never serving a
# stale gate verdict. Week-old files are pruned on store so a cache
# persisted across Actions runs cannot grow without bound.

factory_gh_fingerprint() {
  local material='' hosts=''
  if declare -F factory_gh_uses_read_token >/dev/null 2>&1 \
    && factory_gh_uses_read_token "$@"; then
    material="${FACTORY_READ_TOKEN:-}"
  else
    material="${GH_TOKEN:-${GITHUB_TOKEN:-${GH_ENTERPRISE_TOKEN:-}}}"
  fi
  if [[ -z "$material" ]]; then
    local candidates=()
    if [[ -n "${GH_CONFIG_DIR:-}" ]]; then
      candidates+=("$GH_CONFIG_DIR/hosts.yml")
    fi
    if [[ -n "${XDG_CONFIG_HOME:-}" ]]; then
      candidates+=("$XDG_CONFIG_HOME/gh/hosts.yml")
    fi
    if [[ -n "${HOME:-}" ]]; then
      candidates+=("$HOME/.config/gh/hosts.yml" "$HOME/Library/Application Support/gh/hosts.yml")
    fi
    if (( ${#candidates[@]} > 0 )); then
      for hosts in "${candidates[@]}"; do
        if [[ -f "$hosts" ]]; then
          material="$(cat "$hosts")"
          break
        fi
      done
    fi
  fi
  [[ -n "$material" ]] || return 1
  printf '%s' "$material" | sha256sum | cut -c1-16
}

# Read helpers operate ONLY on an in-memory snapshot of the whole
# entry, taken with a single open/read by the caller. Parsing the
# header from one snapshot and serving the body from the same snapshot
# is what keeps validator, fingerprint, and body paired even when a
# writer renames a replacement record in between.
factory_gh_snapshot_header_value() {
  local snapshot="$1" key="$2"
  awk -v key="$key" '
    NR == 1 { if ($0 != "#factory-gh-cache-v1") exit; next }
    NR <= 3 && index($0, key "=") == 1 { print substr($0, length(key) + 2); exit }
  ' <<< "$snapshot"
}

# True when the snapshot may be served to (or replayed for) this
# credential: a legacy body-only snapshot, or a header without an auth
# line (stored with no credential material available), serves as
# before; a fingerprinted entry serves only to its own fingerprint.
factory_gh_snapshot_auth_allows() {
  local first="${1%%$'\n'*}" stored=''
  [[ "$first" == '#factory-gh-cache-v1' ]] || return 0
  stored="$(factory_gh_snapshot_header_value "$1" auth)"
  if [[ -z "$stored" ]]; then
    return 0
  fi
  [[ -n "$2" && "$stored" == "$2" ]]
}

factory_gh_snapshot_serve() {
  local snapshot="$1" rest=''
  [[ -n "$snapshot" ]] || return 0
  if [[ "${snapshot%%$'\n'*}" == '#factory-gh-cache-v1' ]]; then
    # Strip magic, etag, auth, and the blank separator line.
    rest="${snapshot#*$'\n'}"
    rest="${rest#*$'\n'}"
    rest="${rest#*$'\n'}"
    rest="${rest#*$'\n'}"
    printf '%s\n' "$rest"
  else
    printf '%s\n' "$snapshot"
  fi
}

factory_gh_store_entry() {
  local tmp="$1.tmp.$$"
  {
    printf '#factory-gh-cache-v1\netag=%s\nauth=%s\n\n' "$3" "$2"
    cat "$4"
  } > "$tmp"
  mv "$tmp" "$1"
}

# Store one complete record under the per-key exclusive lock. The
# rename is atomic, so readers (lock-free) only ever see a whole old
# or whole new record; the lock serializes writers. A failed store
# never fails the read it belongs to (the body is served from the
# caller's temp copy regardless).
factory_gh_locked_store() {
  local rc=0
  if ! command -v flock >/dev/null 2>&1; then
    factory_gh_store_entry "$@" || true
    return 0
  fi
  exec 9>"$1.lock"
  if ! flock -x 9; then
    exec 9>&-
    factory_gh_store_entry "$@" || true
    return 0
  fi
  factory_gh_store_entry "$@" || rc=$?
  flock -u 9
  exec 9>&-
  return 0
}

factory_gh_prune_cache() {
  [[ -n "$FACTORY_GH_READ_CACHE" && -d "$FACTORY_GH_READ_CACHE" ]] || return 0
  # The cache directory holds only entries, their locks, and transient
  # store temps; anything a week old is dead weight (holds are
  # instant, so no live lock is ever that old).
  find "$FACTORY_GH_READ_CACHE" -type f -mtime +7 -delete 2>/dev/null || true
}

# Only a plain `gh api` GET can carry If-None-Match and be split back
# into headers/body (mirrors baste's conditional-candidate exclusions).
# Anything else keeps the legacy live path untouched.
factory_gh_can_revalidate() {
  [[ "${1:-}" == api ]] || return 1
  local arg
  for arg in "$@"; do
    case "$arg" in
      -X|--method|--method=*|--paginate|--slurp|--jq|-q|--template|--input|--include|-i|--cache|--allow-escape-sequences|-f|-F|--field|--raw-field|*If-None-Match*)
        return 1 ;;
    esac
  done
  return 0
}

factory_gh_real() {
  local key file tag now age status=0 fingerprint='' stored_etag=''
  local raw='' body='' etag='' code=''
  if [[ -z "$FACTORY_GH_READ_CACHE" ]] || ! tag="$(factory_gh_cache_tag "$@")"; then
    if [[ -n "$FACTORY_GH_READ_CACHE" ]] && ! factory_gh_is_read "$@"; then
      factory_gh_invalidate "$@"
    fi
    factory_gh_live "$@"
    return
  fi
  fingerprint="$(factory_gh_fingerprint "$@" || true)"
  key="$(printf '%s\0' "$@" | sha256sum | cut -c1-40)"
  file="$FACTORY_GH_READ_CACHE/$tag/$key"
  now="$(date +%s)"
  # One snapshot of the whole record (single open/read): freshness,
  # auth, ETag replay, and any served body all derive from this same
  # bytes, so a concurrent rename cannot pair this read's validator
  # with another record's body (or flip formats mid-read).
  local snapshot=''
  if [[ -f "$file" ]]; then
    snapshot="$(cat "$file")"
    age=$(( now - $(stat -c %Y "$file") ))
    if (( age >= 0 && age < ${FACTORY_GH_READ_CACHE_TTL:-45} )) \
      && factory_gh_snapshot_auth_allows "$snapshot" "$fingerprint"; then
      # Usage reports subtract hits: the meter logged this invocation already.
      [[ -z "${FACTORY_GH_CALL_LOG:-}" ]] || printf '%s\tcache-hit\n' "$now" >> "$FACTORY_GH_CALL_LOG"
      factory_gh_snapshot_serve "$snapshot"
      return 0
    fi
  fi
  mkdir -p "$FACTORY_GH_READ_CACHE/$tag"
  factory_gh_prune_cache
  if [[ "${1:-}" == api ]] && factory_gh_can_revalidate "$@"; then
    if [[ -n "$snapshot" && -n "$fingerprint" ]] \
      && factory_gh_snapshot_auth_allows "$snapshot" "$fingerprint"; then
      stored_etag="$(factory_gh_snapshot_header_value "$snapshot" etag)"
    fi
    if [[ -n "$stored_etag" ]]; then
      raw="$(factory_gh_live api --include -H "If-None-Match: $stored_etag" "${@:2}")" || status=$?
    else
      raw="$(factory_gh_live api --include "${@:2}")" || status=$?
    fi
    if [[ "$raw" == HTTP/* ]]; then
      code="$(head -n 1 <<< "$raw" | awk '{print $2}')"
      body="$(awk 'body { print } !body && ($0 == "" || $0 == "\r") { body = 1 }' <<< "$raw")"
      if [[ "$code" == 304 && -n "$stored_etag" ]]; then
        touch "$file"
        [[ -z "${FACTORY_GH_CALL_LOG:-}" ]] || printf '%s\tcache-hit\n' "$now" >> "$FACTORY_GH_CALL_LOG"
        # Serve the snapshot the ETag came from, never a re-opened path.
        factory_gh_snapshot_serve "$snapshot"
        return 0
      fi
      etag="$(grep -i '^etag:' <<< "$raw" | head -n 1 | sed 's/^[^:]*:[[:space:]]*//' | tr -d '\r' || true)"
      if (( status == 0 )); then
        if grep -qi '^cache-control:.*no-store' <<< "$raw"; then
          rm -f "$file"
        else
          printf '%s\n' "$body" > "$file.$$"
          factory_gh_locked_store "$file" "$fingerprint" "$etag" "$file.$$"
          rm -f "$file.$$"
        fi
      fi
      printf '%s\n' "$body"
      return "$status"
    fi
    # A backend without an HTTP status line (plain-body test doubles):
    # keep the legacy behavior of caching the body as-is.
    if (( status == 0 )); then
      printf '%s\n' "$raw" > "$file.$$"
      factory_gh_locked_store "$file" "$fingerprint" '' "$file.$$"
      rm -f "$file.$$"
    fi
    if [[ -n "$raw" ]]; then
      printf '%s\n' "$raw"
    fi
    return "$status"
  fi
  factory_gh_live "$@" > "$file.$$" || status=$?
  cat "$file.$$"
  if (( status == 0 )); then
    factory_gh_locked_store "$file" "$fingerprint" '' "$file.$$"
  fi
  rm -f "$file.$$"
  return "$status"
}
