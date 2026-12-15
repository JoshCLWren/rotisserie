#!/usr/bin/env bash
# Conditional-request read cache for the factory gh shim. Sourced by
# factory-gh-rest-shim.sh (which provides factory_gh_live,
# factory_gh_is_read, factory_gh_cache_tag and factory_gh_invalidate);
# defines the caching factory_gh_real on top of them.
#
# The shim's original run-local cache served a body only inside a short
# TTL and then refetched it in full. Entries now also store the response
# ETag (sidecar `<body>.meta`) next to the presenting credential's
# fingerprint (truncated SHA-256 of the env token, else of the gh hosts
# file — mirroring baste's `_auth_fingerprint`; the raw secret is hashed
# in memory and never stored). Once an entry is past its TTL, `gh api`
# reads revalidate it with `If-None-Match`: on 304 (which GitHub does
# not count against the primary rate limit) the cached body is served
# and its freshness window restarts; on 200 the body and ETag are
# replaced. An entry is served or replayed only to the credential
# fingerprint that stored it (legacy entries without one serve as
# before, matching baste's read cache). `pr checks` is not an `api`
# read and cannot conditional-request, so it keeps TTL-only behavior:
# persisted across runs it simply expires by age and refetches live.
#
# Persisting FACTORY_GH_READ_CACHE_DIR across workflow runs (the
# dispatcher and merge-drain workflows do, via actions/cache) is what
# makes a restored entry valuable: its first read in a new run costs
# one conditional request instead of a full response. Entries older
# than a week are pruned on store so a persisted cache cannot grow
# without bound.

factory_gh_fingerprint() {
  local material='' hosts=''
  material="${GH_TOKEN:-${GITHUB_TOKEN:-${GH_ENTERPRISE_TOKEN:-}}}"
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

factory_gh_meta_value() {
  local meta="$1.meta"
  [[ -f "$meta" ]] || return 0
  sed -n "s/^$2=//p" "$meta" | head -n 1
}

# True when the entry may be served to (or replayed for) this credential:
# a missing sidecar (legacy entry) or one without an auth line (stored
# with no credential material available) serves as before; a
# fingerprinted entry serves only to its own fingerprint.
factory_gh_auth_allows() {
  local meta="$1.meta" stored=''
  [[ -f "$meta" ]] || return 0
  stored="$(sed -n 's/^auth=//p' "$meta" | head -n 1)"
  if [[ -z "$stored" ]]; then
    return 0
  fi
  [[ -n "$2" && "$stored" == "$2" ]]
}

factory_gh_write_meta() {
  local meta_tmp="$1.meta.$$"
  {
    if [[ -n "$2" ]]; then
      printf 'auth=%s\n' "$2"
    fi
    if [[ -n "$3" ]]; then
      printf 'etag=%s\n' "$3"
    fi
  } > "$meta_tmp"
  mv "$meta_tmp" "$1.meta"
}

factory_gh_prune_cache() {
  [[ -n "$FACTORY_GH_READ_CACHE" && -d "$FACTORY_GH_READ_CACHE" ]] || return 0
  local meta
  while IFS= read -r meta; do
    rm -f "$meta" "${meta%.meta}"
  done < <(find "$FACTORY_GH_READ_CACHE" -name '*.meta' -mtime +7 2>/dev/null || true)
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
  local key file meta tag now age status=0 fingerprint='' stored_etag=''
  local raw='' body='' etag='' code=''
  if [[ -z "$FACTORY_GH_READ_CACHE" ]] || ! tag="$(factory_gh_cache_tag "$@")"; then
    if [[ -n "$FACTORY_GH_READ_CACHE" ]] && ! factory_gh_is_read "$@"; then
      factory_gh_invalidate "$@"
    fi
    factory_gh_live "$@"
    return
  fi
  fingerprint="$(factory_gh_fingerprint || true)"
  key="$(printf '%s\0' "$@" | sha256sum | cut -c1-40)"
  file="$FACTORY_GH_READ_CACHE/$tag/$key"
  meta="$file.meta"
  now="$(date +%s)"
  if [[ -f "$file" ]]; then
    age=$(( now - $(stat -c %Y "$file") ))
    if (( age >= 0 && age < ${FACTORY_GH_READ_CACHE_TTL:-45} )) \
      && factory_gh_auth_allows "$file" "$fingerprint"; then
      # Usage reports subtract hits: the meter logged this invocation already.
      [[ -z "${FACTORY_GH_CALL_LOG:-}" ]] || printf '%s\tcache-hit\n' "$now" >> "$FACTORY_GH_CALL_LOG"
      cat "$file"
      return 0
    fi
  fi
  mkdir -p "$FACTORY_GH_READ_CACHE/$tag"
  factory_gh_prune_cache
  if [[ "${1:-}" == api ]] && factory_gh_can_revalidate "$@"; then
    if [[ -f "$file" && -f "$meta" && -n "$fingerprint" ]] \
      && factory_gh_auth_allows "$file" "$fingerprint"; then
      stored_etag="$(factory_gh_meta_value "$file" etag)"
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
        touch "$file" "$meta"
        [[ -z "${FACTORY_GH_CALL_LOG:-}" ]] || printf '%s\tcache-hit\n' "$now" >> "$FACTORY_GH_CALL_LOG"
        cat "$file"
        return 0
      fi
      etag="$(grep -i '^etag:' <<< "$raw" | head -n 1 | sed 's/^[^:]*:[[:space:]]*//' | tr -d '\r' || true)"
      if (( status == 0 )) && ! grep -qi '^cache-control:.*no-store' <<< "$raw"; then
        printf '%s\n' "$body" > "$file.$$"
        mv "$file.$$" "$file"
        factory_gh_write_meta "$file" "$fingerprint" "$etag"
      fi
      printf '%s\n' "$body"
      return "$status"
    fi
    # A backend without an HTTP status line (plain-body test doubles):
    # keep the legacy behavior of caching the body as-is.
    if (( status == 0 )); then
      printf '%s\n' "$raw" > "$file.$$"
      mv "$file.$$" "$file"
      factory_gh_write_meta "$file" "$fingerprint" ''
    fi
    if [[ -n "$raw" ]]; then
      printf '%s\n' "$raw"
    fi
    return "$status"
  fi
  factory_gh_live "$@" > "$file.$$" || status=$?
  cat "$file.$$"
  if (( status == 0 )); then
    mv "$file.$$" "$file"
    factory_gh_write_meta "$file" "$fingerprint" ''
  else
    rm -f "$file.$$"
  fi
  return "$status"
}
