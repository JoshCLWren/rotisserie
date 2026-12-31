#!/usr/bin/env bash
# Trusted deterministic work writer. A private index leaves the agent alone;
# snapshots go to a private per-run tracking branch; assigned PRs advance only
# through the trusted wrapper after its scope and fast-check guards.
set -Eeuo pipefail
crash_trap="$(dirname "${BASH_SOURCE[0]}")/factory_crash_trap.sh"
# shellcheck source=factory_crash_trap.sh
[[ ! -f "$crash_trap" ]] || source "$crash_trap"

[[ "$#" -eq 4 ]] || { echo 'usage: factory-work-checkpoint.sh MODE NUMBER WORKER RUN_ID' >&2; exit 2; }
mode="$1" number="$2" worker="$3" run_id="$4"
[[ "$mode" == issue || "$mode" == pr ]] || exit 2
[[ "$number" =~ ^[1-9][0-9]*$ && "$worker" =~ ^[1-9][0-9]*$ && "$run_id" =~ ^[1-9][0-9]*$ ]] || exit 2

interval="${FACTORY_CHECKPOINT_INTERVAL_SECONDS:-45}"
[[ "$interval" =~ ^[1-9][0-9]*$ ]] || exit 2
base_sha="$(git rev-parse --verify HEAD)"
base_tree="$(git rev-parse --verify "${base_sha}^{tree}")"
source_branch="$(git symbolic-ref --quiet --short HEAD)" || exit 2
issue="${FACTORY_CHECKPOINT_ISSUE:-}"
[[ "$mode" != issue ]] || issue="$number"
[[ -z "$issue" || "$issue" =~ ^[1-9][0-9]*$ ]] || exit 2
model="${FACTORY_CHECKPOINT_MODEL:-${FACTORY_MODEL:-unknown-model}}"
runtime_model="${FACTORY_CHECKPOINT_RUNTIME_MODEL:-${FACTORY_RUNTIME_MODEL:-$model}}"
model_source="${FACTORY_CHECKPOINT_SOURCE:-${SOURCE:-}}"
[[ "$model" != *$'\n'* && "$model" != *$'\r'* && "$runtime_model" != *$'\n'* && "$runtime_model" != *$'\r'* ]] || exit 2
model_slug="$(printf '%s' "$model" | LC_ALL=C tr '[:upper:]' '[:lower:]' | LC_ALL=C sed -E 's/[^a-z0-9]+/-/g; s/^-+//; s/-+$//' | cut -c1-80)"
[[ -n "$model_slug" ]] || model_slug=unknown-model
target_slug="issue-${issue:-unknown-pr-${number}}"
ref="refs/heads/factory/work-checkpoints/${target_slug}/${model_slug}/${run_id}"
state_dir="$(mktemp -d "${RUNNER_TEMP:-/tmp}/factory-checkpoint.XXXXXXXX")"
trap 'rm -rf "$state_dir"' EXIT
index="$state_dir/index"
last_tree="$base_tree"
last_commit="$base_sha"
stop_requested=0
trap 'stop_requested=1' USR1 TERM INT
# Flush after a model exits without stopping periodic protection during the
# wrapper's optional same-lease correction attempt.
trap ':' USR2

# These conventional transient directories are reserved independently of the
# model-editable ignore file. Keep this policy in the trusted writer copied
# before checkout. Exclude both directories and same-named symlinks.
artifact_paths=()
for artifact in target node_modules .pnpm-store .opencode-tools/pnpm-store .vitest-reports playwright-report test-results .opencode_logs; do
  for pattern in "**/$artifact" "**/$artifact/**"; do
    artifact_paths+=(":(glob)$pattern")
  done
done

publish_pending=0
checkpoint_published=0
publish_checkpoint() {
  [[ -n "${TRUSTED_CHECKPOINT_HANDOFF:-}" && -n "${GITHUB_REPOSITORY:-}" ]] || { publish_pending=0; return 0; }
  python3 "$TRUSTED_CHECKPOINT_HANDOFF" --repo "$GITHUB_REPOSITORY" --run-id "$run_id" || {
    echo '::warning::Checkpoint saved; work PR publication will retry' >&2
    return 1
  }
  publish_pending=0
}

