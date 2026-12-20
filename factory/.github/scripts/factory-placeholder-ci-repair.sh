#!/usr/bin/env bash
# Evidence-backed CI-repair guard for trusted pre-push persistence.
#
# Worker wrappers source this from the trusted main checkout, before any PR
# branch is checked out, so a stale or hostile branch cannot downgrade the
# guard. Split out of free-model-factory-worker-primitives.sh, which may only
# shrink (cap derived from the base ref; see scripts/check_file_size.py).

factory_ci_repair_active() {
  local mode="${1:-${MODE:-}}" stage="${2:-${ASSIGNED_PR_STAGE:-}}" head="${3:-${EXPECTED_HEAD:-}}" action="${4:-${JEV_ACTION:-}}" action_head="${5:-${JEV_ACTION_HEAD:-}}"
  [[ "$mode" == pr && ( "$stage" == factory:ci ||
    ( "$stage" == factory:changes-requested && "$action" == ci-repair &&
      -n "$head" && "$head" == "$action_head" ) ) ]]
}

reject_placeholder_ci_repair_diff() {
  # CI-repair work must carry evidence-backed, relevant changes. Reject the
  # recognizable placeholder pattern: doc-only edits that add rerun/CI-fix
  # marker text or no substantive content, used to manufacture a fresh commit.
  # Scoped to CI repair lanes so legitimate README-only documentation issues are
  # unaffected (they are implemented as issues, not CI repairs).
  local base_ref="$1" changed_paths diff non_doc substantive marker_re
  factory_ci_repair_active || return 0
  changed_paths="$( (git diff --name-only --relative "$base_ref" 2>/dev/null; git ls-files --others --exclude-standard 2>/dev/null) | sed '/^$/d' | sort -u )"
  [[ -n "$changed_paths" ]] || return 0
  non_doc="$(printf '%s\n' "$changed_paths" | grep -Ev '(^|/)(README([.][^/]*)?|[^/]*[.](md|rst|txt|adoc))$' || true)"
  [[ -z "$non_doc" ]] || return 0
  # --no-ext-diff: an external diff driver configured on the host would
  # otherwise hide the +/- lines this guard inspects.
  diff="$(git diff --no-ext-diff --unified=0 --relative "$base_ref" -- 2>/dev/null || true)"
  # Untracked files never appear in the tracked diff, so inspect them alongside
  # it rather than only when the tracked diff is empty: a new placeholder doc
  # must not hide behind a substantive tracked edit in the same change.
  while IFS= read -r f; do
    [[ -n "$f" ]] || continue
    diff+="$(printf '\n+++ %s\n' "$f"; sed 's/^/+/' -- "$f" 2>/dev/null || true)"
  done <<< "$(git ls-files --others --exclude-standard 2>/dev/null)"
  # Match placeholders from the first content character: a marker preceded by
  # any non-'+' character, or starting the added line itself (plain-text form).
  marker_re='fix[[:space:]]+ci|trigger[[:space:]]+(a[[:space:]]+)?(new[[:space:]]+)?build|retrigger[[:space:]]+ci|retry[[:space:]]+ci|another[[:space:]]+(fix[[:space:]]+)?attempt|ci[[:space:]]+fix[[:space:]]+attempt|bump[[:space:]]+to[[:space:]]+retrigger'
  if printf '%s\n' "$diff" | grep -Eqi "^\+[^+].{0,160}($marker_re)|^\+($marker_re)"; then
    log "rejecting placeholder CI repair before push: doc-only diff contains rerun/placeholder text" >&2
    FACTORY_PUSH_BLOCKED_REASON='placeholder-ci-repair'
    git reset --hard "$base_ref" >/dev/null
    git clean -fd >/dev/null
    return 1
  fi
  substantive="$(printf '%s\n' "$diff" | grep -E '^\+[^+]' | grep -Ev '^\+[[:space:]]*$|^\+#+[[:space:]]*$|^\+[[:space:]]*[-*][[:space:]]*$' || true)"
  if [[ -z "$substantive" ]]; then
    log "rejecting placeholder CI repair before push: doc-only diff has no substantive evidence-backed content" >&2
    FACTORY_PUSH_BLOCKED_REASON='placeholder-ci-repair'
    git reset --hard "$base_ref" >/dev/null
    git clean -fd >/dev/null
    return 1
  fi
  return 0
}
