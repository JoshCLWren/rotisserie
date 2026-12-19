#!/usr/bin/env bash
# Pre-push scope guards and credentialed push — split from free-model-factory-worker-primitives.sh (sourced by the entry loader; do not run directly).
# New functions for this area belong in a new file in this directory.


changed_paths_json() {
  local base_ref="$1"
  {
    git diff --name-only --relative "$base_ref"
    git ls-files --others --exclude-standard
  } | jq -R -s 'split("\n") | map(select(length > 0)) | unique'
}

conflict_markers_present() {
  local file
  while IFS= read -r file; do
    [[ -n "$file" ]] || continue
    [[ -f "$file" ]] || continue
    if grep -qE '^(<<<<<<< |>>>>>>> |=======$)' "$file" 2>/dev/null; then
      return 0
    fi
  done < <(git diff --name-only --diff-filter=ACMRTUXB HEAD; git ls-files --others --exclude-standard)
  return 1
}

branch_folded_main_commits() {
  local ours theirs shared
  ours="$(git rev-list "$EXPECTED_HEAD"..HEAD 2>/dev/null || true)"
  theirs="$(git rev-list "$EXPECTED_HEAD"..origin/main 2>/dev/null || true)"
  [[ -n "$ours" && -n "$theirs" ]] || return 1
  shared="$(comm -12 <(printf '%s\n' "$ours" | sort) <(printf '%s\n' "$theirs" | sort))"
  [[ -n "$shared" ]]
}

# Adopted checkpoint snapshots move HEAD by design; only the model's own
# commits, merges or rewrites count as a changed head.
head_moved_by_model() {
  local head saved
  head="$(git rev-parse HEAD)"
  [[ "$head" != "$EXPECTED_HEAD" ]] || return 1
  saved="$(sed -n '1p' "${CHECKPOINT_REF_FILE:-/dev/null}" 2>/dev/null)"
  [[ -n "$saved" && "$head" == "$saved" ]] || return 0
  git merge-base --is-ancestor "$EXPECTED_HEAD" "$head" || return 0
  [[ -z "$(git rev-list --merges "$EXPECTED_HEAD..$head")" ]] || return 0
  git log --format=%s "$EXPECTED_HEAD..$head" | grep -qv '^checkpoint(factory): '
}

unclean_git_state_json() {
  local merge_head cherry_pick_head revert_head
  local merge_in_progress=false cherry_pick_in_progress=false revert_in_progress=false
  local unmerged_entries=false conflict_markers=false head_changed=false foreign_main_commits=false
  merge_head="$(git rev-parse -q --verify MERGE_HEAD 2>/dev/null || true)"
  [[ -z "$merge_head" ]] || merge_in_progress=true
  cherry_pick_head="$(git rev-parse -q --verify CHERRY_PICK_HEAD 2>/dev/null || true)"
  [[ -z "$cherry_pick_head" ]] || cherry_pick_in_progress=true
  revert_head="$(git rev-parse -q --verify REVERT_HEAD 2>/dev/null || true)"
  [[ -z "$revert_head" ]] || revert_in_progress=true
  [[ -z "$(git ls-files -u)" ]] || unmerged_entries=true
  if conflict_markers_present; then conflict_markers=true; fi
  if head_moved_by_model; then head_changed=true; fi
  if branch_folded_main_commits; then foreign_main_commits=true; fi
  jq -nc \
    --argjson merge_in_progress "$merge_in_progress" \
    --argjson cherry_pick_in_progress "$cherry_pick_in_progress" \
    --argjson revert_in_progress "$revert_in_progress" \
    --argjson unmerged_entries "$unmerged_entries" \
    --argjson conflict_markers "$conflict_markers" \
    --argjson head_changed "$head_changed" \
    --argjson foreign_main_commits "$foreign_main_commits" \
    '{merge_in_progress:$merge_in_progress,cherry_pick_in_progress:$cherry_pick_in_progress,revert_in_progress:$revert_in_progress,unmerged_entries:$unmerged_entries,conflict_markers:$conflict_markers,head_changed:$head_changed,foreign_main_commits:$foreign_main_commits}'
}