# API/CI budget (2026-11-17): every interval used to run the GitHub-backed
# write check and full PR publication (~20 REST calls), and PR-mode snapshots
# also advanced the PR's head branch. Each such push re-ran every PR workflow
# and every check-completion wakeup dispatched the full controller, which
# exhausted the shared installation quota (PR #5299: 12 pushes in 11 minutes).
# Snapshots now go only to the run's private tracking branch (no PR, no
# workflows: push triggers are main-only). An unchanged worktree costs zero API
# calls, and publication happens once, on the final flush. The trusted wrapper
# alone advances an assigned PR after its scope and fast-check guards pass.
checkpoint_once() {
  local current_tree commit parent local_head artifact_commit current_main merge_base
  local -a changed_paths=()
  local path
  # RUNNER_TEMP cleanup or an interrupted prior run can remove the private
  # directory; recreate it instead of failing every future snapshot on index.lock.
  mkdir -p "$state_dir"
  # The agent can inspect refs, but this writer only snapshots the exact
  # checked-out target branch. Never follow its arbitrary branch switches.
  [[ "$(git symbolic-ref --quiet --short HEAD 2>/dev/null || :)" == "$source_branch" ]] || return 0
  # Changed-paths patch semantics (owner decision; principles 1/4/10):
  # the snapshot is only the worker's changes versus its merge-base with
  # current main, applied onto a tree seeded from canonical current main.
  # There is deliberately no currency gate: with whole-tree snapshots
  # gone, a stale base cannot resurrect anything, because paths the
  # worker never touched are never carried in the patch -- files deleted
  # on main stay absent and untouched paths carry main's newer bytes. At
  # high merge velocity a base goes stale within minutes, so refusing to
  # publish would only manufacture refusal churn and force pointless
  # rebases. Conflicts on files both sides touched still surface honestly
  # at merge / PR-head advancement, which keep their existing guards; the
  # writer never rebases silently.
  #
  # The fetch remains only to obtain the canonical seed, and it must fail
  # closed: publishing from a stale local seed could resurrect main-side
  # deletions. A fetch failure is not a currency refusal -- once main is
  # reachable, the same patch publishes unchanged from any base.
  GIT_TERMINAL_PROMPT=0 git fetch --quiet origin '+refs/heads/main:refs/remotes/origin/main' || {
    echo '::error::Factory checkpoint refused: could not fetch origin/main to seed the checkpoint from canonical main; refusing to publish from an unverified seed' >&2
    return 1
  }
  current_main="$(git rev-parse --verify refs/remotes/origin/main)" || return 1
  local_head="$(git rev-parse HEAD)" || return 1
  merge_base="$(git merge-base "$local_head" "$current_main")" || return 1
  # Changed paths only: seed the private index from canonical current
  # main, then apply only paths that differ from the merge-base --
  # tracked/staged/worktree changes via diff, plus non-ignored untracked
  # files. Untouched paths therefore always carry canonical main bytes and
  # paths deleted on main cannot reappear. Nested lockfiles below the repo
  # root and reserved artifact paths are never swept in: they are filtered
  # out of the changed set before the single batched add (pathspec excludes
  # combined with literal file pathspecs silently drop nested adds, so the
  # filter lives here instead).
  GIT_INDEX_FILE="$index" git read-tree "$current_main" || return 1
  while IFS= read -r -d '' path; do changed_paths+=("$path"); done < <(git diff --name-only -z --no-renames "$merge_base" --)
  while IFS= read -r -d '' path; do changed_paths+=("$path"); done < <(git ls-files --others --exclude-standard -z)
  # Classify each surviving changed path by (in seed index?, in worktree?)
  # before touching the index. A path absent from BOTH -- the worker and
  # main both deleted it after the branch point -- must never reach
  # `git add`: the pathspec matches nothing and git aborts the whole
  # batch (exit 128), which would kill every later checkpoint including
  # unrelated edits. Such a path is already in its desired end state in
  # the seed, so it is a no-op. A path only in the seed is the worker's
  # deletion of a file main still has, staged with `git rm --cached`. A
  # path in the worktree (worker edit or new file; including a worker
  # edit to a file main deleted, which downstream merge surfaces as a
  # modify/delete conflict) goes through the single batched add -- every
  # pathspec there exists, so the batch cannot die on one bad path.
  local -A seed_paths=()
  local seed_path
  while IFS= read -r -d '' seed_path; do seed_paths["$seed_path"]=1; done < <(GIT_INDEX_FILE="$index" git ls-files -z)
  local -a add_paths=() delete_paths=()
  for path in "${changed_paths[@]}"; do
    case "$path" in
      */package-lock.json|*/pnpm-lock.yaml) continue ;;
    esac
    if [[ "/$path/" =~ /(target|node_modules|\.pnpm-store|\.vitest-reports|playwright-report|test-results|\.opencode_logs)/ || "$path" =~ (^|/)\.opencode-tools/pnpm-store(/|$) ]]; then
      continue
    fi
    if [[ -e "$path" || -L "$path" ]]; then
      add_paths+=("./$path")
    elif [[ -n "${seed_paths[$path]:-}" ]]; then
      delete_paths+=("./$path")
    fi
  done
  # Nothing publishable has changed versus the merge-base and no earlier
  # checkpoint from this run needs retracting: an unchanged worktree on a
  # stale base must not publish main's movement as an empty checkpoint.
  if (( ${#add_paths[@]} == 0 && ${#delete_paths[@]} == 0 && checkpoint_published == 0 )); then
    return 0
  fi
  if (( ${#add_paths[@]} > 0 )); then
    GIT_INDEX_FILE="$index" git add -A -- "${add_paths[@]}" || return 1
  fi
  if (( ${#delete_paths[@]} > 0 )); then
    GIT_INDEX_FILE="$index" git rm -r --cached --ignore-unmatch --quiet -- "${delete_paths[@]}" || return 1
  fi
  current_tree="$(GIT_INDEX_FILE="$index" git write-tree)" || return 1
  [[ "$current_tree" != "$last_tree" ]] || return 0
  if [[ -n "${TRUSTED_CHECKPOINT_HANDOFF:-}" ]]; then
    python3 "$TRUSTED_CHECKPOINT_HANDOFF" --repo "$GITHUB_REPOSITORY" \
      --run-id "$run_id" --check-write --mode "$mode" --number "$number" --worker "$worker" --work-branch "${ref#refs/heads/}" || return 1
  fi
  parent="$last_commit"
  local_head="$(git rev-parse HEAD)" || return 1
  # Preserve ordinary commits made after a wrapper/worker adopted this ancestry.
  if git merge-base --is-ancestor "$last_commit" "$local_head"; then
    # A worker-created commit could otherwise smuggle artifact history into
    # the remote even when the snapshot tree itself is clean.
    artifact_commit="$(git rev-list --full-history --max-count=1 "$local_head" "^$last_commit" -- "${artifact_paths[@]}")" || return 1
    if [[ -n "$artifact_commit" ]]; then
      echo '::warning::Worker ancestry changes reserved artifact paths; retaining work locally, checkpoint push refused' >&2
      return 1
    fi
    parent="$local_head"
  elif git merge-base --is-ancestor "$local_head" "$last_commit"; then
    parent="$last_commit"
  else
    # The worker rewrote ancestry by explicitly rebasing/merging (the
    # writer itself never rebases). Re-anchor without rewriting published
    # history: an unpublished run parents on the rebased head; a published
    # run stays a fast-forward over its last checkpoint commit. Either way
    # the snapshot tree is already seeded from canonical current main with
    # only changed paths applied, so no stale bytes ride along.
    artifact_commit="$(git rev-list --full-history --max-count=1 "$local_head" "^$merge_base" -- "${artifact_paths[@]}")" || return 1
    if [[ -n "$artifact_commit" ]]; then
      echo '::warning::Rebased ancestry changes reserved artifact paths; retaining work locally, checkpoint push refused' >&2
      return 1
    fi
    (( checkpoint_published != 0 )) || parent="$local_head"
  fi
  commit="$(printf 'checkpoint(factory): worker %s run %s %s #%s (persisted work; validation pending)\n\nIssue: %s\nModel-source: %s\nRuntime-model: %s\nSource-branch: %s\nBase-commit: %s\nModel: %s\n' \
    "$worker" "$run_id" "$mode" "$number" "${issue:-unknown}" "${model_source:-unknown}" "$runtime_model" "$source_branch" "$base_sha" "$model" | git commit-tree "$current_tree" -p "$parent")" || return 1
  # Fast-forward only; never force. The assigned PR branch is not touched.
  if GIT_TERMINAL_PROMPT=0 git push --quiet origin "$commit:$ref"; then
    last_tree="$current_tree"
    last_commit="$commit"
    checkpoint_published=1
    publish_pending=1
    if [[ -n "${FACTORY_CHECKPOINT_REF_FILE:-}" ]]; then
      printf '%s\n%s\n' "$commit" "${ref#refs/heads/}" > "$FACTORY_CHECKPOINT_REF_FILE.tmp"
      mv "$FACTORY_CHECKPOINT_REF_FILE.tmp" "$FACTORY_CHECKPOINT_REF_FILE"
    fi
    printf '[factory-checkpoint] saved %s #%s: %s (%s)\n' "$mode" "$number" "$ref" "$commit"
  else
    echo '::warning::Factory checkpoint push failed; retrying on next interval' >&2
    return 1
  fi
}

# A signal from the trusted wrapper performs one final snapshot and exits.
# Periodic pushes preserve earlier edits even if Actions force-kills the job
# before EXIT or TERM handlers can run.
while :; do
  sleep "$interval" &
  sleep_pid=$!
  wait "$sleep_pid" || true
  kill "$sleep_pid" 2>/dev/null || true
  checkpoint_once || echo '::warning::Factory checkpoint attempt failed' >&2
  if (( stop_requested != 0 )); then
    # TERM/USR1 can arrive while git or PR publication is running. Capture
    # again after that operation so a final correction cannot miss the flush.
    checkpoint_once || echo '::warning::Final factory checkpoint attempt failed' >&2
    # Publish once, bounded, after the session's snapshots are complete.
    for delay in 0 2 5; do
      (( publish_pending == 1 )) || break
      sleep "$delay"
      publish_checkpoint || true
    done
    break
  fi
done
