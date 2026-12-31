#!/usr/bin/env bash
# Persisting work and handoff — split from free-model-factory-worker-primitives.sh (sourced by the entry loader; do not run directly).
# New functions for this area belong in a new file in this directory.


worker_via_label() {
  local model="${MODEL##*/}"
  model="${model%:free}"
  local name="via:${SOURCE}/${model}"
  printf '%s' "${name:0:50}"
}

mark_worker_via() {
  # One readable last-assigned label. Replace every earlier via:* label on the
  # target with the provider/model assigned now; leave all other labels alone.
  local number="$1" name current old attempt has_name
  local -a removes
  [[ "$number" =~ ^[1-9][0-9]*$ ]] || return 0
  name="$(LC_ALL=C worker_via_label)"
  for attempt in 1 2 3; do
    if current="$(gh issue view "$number" --json labels \
        --jq '.labels[].name | select(startswith("via:"))' 2>/dev/null)"; then
      removes=()
      has_name=0
      while IFS= read -r old; do
        [[ -n "$old" ]] || continue
        if [[ "$old" == "$name" ]]; then
          has_name=1
        else
          removes+=(--remove-label "$old")
        fi
      done <<< "$current"
      (( has_name == 0 || ${#removes[@]} > 0 )) || return 0
      if (( has_name == 0 )); then
        gh label create "$name" --color c5def5 \
          --description 'Factory provider and model last assigned' --force >/dev/null 2>&1 || {
          sleep $(( attempt * 2 ))
          continue
        }
      fi
      if gh issue edit "$number" --add-label "$name" "${removes[@]}" >/dev/null 2>&1; then
        return 0
      fi
    fi
    sleep $(( attempt * 2 ))
  done
  echo "::warning::Could not set ${name} on #${number}"
  return 0
}

mark_worker_via_task() {
  # Label the assigned target and, for a PR, the issue it delivers.
  local linked=''
  mark_worker_via "$NUMBER"
  if [[ "$MODE" == pr ]]; then
    linked="$(linked_issue_from_pr "$NUMBER" 2>/dev/null)" || linked=''
    [[ -z "$linked" || "$linked" == "$NUMBER" ]] || mark_worker_via "$linked"
  fi
  return 0
}

post_readable_handoff() {
  # Human-readable implementation/repair/review handoff (#3135). Worker 48 posts
  # through its own App; every other worker posts through the shared factory App
  # when its secrets exist. Without an App the worker posts nothing new.
  # Trusted marker comments never come through here: they keep using the
  # ambient workflow GH_TOKEN (github-actions[bot]). GH_TOKEN is only overridden
  # for this one gh call and the git remote is never touched.
  local kind="$1" number="$2" head="${3:-}" detail="${4:-}"
  local helper="${TRUSTED_WORKER_APP_HELPER:-.github/scripts/factory_worker_github_app.py}"
  local mapping="${TRUSTED_WORKER_APP_MAPPING:-${FACTORY_WORKER_APP_MAPPING:-}}"
  local resolved source token body_file had_xtrace=0
  # The minted installation token is not a repository secret, so Actions will
  # not mask it on its own. Suspend xtrace for the whole handoff so `set -x`
  # can never echo it, and register ::add-mask:: before any other use.
  [[ $- == *x* ]] && had_xtrace=1
  { set +x; } 2>/dev/null
  [[ -f "$helper" ]] || { (( had_xtrace )) && set -x; return 0; }
  if [[ -n "$mapping" ]]; then
    resolved="$(FACTORY_WORKER_APP_MAPPING="$mapping" python3 "$helper" resolve-handoff 2>/dev/null)" || { (( had_xtrace )) && set -x; return 0; }
  else
    resolved="$(python3 "$helper" resolve-handoff 2>/dev/null)" || { (( had_xtrace )) && set -x; return 0; }
  fi
  source="${resolved%%$'\t'*}"
  token="${resolved#*$'\t'}"
  [[ "$source" == installation && -n "$token" ]] || { (( had_xtrace )) && set -x; return 0; }
  # Workflow commands are read from stderr as well as stdout.
  printf '::add-mask::%s\n' "$token" >&2
  body_file="$(mktemp "${RUNNER_TEMP:-/tmp}/factory-readable-handoff.XXXXXX.md")"
  if ! python3 "$helper" render-handoff \
    --kind "$kind" --worker "$WORKER" --display "$DISPLAY" --model "$MODEL" \
    --head "$head" --detail "$detail" > "$body_file"; then
    rm -f "$body_file"
    (( had_xtrace )) && set -x
    return 0
  fi
  if ! GH_TOKEN="$token" gh issue comment "$number" --body-file "$body_file" >/dev/null 2>&1; then
    log "readable ${kind} handoff for #${number} could not be posted by the worker App; trusted state is unaffected" >&2
  fi
  rm -f "$body_file"
  (( had_xtrace )) && set -x
  return 0
}

factory_advance_display() {
  local served=''
  if [[ "$SOURCE" == kilo-auto && -n "${KILO_SERVED_MODELS_FILE:-}" && -f "$KILO_SERVED_MODELS_FILE" ]]; then
    served="$(grep -E '^[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,199}$' "$KILO_SERVED_MODELS_FILE" \
      | sort -u | paste -sd ',' - || true)"
  fi
  if [[ -n "$served" ]]; then
    printf '%s (served: %s)' "$DISPLAY" "$served"
  else
    printf '%s' "$DISPLAY"
  fi
}

find_overlapping_factory_pr() {
  local issue="$1" branch="$2" changed prs pr linked files matched
  changed="$(git diff --cached --name-only --no-renames -z | jq -Rsc 'split("\u0000") | map(select(length > 0))')" || return 2
  prs="$(gh pr list --state open --label factory --limit 1000 --json number,headRefName)" || return 2
  # A saturated list is incomplete evidence; never assume no overlap.
  [[ "$(jq 'length' <<< "$prs")" -lt 1000 ]] || return 2
  while IFS= read -r pr; do
    [[ -n "$pr" ]] || continue
    linked="$(linked_issue_from_pr "$pr")" || return 2
    [[ "$linked" == "$issue" ]] || continue
    files="$(gh api --paginate --slurp "repos/${GITHUB_REPOSITORY}/pulls/${pr}/files?per_page=100")" || return 2
    matched="$(jq -r --argjson changed "$changed" '
      [.[][] | .filename, .previous_filename // empty]
      | any(. as $path | $changed | index($path) != null)
    ' <<< "$files")" || return 2
    if [[ "$matched" == true ]]; then
      jq -c --argjson pr "$pr" '.[] | select(.number == $pr)' <<< "$prs"
      return 0
    fi
  done < <(jq -r --arg branch "$branch" 'sort_by(.number)[] | select(.headRefName != $branch) | .number' <<< "$prs")
  printf '{}\n'
}

adopt_persisted_work() {
  local head saved_branch changed path status
  [[ -n "${CHECKPOINT_REF_FILE:-}" && -s "$CHECKPOINT_REF_FILE" ]] || return 0
  head="$(sed -n '1p' "$CHECKPOINT_REF_FILE")"
  saved_branch="$(sed -n '2p' "$CHECKPOINT_REF_FILE")"
  [[ "$head" =~ ^[a-f0-9]{40}$ && "$saved_branch" == factory/work-checkpoints/* ]] || return 1
  git fetch origin "refs/heads/$saved_branch" >&2 || return 1
  [[ "$(git rev-parse FETCH_HEAD)" == "$head" ]] || return 1
  git merge-base --is-ancestor "$EXPECTED_HEAD" "$head" || return 1
  # Never overwrite ordinary commits made since the last snapshot.
  if git merge-base --is-ancestor "$head" HEAD; then
    :
  elif git merge-base --is-ancestor HEAD "$head"; then
    # The checkpoint tree is seeded from current main, but the worker's
    # worktree may still be based on an older checkout. A mixed reset alone
    # would turn untouched main-side updates into apparent worker reversions.
    # Refresh those paths first, retaining every actual local edit (including
    # untracked files and edits made after the last checkpoint).
    changed="$(mktemp)" || return 1
    git diff --name-only --no-renames -z HEAD "$head" -- > "$changed" || {
      rm -f "$changed"; return 1;
    }
    while IFS= read -r -d '' path; do
      if git diff --quiet HEAD -- ":(literal)$path"; then
        # An untracked file may be a new/late model edit or an ignored local
        # artifact. Never overwrite it just because the checkpoint added it.
        if [[ -e "$path" || -L "$path" ]] && ! git ls-files --error-unmatch -- ":(literal)$path" >/dev/null 2>&1; then
          continue
        fi
        if ! git restore --source="$head" --staged --worktree -- ":(literal)$path" >&2; then
          rm -f "$changed"; return 1
        fi
      else
        status=$?
        if (( status != 1 )); then rm -f "$changed"; return 1; fi
      fi
    done < "$changed"
    rm -f "$changed"
    git reset --mixed "$head" >&2 || return 1
  else
    return 1
  fi
  [[ "$MODE" != issue ]] || BRANCH="$saved_branch"
}

redirect_issue_to_overlapping_pr() {
  local issue="$1" overlap pr branch patch timeout_seconds
  [[ -n "$(git status --porcelain)" ]] || return 0
  git add -A || return 2
  overlap="$(find_overlapping_factory_pr "$issue" "$BRANCH")" || return 2
  pr="$(jq -r '.number // empty' <<< "$overlap")"
  [[ -n "$pr" ]] || return 0
  branch="$(jq -er '.headRefName' <<< "$overlap")" || return 2
  # Reuse only an unowned or already-self-owned PR. Never steal a live lease.
  if ! current_owner_is_self "$pr" && ! claim_unowned_pr "$pr"; then
    log "same-issue file overlap belongs to active PR #${pr}; refusing another PR" >&2
    return 2
  fi
  patch="$(mktemp "${RUNNER_TEMP:-/tmp}/factory-overlap.XXXXXX.patch")" || return 2
  git diff --no-ext-diff --no-textconv --no-color --cached --binary > "$patch" || return 2
  log "prepared overlap patch retained at ${patch} until successful application" >&2
  # checkout_target rejects fork repositories and verifies the exact remote head.
  checkout_target pr "$pr" "$branch" >&2 || return 2
  MODE=pr NUMBER="$pr" BRANCH="$branch"
  replace_labels "$pr" "$OWNER" factory:building || return 2
  log "advancing overlapping PR #${pr} for issue #${issue} instead of opening a duplicate" >&2
  if ! git apply --3way --index "$patch" >&2; then
    timeout_seconds=$(( $(remaining) - 480 ))
    (( timeout_seconds >= 300 )) || return 2
    # Reconcile the prepared change with existing work on the actual PR branch;
    # normal PR fast checks still run before any push.
    run_agent pr "$pr" "$timeout_seconds" >&2 || return 2
    [[ -z "$(git ls-files -u)" ]] || return 2
  fi
  rm -f "$patch"
}

persist_issue_pr() {
  # The push credential (possibly a minted installation token) lives in locals
  # below. Suspend xtrace for the whole persistence step so `set -x` cannot
  # echo it, then restore the caller's tracing state.
  local had_xtrace=0 status=0
  [[ $- == *x* ]] && had_xtrace=1
  { set +x; } 2>/dev/null
  _persist_issue_pr_untraced "$@" || status=$?
  (( had_xtrace )) && set -x
  return "$status"
}

_persist_issue_pr_untraced() {
  local number="$1" branch="$2" pr title body base_ref
  base_ref="$EXPECTED_HEAD"
  [[ -n "$(git status --porcelain)" ]] || ! git diff --quiet "$base_ref" HEAD || return 1
  if ! reject_out_of_scope_diff 'issue' "$number" "$base_ref"; then
    return 1
  fi
  if ! factory_run_fast_checks "$base_ref" "/tmp/factory-fast-checks-${WORKER}.log" >&2; then
    log "fast checks failed for issue #${number}; not pushing (log: /tmp/factory-fast-checks-${WORKER}.log)" >&2
    factory_report_fast_check_failure 'issue' "$number" "/tmp/factory-fast-checks-${WORKER}.log"
    FACTORY_PUSH_BLOCKED_REASON='fast-checks-failed'
    return 1
  fi
  git add -A >&2
  # Revalidate immediately before creating a new branch/PR. A late overlap or
  # unreadable GitHub state must not turn into another conflicting PR.
  local overlap
  overlap="$(find_overlapping_factory_pr "$number" "$branch")" || return 1
  if [[ -n "$(jq -r '.number // empty' <<< "$overlap")" ]]; then
    log 'same-issue overlap appeared during validation; refusing duplicate PR' >&2
    return 1
  fi
  if [[ -n "${TRUSTED_CHECKPOINT_HANDOFF:-}" ]]; then
    python3 "$TRUSTED_CHECKPOINT_HANDOFF" --repo "$GITHUB_REPOSITORY" \
      --run-id "$GITHUB_RUN_ID" --check-write --mode issue --number "$number" \
      --worker "$WORKER" --work-branch "$branch" || return 1
  fi
  # 7448: skip no-op persist ONLY when tree unchanged vs base AND HEAD unchanged
  # vs last persisted head for same target. Last-persist source: EXPECTED_HEAD,
  # recorded by checkout_target as the target branch/PR head at checkout time.
  local last_persisted_head="$EXPECTED_HEAD"
  if git diff --cached --quiet "$base_ref" && [[ "$(git rev-parse HEAD)" == "$last_persisted_head" ]]; then
    log "persist: tree unchanged vs ${base_ref} and HEAD unchanged vs last persisted head ${last_persisted_head}; skipping no-op persist for issue #${number}" >&2
    return 1
  fi
  # Adoption can leave HEAD already at the desired tree; keep the advance marker
  # commit (empty) so the adopted content is pushed without reapplying it.
  local allow_empty=()
  git diff --cached --quiet HEAD && allow_empty=(--allow-empty)
  git commit ${allow_empty[@]+"${allow_empty[@]}"} -m "factory: advance #${number} with $(factory_advance_display)" -m "Model: ${RUNTIME_MODEL}" >&2
  # The agent may be running on a local worktree branch whose name differs from
  # the target branch. Push the exact commit we just created, then verify that
  # GitHub's branch ref is actually at that commit before reporting success.
  local pushed_head remote_head push_credential push_source push_token
  pushed_head="$(git rev-parse HEAD)"
  push_credential="$(factory_push_credential)" || return 1
  push_source="${push_credential%%$'\t'*}"
  push_token="${push_credential#*$'\t'}"
  factory_git_push "$push_source" "$push_token" --set-upstream origin "HEAD:$branch" >&2
  remote_head="$(git ls-remote origin "refs/heads/${branch}" | awk '{print $1}')"
  if [[ "$remote_head" != "$pushed_head" ]]; then
    log "push verification failed for ${branch}: expected ${pushed_head}, found ${remote_head:-missing}" >&2
    return 1
  fi
  pr="$(gh pr list --state open --head "$branch" --json number --jq '.[0].number // empty')"
  if [[ -z "$pr" ]]; then
    title="$(gh issue view "$number" --json title --jq .title)"
    body="$(printf 'Closes #%s.\n\nModel: %s\nSource: %s\nWorker: %s\n\nProduced by fixed-model Factory %s (%s). Normal exact-head factory merge gates apply.\n' \
      "$number" "$MODEL" "$SOURCE" "$WORKER_ID" "$WORKER" "$DISPLAY")"
    # PR creation must use the same actor as the push: the worker's App
    # installation token when configured, else PR_REBASE_TOKEN. The workflow token stays github-actions[bot] for
    # controller calls and is not a worker App.
    GH_TOKEN="$push_token" \
      gh pr create --base main --head "$branch" --title "$title" --body "$body" >/tmp/factory-pr-url
    pr="$(gh pr list --state open --head "$branch" --json number --jq '.[0].number')"
  fi
  echo "$pr"
}

persist_pr_changes() {
  # The push credential (possibly a minted installation token) lives in locals
  # below. Suspend xtrace for the whole persistence step so `set -x` cannot
  # echo it, then restore the caller's tracing state.
  local had_xtrace=0 status=0
  [[ $- == *x* ]] && had_xtrace=1
  { set +x; } 2>/dev/null
  _persist_pr_changes_untraced "$@" || status=$?
  (( had_xtrace )) && set -x
  return "$status"
}

_persist_pr_changes_untraced() {
  local pr="$1" branch="$2" base_ref
  local FACTORY_PUSH_REPOSITORY="${PR_HEAD_REPOSITORY:-}"
  if [[ "$FACTORY_PUSH_REPOSITORY" == "${GITHUB_REPOSITORY:-}" ]]; then
    FACTORY_PUSH_REPOSITORY=''
  fi
  base_ref="$EXPECTED_HEAD"
  [[ -n "$(git status --porcelain)" ]] || ! git diff --quiet "$base_ref" HEAD || return 1
  if ! reject_out_of_scope_diff 'pr' "$pr" "$base_ref" || ! reject_placeholder_ci_repair_diff "$base_ref"; then
    return 1
  fi
  local fast_check_log="/tmp/factory-fast-checks-${WORKER}.log"
  if ! factory_run_fast_checks "$base_ref" "$fast_check_log" >&2; then
    local retry_timeout=0 retry_passed=0
    # Keep useful, unpushed repairs in this ephemeral worktree for one bounded
    # correction. Previously we hard-reset immediately, forcing the next
    # worker to rediscover the same check failure on an unchanged PR head.
    # Review-only work and all other persistence paths retain their behavior.
    if [[ "${ASSIGNED_PR_STAGE:-}" == 'factory:changes-requested' ]] \
      && declare -F remaining >/dev/null \
      && declare -F run_agent >/dev/null; then
      retry_timeout=$(( $(remaining) - 300 ))
      (( retry_timeout > 900 )) && retry_timeout=900
      if (( retry_timeout >= 300 )); then
        log "PR #${pr} failed trusted pre-push checks; offering one same-lease correction (no push yet)"
        if declare -F start_work_checkpoint >/dev/null; then start_work_checkpoint; fi
        if FACTORY_FAST_CHECK_FEEDBACK_FILE="$fast_check_log" \
          run_agent pr "$pr" "$retry_timeout"; then
          # The correction can add files or rewrite the diff. Recheck BOTH
          # independent guards; a model's own success message proves nothing.
          if reject_out_of_scope_diff 'pr' "$pr" "$base_ref" \
            && reject_placeholder_ci_repair_diff "$base_ref" && factory_run_fast_checks "$base_ref" "$fast_check_log" >&2; then
            retry_passed=1
          fi
        fi
      fi
    fi
    if declare -F stop_work_checkpoint >/dev/null; then
      stop_work_checkpoint
      adopt_persisted_work || return 1
    fi
    if (( ! retry_passed )); then
      log "fast checks still failed for pr #${pr}; retaining persisted edits (log: ${fast_check_log})" >&2
      factory_report_fast_check_failure 'pr' "$pr" "$fast_check_log"
      FACTORY_PUSH_BLOCKED_REASON='fast-checks-failed'
      return 1
    fi
    log "PR #${pr} corrected fast-check failures in the same lease; safe persistence gates passed"
  fi
  git add -A
  # 7448: skip no-op persist ONLY when tree unchanged vs base AND HEAD unchanged
  # vs last persisted head for same target. Last-persist source: EXPECTED_HEAD,
  # recorded by checkout_target as the target branch/PR head at checkout time.
  local last_persisted_head="$EXPECTED_HEAD"
  if git diff --cached --quiet "$base_ref" && [[ "$(git rev-parse HEAD)" == "$last_persisted_head" ]]; then
    log "persist: tree unchanged vs ${base_ref} and HEAD unchanged vs last persisted head ${last_persisted_head}; skipping no-op persist for PR #${pr}" >&2
    return 1
  fi
  if [[ -n "${TRUSTED_CHECKPOINT_HANDOFF:-}" ]]; then
    python3 "$TRUSTED_CHECKPOINT_HANDOFF" --repo "$GITHUB_REPOSITORY" \
      --run-id "$GITHUB_RUN_ID" --check-write --mode pr --number "$pr" \
      --worker "$WORKER" --work-branch "$branch" || return 1
  fi
  # Adoption can leave HEAD already at the desired tree; keep the advance marker
  # commit (empty) so the adopted content is pushed without reapplying it.
  local allow_empty=()
  git diff --cached --quiet HEAD && allow_empty=(--allow-empty)
  git commit ${allow_empty[@]+"${allow_empty[@]}"} -m "factory: advance PR #${pr} with $(factory_advance_display)" -m "Model: ${RUNTIME_MODEL}"
  local pushed_head remote_head push_credential
  pushed_head="$(git rev-parse HEAD)"
  if [[ -n "$FACTORY_PUSH_REPOSITORY" ]]; then
    [[ -n "${PR_REBASE_TOKEN:-}" ]] || return 1
    push_credential="$(printf 'pat\t%s' "$PR_REBASE_TOKEN")"
  else
    push_credential="$(factory_push_credential)" || return 1
  fi
  factory_git_push "${push_credential%%$'\t'*}" "${push_credential#*$'\t'}" origin "HEAD:$branch"
  if [[ -n "$FACTORY_PUSH_REPOSITORY" ]]; then
    remote_head="$(gh api "repos/${GITHUB_REPOSITORY}/pulls/${pr}" --jq '.head.sha')"
  else
    remote_head="$(git ls-remote origin "refs/heads/${branch}" | awk '{print $1}')"
  fi
  if [[ "$remote_head" != "$pushed_head" ]]; then
    log "push verification failed for ${branch}: expected ${pushed_head}, found ${remote_head:-missing}" >&2
    return 1
  fi
  replace_labels "$pr" "$OWNER" 'factory:review'
}