reject_out_of_scope_diff() {
  local mode="$1" number="$2" base_ref="$3" scope previous latest git_state decision reason
  scope="$(target_scope_text "$mode" "$number")"
  if [[ "$mode" == 'pr' ]]; then
    previous="$(gh api "repos/${GITHUB_REPOSITORY}/compare/$(gh api "repos/${GITHUB_REPOSITORY}/pulls/${number}" --jq .base.sha)...${base_ref}" \
      --jq '[.files[]?.filename] | unique')"
  else
    previous='[]'
  fi
  latest="$(changed_paths_json "$base_ref")"
  git_state="$(unclean_git_state_json)"
  decision="$(python3 "$TRUSTED_GUARD" \
    --previous-json "$previous" \
    --latest-json "$latest" \
    --git-state "$git_state" \
    --title "$(jq -r .title <<< "$scope")" \
    --body "$(jq -r .body <<< "$scope")" --findings-file "/tmp/factory-review-findings-${WORKER:-agent}-pr${number}.md")"
  if [[ "$(jq -r .reject <<< "$decision")" != true ]]; then
    return 0
  fi
  reason="$(jq -r .reason <<< "$decision")" && FACTORY_SCOPE_REJECTED_REASON="$reason"
  log "rejecting out-of-scope ${mode} #${number} diff before push (${reason}): git_state=$(jq -c .git_state <<< "$decision") factory_control_files=$(jq -c .factory_control_files <<< "$decision")"
  git reset --hard "$base_ref" >/dev/null
  git clean -fd >/dev/null
  return 1
}

factory_push_credential() {
  # Print "<source>\t<token>" for push and PR creation. Worker 48 uses its own
  # App, every other worker the shared factory App, and PR_REBASE_TOKEN only
  # when neither App is configured.
  # The minted installation token is not a repository secret, so Actions will
  # not mask it on its own: register ::add-mask:: before any other use. Xtrace
  # is suspended so `set -x` can never echo it, and nothing here writes it to
  # git config or logs.
  local had_xtrace=0 resolved source token
  [[ $- == *x* ]] && had_xtrace=1
  { set +x; } 2>/dev/null
  if ! resolved="$(bash .github/scripts/factory-worker-push-token.sh resolve)"; then
    echo 'factory push credential could not be resolved' >&2
    (( had_xtrace )) && set -x
    return 1
  fi
  source="${resolved%%$'\t'*}"
  token="${resolved#*$'\t'}"
  if [[ -z "$token" || "$token" == "$resolved" ]]; then
    echo 'factory push credential was empty' >&2
    (( had_xtrace )) && set -x
    return 1
  fi
  if [[ "$source" == installation ]]; then
    # Workflow commands are read from stderr as well as stdout; stdout here is
    # captured by the caller.
    printf '::add-mask::%s\n' "$token" >&2
    if [[ -z "${GITHUB_REPOSITORY:-}" ]]; then
      echo 'GITHUB_REPOSITORY is required to push with a worker installation token' >&2
      (( had_xtrace )) && set -x
      return 1
    fi
  fi
  printf '%s\t%s' "$source" "$token"
  (( had_xtrace )) && set -x
  return 0
}

factory_git_push() {
  # Usage: factory_git_push SOURCE TOKEN <git push args...>
  # PR_REBASE_TOKEN pushes use the remote the workflow already configured.
  # An installation-token push swaps the origin URL only for this one push and
  # always restores the previous URL, so the token is never left in git config.
  local source="$1" token="$2" had_xtrace=0 previous_url status=0
  shift 2
  if [[ "$source" != installation && -z "${FACTORY_PUSH_REPOSITORY:-}" ]]; then
    git push "$@"
    return $?
  fi
  [[ $- == *x* ]] && had_xtrace=1
  { set +x; } 2>/dev/null
  previous_url="$(git remote get-url origin 2>/dev/null || true)"
  git remote set-url origin "https://x-access-token:${token}@github.com/${FACTORY_PUSH_REPOSITORY:-$GITHUB_REPOSITORY}.git" || status=$?
  if (( status == 0 )); then
    git push "$@" || status=$?
  fi
  if [[ -n "$previous_url" ]]; then
    git remote set-url origin "$previous_url" || true
  else
    git remote set-url origin "https://github.com/${GITHUB_REPOSITORY}.git" || true
  fi
  (( had_xtrace )) && set -x
  return "$status"
}

stage_trusted_worker_app_helper() {
  # Copy the worker App helper and mapping from the trusted checkout before any
  # checkout_target switch, so a PR branch cannot supply the code that picks
  # the readable-handoff author. Missing files simply disable readable handoffs.
  [[ -z "${TRUSTED_WORKER_APP_HELPER:-}" ]] || return 0
  [[ -f .github/scripts/factory_worker_github_app.py ]] || return 0
  local trusted_dir
  trusted_dir="$(mktemp -d "${RUNNER_TEMP:-/tmp}/factory-worker-app.XXXXXX")"
  cp .github/scripts/factory_worker_github_app.py .github/scripts/factory_adopter.py .github/scripts/factory_crash.py "$trusted_dir/"
  if [[ -f .github/factory-worker-github-apps.json ]]; then
    cp .github/factory-worker-github-apps.json "$trusted_dir/factory-worker-github-apps.json"
    TRUSTED_WORKER_APP_MAPPING="$trusted_dir/factory-worker-github-apps.json"
    export TRUSTED_WORKER_APP_MAPPING
  fi
  TRUSTED_WORKER_APP_HELPER="$trusted_dir/factory_worker_github_app.py"
  export TRUSTED_WORKER_APP_HELPER
}
