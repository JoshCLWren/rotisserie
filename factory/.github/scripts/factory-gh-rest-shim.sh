#!/usr/bin/env bash
set -Eeuo pipefail
# FACTORY_GH_SHIM_MARKER: factory gh shims must never be resolved as the real gh.

REAL_GH="${FACTORY_REAL_GH:-/usr/bin/gh}"
[[ -x "$REAL_GH" ]] || {
  echo "factory gh REST shim: real gh executable not found at ${REAL_GH}" >&2
  exit 127
}

# Attribute every invocation to this job's shared-quota usage report.
# Reads may use the optional read-only App token (separate quota bucket).
METER="${GITHUB_WORKSPACE:-.}/.github/scripts/factory-gh-meter.sh"
if [[ -f "$METER" ]]; then
  # shellcheck source=/dev/null
  source "$METER"
  factory_gh_meter_record "$@"
else
  # shellcheck disable=SC2329  # invoked below and copied via declare -f
  factory_gh_real() { "$REAL_GH" "$@"; }
  factory_gh_is_read() { return 1; }
fi

# Run-local read cache (dispatcher and merge drain jobs; FACTORY_DISCOVERY_DIR is the
# job's scheduling memory). One dispatcher pass re-ran the same reads from
# many controller processes: 66x `gh pr checks` and 26+26 paginated Entry/
# fork run listings in a single push-triggered pass (run 44097292205). Only
# these repetitive status reads are cached, for a short TTL, filed under the
# resource they describe (pr-N, wf-NAME, run-N). A write drops only the
# resources it can change; a write whose target is unknown drops them all.
# The cache implementation (ETag revalidation + credential fingerprinting,
# so a cache restored across Actions runs revalidates with If-None-Match
# instead of refetching) lives in factory-gh-read-cache.sh, sourced below.
eval "$(declare -f factory_gh_real | sed '1s/factory_gh_real/factory_gh_live/')"
FACTORY_GH_READ_CACHE="${FACTORY_GH_READ_CACHE_DIR:-${FACTORY_DISCOVERY_DIR:+$FACTORY_DISCOVERY_DIR/gh-read-cache}}"
factory_gh_api_path() {
  shift
  while (( $# )); do
    case "$1" in
      -X|--method|-H|--header|--jq|-q|--template|-t|--cache|--hostname|--preview|-p|-f|-F|--field|--raw-field|--input)
        shift 2; continue ;;
      -*) ;;
      *) printf '%s\n' "${1%%\?*}"; return 0 ;;
    esac
    shift
  done
  return 1
}
factory_gh_number_arg() {
  local arg
  for arg in "$@"; do
    [[ "$arg" =~ ^#?([0-9]+)$ ]] && { printf '%s\n' "${BASH_REMATCH[1]}"; return 0; }
  done
  return 1
}
factory_gh_cache_tag() {
  local path
  factory_gh_is_read "$@" || return 1
  if [[ "${1:-} ${2:-}" == "pr checks" ]]; then
    [[ "${FACTORY_GH_CACHE_PR_CHECKS:-1}" != 0 ]] || return 1
    path="$(factory_gh_number_arg "${@:3}")" || return 1
    printf 'pr-%s\n' "$path"
    return 0
  fi
  [[ "${1:-}" == api ]] || return 1
  path="$(factory_gh_api_path "$@")" || return 1
  if [[ "$path" =~ actions/workflows/([^/?\ ]+)/runs$ ]]; then
    printf 'wf-%s\n' "${BASH_REMATCH[1]}"
  elif [[ "$path" =~ actions/runs/([0-9]+)/jobs$ ]]; then
    printf 'run-%s\n' "${BASH_REMATCH[1]}"
  else
    return 1
  fi
}
# Resources a write can change, or "*" when the target is not known.
factory_gh_write_tags() {
  local path number
  case "${1:-} ${2:-}" in
    "workflow run")
      if [[ -n "${3:-}" && "${3}" != -* ]]; then printf 'wf-%s\n' "$3"; else printf '*\n'; fi
      return ;;
    "label "*) return ;;
    "api graphql")
      local arg
      for arg in "${@:3}"; do
        [[ "$arg" == query=* && "$arg" != *mutation* && "$arg" != query=@* ]] && return
      done
      printf '*\n'; return ;;
    "pr merge") printf '*\n'; return ;;
    "pr "*|"issue "*)
      number="$(factory_gh_number_arg "${@:3}")" || { printf '*\n'; return; }
      printf 'pr-%s\n' "$number"; return ;;
  esac
  if [[ "${1:-}" == api ]] && path="$(factory_gh_api_path "$@")"; then
    if [[ "$path" =~ actions/workflows/([^/]+)/dispatches$ ]]; then
      printf 'wf-%s\n' "${BASH_REMATCH[1]}"; return
    fi
    if [[ "$path" =~ /(issues|pulls)/([0-9]+)(/(labels|comments|assignees|reviews|requested_reviewers)(/.*)?)?$ ]]; then
      printf 'pr-%s\n' "${BASH_REMATCH[2]}"; return
    fi
    if [[ "$path" =~ /labels(/[^/]+)?$ ]]; then
      return
    fi
  fi
  printf '*\n'
}
factory_gh_invalidate() {
  local tag
  while IFS= read -r tag; do
    if [[ "$tag" == '*' || "$tag" == *'*'* || "$tag" == */* ]]; then
      rm -rf "$FACTORY_GH_READ_CACHE"
      return
    fi
    rm -rf "${FACTORY_GH_READ_CACHE:?}/$tag"
  done < <(factory_gh_write_tags "$@")
}
# The shim is copied alone into a PATH dir, so its cache helper is located
# via the workspace scripts dir (installed overlay) first, then beside this
# script (in-place/local runs). Without it, reads pass through uncached
# rather than failing (stale adopter installs degrade to the old behavior).
factory_gh_read_cache_helper=''
for factory_gh_helper_candidate in \
  "${GITHUB_WORKSPACE:-.}/.github/scripts/factory-gh-read-cache.sh" \
  "$(dirname "${BASH_SOURCE[0]}")/factory-gh-read-cache.sh"; do
  if [[ -f "$factory_gh_helper_candidate" ]]; then
    factory_gh_read_cache_helper="$factory_gh_helper_candidate"
    break
  fi
done
if [[ -n "$factory_gh_read_cache_helper" ]]; then
  # shellcheck source=/dev/null
  source "$factory_gh_read_cache_helper"
else
  factory_gh_real() { factory_gh_live "$@"; }
fi

original=("$@")
command_group="${1:-}"
command_name="${2:-}"

# Run-local inventories are advisory scheduling memory. Generic REST reads,
# exact targets, ownership, checks and merges always reach GitHub directly.
FACTORY_DISCOVERY_HELPER="${GITHUB_WORKSPACE:-.}/.github/scripts/factory_discovery.py"

factory_api() {
  factory_gh_real api "$@"
}

factory_snapshot() {
  local repo="$1" kind="$2"
  [[ -n "${FACTORY_DISCOVERY_DIR:-}" && -f "$FACTORY_DISCOVERY_HELPER" ]] || return 1
  python3 "$FACTORY_DISCOVERY_HELPER" "$repo" "$kind" 2>/dev/null
}

if [[ "$command_group" == api ]]; then
  shift
  factory_api "$@"
  exit $?
fi


emit_with_optional_jq() {
  local payload="$1" jq_expr="${2:-}"
  if [[ -n "$jq_expr" ]]; then
    jq -r "$jq_expr" <<< "$payload"
  else
    printf '%s\n' "$payload"
  fi
}

# shellcheck disable=SC2034  # namerefs write the caller's variables
parse_list_args() {
  local -n out_repo=$1 out_state=$2 out_limit=$3 out_jq=$4 out_labels=$5 out_json=$6
  shift 6
  out_repo="${GITHUB_REPOSITORY:-}"
  out_state='open'
  out_limit=100
  out_jq=''
  out_json=''
  out_labels=()
  while (( $# )); do
    case "$1" in
      --repo)
        out_repo="$2"; shift 2 ;;
      --state)
        out_state="$2"; shift 2 ;;
      --limit)
        out_limit="$2"; shift 2 ;;
      --label)
        out_labels+=("$2"); shift 2 ;;
      --json)
        out_json="$2"; shift 2 ;;
      --jq)
        out_jq="$2"; shift 2 ;;
      *)
        return 2 ;;
    esac
  done
  [[ -n "$out_repo" && "$out_limit" =~ ^[0-9]+$ ]] || return 2
}

# GitHub's own CLI stops at ``--limit``; the REST list endpoints have no such
# argument, so one ``--limit 100`` read used to download every open page. Fetch
# only the pages the limit can consume: a bounded backlog read is the contract
# callers already expect, and a 1000-issue backlog costs 3 requests, not 10.
factory_bounded_pages() {
  local endpoint="$1" limit="$2" page=1 raw='' body='' issues=0 batch=0
  # One page at a time: `gh api` returns the page array itself, and the Link
  # header says whether another page exists at all, so a full final page never
  # costs the extra empty request `--paginate` avoided. Only the pages the
  # caller's --limit needs are read, and pull-request rows do not count toward
  # an issue limit. Pages reach jq on stdin, never in argv: a page of issues is
  # past the argument-size limit.
  while (( issues < limit )); do
    raw="$(factory_api -i "${endpoint}&page=${page}")" || return 1
    if [[ "$raw" == HTTP/* ]]; then
      # Response headers, one blank line, then the page: print only the page.
      body="$(awk 'body { print } !body && ($0 == "" || $0 == "\r") { body = 1 }' <<< "$raw")"
      printf '%s\n' "$body"
      batch="$(jq '[.[] | select(.pull_request == null)] | length' <<< "$body")"
      grep -qi '^link:.*rel="next"' <<< "$raw" || break
    else
      # A backend that omits response headers can only be paged by row count.
      printf '%s\n' "$raw"
      batch="$(jq '[.[] | select(.pull_request == null)] | length' <<< "$raw")"
      (( batch < 100 )) && break
    fi
    issues=$(( issues + batch ))
    page=$(( page + 1 ))
  done | jq -s '.'
}

if [[ "$command_group" == issue && "$command_name" == list ]]; then
  shift 2
  repo='' state='' limit='' jq_expr='' json_fields=''
  labels=()
  if ! parse_list_args repo state limit jq_expr labels json_fields "$@"; then
    factory_gh_real "${original[@]}"; exit $?
  fi
  # Let GitHub narrow worker-owned issue queries server-side. Otherwise each
  # worker re-fetches every page of the entire issue backlog to find one lease.
  endpoint="repos/${repo}/issues?state=${state}&per_page=100"
  if (( ${#labels[@]} > 0 )); then
    label_list="$(IFS=,; printf '%s' "${labels[*]}")"
    endpoint+="&labels=$(jq -rn --arg labels "$label_list" '$labels | @uri')"
  fi
  snapshot=''
  if [[ "$state" == open ]] && ! [[ " ${original[*]} " == *"author"* ]]; then
    snapshot="$(factory_snapshot "$repo" issue)" || snapshot=''
  fi
  if [[ -n "$snapshot" ]]; then
    pages="$(jq -c '[.]' <<< "$snapshot")"
  else
    pages="$(factory_bounded_pages "$endpoint" "$limit")"
  fi
  # A caller that did not ask for the body does not pay for it in its output.
  with_body=false
  [[ ",${json_fields// /}," == *",body,"* ]] && with_body=true
  labels_json="$(printf '%s\n' "${labels[@]:-}" | jq -Rsc 'split("\n") | map(select(length > 0))')"
  payload="$(jq -c --argjson labels "$labels_json" --argjson limit "$limit" \
      --argjson with_body "$with_body" '
    [
      .[][]
      | select(.pull_request == null)
      | select([.labels[]?.name] as $item_labels
          | ($labels | all(. as $wanted | ($item_labels | index($wanted)) != null)))
      | {
          number,
          title,
          labels,
          createdAt: (.createdAt // .created_at),
          updatedAt: (.updatedAt // .updated_at),
          state: (if .state == "open" then "OPEN" else "CLOSED" end)
        }
        + (if $with_body then {body} else {} end)
    ][: $limit]
  ' <<< "$pages")"
  emit_with_optional_jq "$payload" "$jq_expr"
  exit 0
fi

if [[ "$command_group" == pr && "$command_name" == list ]]; then
  shift 2
  repo='' state='' limit='' jq_expr='' json_fields=''
  labels=()
  if ! parse_list_args repo state limit jq_expr labels json_fields "$@"; then
    factory_gh_real "${original[@]}"; exit $?
  fi
  snapshot=''
  if [[ "$state" == open ]] && ! [[ " ${original[*]} " == *"author"* ]]; then
    snapshot="$(factory_snapshot "$repo" pr)" || snapshot=''
  fi
  merged_only=false
  if [[ -n "$snapshot" ]]; then
    pages="$(jq -c '[.]' <<< "$snapshot")"
  elif [[ "$state" == open ]]; then
    pages="$(factory_bounded_pages "repos/${repo}/pulls?state=open&per_page=100" "$limit")"
  else
    # REST has no merged state, and paging every closed PR is thousands of
    # requests; the newest-updated page holds every recent merge or close.
    [[ "$state" == merged ]] && merged_only=true
    [[ "$state" == all ]] || state=closed
    pages="[$(factory_api "repos/${repo}/pulls?state=${state}&sort=updated&direction=desc&per_page=100")]"
  fi
  with_body=false
  [[ ",${json_fields// /}," == *",body,"* ]] && with_body=true
  labels_json="$(printf '%s\n' "${labels[@]:-}" | jq -Rsc 'split("\n") | map(select(length > 0))')"
  payload="$(jq -c --argjson labels "$labels_json" --argjson limit "$limit" --argjson merged "$merged_only" \
      --argjson with_body "$with_body" '
    [
      .[][]
      | select(($merged | not) or ((.mergedAt // .merged_at) != null))
      | select([.labels[]?.name] as $item_labels
          | ($labels | all(. as $wanted | ($item_labels | index($wanted)) != null)))
      | {
          number,
          title,
          labels,
          headRefName: (.headRefName // .head.ref),
          headRefOid: (.headRefOid // .head.sha),
          # Preserve reconciliation fields already present in projected
          # canonical PRs, or available from the live REST fallback. The
          # omission previously turned real MERGEABLE/CLEAN into null/UNKNOWN
          # every time the CLI adapter fed a full-inventory refresh.
          mergeable: (if .mergeable == true then "MERGEABLE" elif .mergeable == false then "CONFLICTING" else .mergeable end),
          mergeStateStatus: ((.mergeStateStatus // .mergeable_state // "UNKNOWN") | ascii_upcase),
          author: {login: (.author.login // .user.login)},
          isCrossRepository: (.isCrossRepository // (.head.repo.full_name != .base.repo.full_name)),
          createdAt: (.createdAt // .created_at),
          updatedAt: (.updatedAt // .updated_at),
          isDraft: (.isDraft // .draft // false),
          mergedAt: (.mergedAt // .merged_at),
          state: (if (.mergedAt // .merged_at) != null then "MERGED"
                  elif .state == "open" then "OPEN" else "CLOSED" end)
        }
        + (if $with_body then {body} else {} end)
    ][: $limit]
  ' <<< "$pages")"
  emit_with_optional_jq "$payload" "$jq_expr"
  exit 0
fi

# shellcheck disable=SC2034  # namerefs write the caller's variables
parse_view_args() {
  local -n out_number=$1 out_repo=$2 out_jq=$3
  shift 3
  out_number="${1:-}"
  shift || true
  out_repo="${GITHUB_REPOSITORY:-}"
  out_jq=''
  [[ "$out_number" =~ ^[0-9]+$ ]] || return 2
  while (( $# )); do
    case "$1" in
      --repo)
        out_repo="$2"; shift 2 ;;
      --json)
        shift 2 ;;
      --jq)
        out_jq="$2"; shift 2 ;;
      *)
        return 2 ;;
    esac
  done
  [[ -n "$out_repo" ]] || return 2
}

if [[ "$command_group" == pr && "$command_name" == view ]]; then
  shift 2
  number='' repo='' jq_expr=''
  if ! parse_view_args number repo jq_expr "$@"; then
    factory_gh_real "${original[@]}"; exit $?
  fi
  raw="$(factory_gh_real api "repos/${repo}/pulls/${number}")"
  payload="$(jq -c '
    {
      number,
      title,
      body,
      labels,
      state: (if .merged_at != null then "MERGED" elif .state == "open" then "OPEN" else "CLOSED" end),
      isDraft: (.draft // false),
      mergeable: (if .mergeable == true then "MERGEABLE" elif .mergeable == false then "CONFLICTING" else "UNKNOWN" end),
      headRefOid: .head.sha,
      author: {login: .user.login},
      isCrossRepository: (.head.repo.full_name != .base.repo.full_name),
      baseRefName: .base.ref,
      headRefName: .head.ref,
      baseRefName: .base.ref,
      createdAt: .created_at,
      mergedAt: .merged_at,
      mergeCommit: (if .merged_at != null then {oid: .merge_commit_sha} else null end)
    }
  ' <<< "$raw")"
  emit_with_optional_jq "$payload" "$jq_expr"
  exit 0
fi

if [[ "$command_group" == issue && "$command_name" == view ]]; then
  shift 2
  number='' repo='' jq_expr=''
  if ! parse_view_args number repo jq_expr "$@"; then
    factory_gh_real "${original[@]}"; exit $?
  fi
  raw="$(factory_gh_real api "repos/${repo}/issues/${number}")"
  payload="$(jq -c '
    {
      number,
      title,
      body,
      labels,
      state: (if .state == "open" then "OPEN" else "CLOSED" end)
    }
  ' <<< "$raw")"
  emit_with_optional_jq "$payload" "$jq_expr"
  exit 0
fi

# `gh pr checks --required` exits 1 both when required checks fail and when
# GitHub reports that a PR simply has no checks. The latter is not a failed
# gate when the base branch is explicitly unprotected. Normalize only that
# narrow case so the controller and dispatcher share the same fail-closed
# interpretation without weakening protected-branch behavior.
if [[ "$command_group" == pr && "$command_name" == checks ]]; then
  set +e
  checks_output="$(factory_gh_real "${original[@]}" 2>&1)"
  checks_status=$?
  set -e

  if (( checks_status == 0 )); then
    [[ -z "$checks_output" ]] || printf '%s\n' "$checks_output"
    exit 0
  fi

  is_required=0
  repo="${GITHUB_REPOSITORY:-}"
  number=''
  for (( index=2; index < ${#original[@]}; index++ )); do
    arg="${original[$index]}"
    case "$arg" in
      --required)
        is_required=1 ;;
      --repo)
        if (( index + 1 < ${#original[@]} )); then
          repo="${original[$((index + 1))]}"
          index=$((index + 1))
        fi
        ;;
      *)
        if [[ -z "$number" && "$arg" =~ ^[0-9]+$ ]]; then
          number="$arg"
        fi
        ;;
    esac
  done

  no_checks=0
  if grep -Eq '^no (required )?checks reported on the .+ branch$' <<< "$checks_output"; then
    no_checks=1
  fi

  if (( is_required == 1 && no_checks == 1 )) && [[ -n "$repo" && -n "$number" ]]; then
    if pr_raw="$(factory_gh_real api "repos/${repo}/pulls/${number}" 2>/dev/null)"; then
      base_ref="$(jq -r '.base.ref // empty' <<< "$pr_raw")"
      if [[ -n "$base_ref" ]]; then
        encoded_base="$(jq -rn --arg value "$base_ref" '$value | @uri')"
        if branch_raw="$(factory_gh_real api "repos/${repo}/branches/${encoded_base}" 2>/dev/null)"; then
          protected="$(jq -r 'if has("protected") then .protected else true end' <<< "$branch_raw")"
          if [[ "$protected" == false ]]; then
            echo "factory gh REST shim: no required checks configured on unprotected base ${base_ref}; treating required-check gate as satisfied" >&2
            exit 0
          fi
        fi
      fi
    fi
  fi

  [[ -z "$checks_output" ]] || printf '%s\n' "$checks_output" >&2
  exit "$checks_status"
fi

factory_gh_real "${original[@]}"; exit $?
