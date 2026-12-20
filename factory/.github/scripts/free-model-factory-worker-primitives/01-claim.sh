#!/usr/bin/env bash
# Claim, lease, and label helpers — split from free-model-factory-worker-primitives.sh (sourced by the entry loader; do not run directly).
# New functions for this area belong in a new file in this directory.


log() { printf '[factory:%s][source:%s][model:%s] %s\n' "$WORKER" "$SOURCE" "$MODEL" "$*"; }
remaining() { echo $((DEADLINE - $(date +%s))); }
contains_skip_pr() {
  local needle="$1" item
  for item in "${SKIP_PRS[@]:-}"; do
    [[ "$item" == "$needle" ]] && return 0
  done
  return 1
}

stage_trusted_guard() {
  # The worker starts on the trusted main checkout. Copy the guard to a stable location BEFORE any
  # checkout_target switches onto an adopted PR branch, then invoke only this copy for pre-push
  # decisions. A stale PR branch copy of fixed-model-guard.py can never downgrade the decision.
  TRUSTED_GUARD="${TRUSTED_GUARD:-}"
  if [[ -z "$TRUSTED_GUARD" ]]; then
    TRUSTED_GUARD="$(mktemp /tmp/factory-fixed-model-guard.XXXXXX.py)"
  fi
  cp .github/scripts/fixed-model-guard.py "$TRUSTED_GUARD"
  chmod +x "$TRUSTED_GUARD"
  python3 "$TRUSTED_GUARD" --self-test >/dev/null 2>&1
}

replace_labels() {
  local number="$1" owner="$2" stage="$3"
  local labels target
  labels="$(gh api "repos/${GITHUB_REPOSITORY}/issues/${number}/labels?per_page=100" --jq '[.[].name]')"
  target="$(jq -c --arg owner "$owner" --arg stage "$stage" --arg owner_re "$OWNER_RE" --arg stage_re "$STAGE_RE" '
    map(select((test($owner_re)|not) and (test($stage_re)|not) and . != "factory" and . != "factory:available"))
    + ["factory", $owner, $stage] | unique' <<< "$labels")"
  gh api --method PUT "repos/${GITHUB_REPOSITORY}/issues/${number}/labels" \
    --input - <<< "{\"labels\":${target}}" >/dev/null
}

current_stage() {
  local number="$1" fallback="$2" labels stage
  labels="$(gh api "repos/${GITHUB_REPOSITORY}/issues/${number}/labels?per_page=100" --jq '[.[].name]')"
  stage="$(jq -r --arg stage_re "$STAGE_RE" '[.[] | select(test($stage_re))][0] // empty' <<< "$labels")"
  if [[ -n "$stage" ]]; then printf '%s\n' "$stage"; else printf '%s\n' "$fallback"; fi
}

current_owner_is_self() {
  local number="$1" labels
  labels="$(gh api "repos/${GITHUB_REPOSITORY}/issues/${number}/labels?per_page=100" --jq '[.[].name]')"
  jq -e --arg owner "$OWNER" 'index($owner) != null' >/dev/null <<< "$labels"
}

release_target() {
  local number="$1" fallback_stage="$2" reason="$3" target_kind="${4:-target}"
  local stage epoch marker generation="" bounded=0
  case "$reason" in
    no-persisted-change-handoff|repair-no-persisted-change-handoff) bounded=1 ;;
    transient-model-interruption|review-agent-failed|repair-agent-failed|controller-assignment-read-failed|semantic-review-head-read-failed|missing-semantic-verdict|semantic-review-recovery-failed|conflicting-semantic-verdict|authoritative-diff-read-failed|fork-repair-execution-failed|fork-repair-result-invalid|fork-dispatch-failed|semantic-review-head-changed)
      [[ "$target_kind" != pr ]] || bounded=1
      ;;
  esac
  case "${target_kind}:${reason}" in
    pr:repair-no-change-ready-handoff|pr:repair-no-persisted-change-handoff)
      stage="$fallback_stage"
      ;;
    *)
      if [[ "$fallback_stage" == 'factory:blocked' ]]; then
        # A gate denial (deny decision) is not a stage-preservation case: the
        # caller truthfully downgraded the PR to factory:blocked so it does
        # not get repeated work. current_stage would preserve the stale live
        # stage label, silently discarding the denial.
        stage="$fallback_stage"
      else
        stage="$(current_stage "$number" "$fallback_stage")"
      fi
      ;;
  esac
  epoch="$(date +%s)"
  if (( bounded )); then
    if [[ "$target_kind" == 'pr' ]]; then
      local prefer_live=0 prefer_expected=0
      [[ "$reason" != controller-assignment-read-failed ]] || prefer_live=1
      [[ "$reason" != semantic-review-head-changed ]] || prefer_expected=1
      if ! generation="$(pr_no_diff_generation_fields "$number" "$stage" "$prefer_live" "$prefer_expected")"; then
        FACTORY_RETAIN_LEASE_ON_EXIT=1
        log "unable to pin no-diff generation to head SHA for pr #${number}; retaining the lease"
        return 1
      fi
    fi
  fi
  marker="<!-- ${FACTORY_MARKER_PREFIX:?}-factory-claim-released-v3:${target_kind}-${number}:${WORKER_ID}:${epoch}:${reason}${generation} -->"
  if (( bounded )); then
    if ! gh issue comment "$number" --body "$marker" >/dev/null 2>&1; then
      FACTORY_RETAIN_LEASE_ON_EXIT=1
      log "unable to persist bounded no-diff marker for ${target_kind} #${number}; retaining the lease"
      return 1
    fi
    # Retry exhaustion is an execution-control concern. Preserve the truthful
    # workflow stage and let the controller suppress re-selection from the
    # durable marker; never rewrite no-diff failures as factory:blocked.
    replace_labels "$number" 'factory:unowned' "$stage"
    if [[ "$reason" != *no-persisted-change-handoff ]]; then
      log "review retry recorded for PR #${number}${generation}; this exact head cools down once its failed claims reach the retry limit"
    fi
  else
    replace_labels "$number" 'factory:unowned' "$stage"
    gh issue comment "$number" --body "$marker" >/dev/null 2>&1 || true
  fi
  log "released ${target_kind} #${number} to factory:unowned at ${stage} (${reason})"
}

release_owned_targets() {
  local reason="$1" number stage
  if [[ -n "${FACTORY_ASSIGNMENT:-}" ]]; then
    # The separate trusted cleanup job holds the original claim UUID. Never
    # discover or release another assignment through a worker-wide label scan.
    log 'deferring general lease release to token-bound trusted cleanup'
    return 0
  fi
  if [[ "${FACTORY_RETAIN_LEASE_ON_EXIT:-0}" == '1' && "$reason" == 'session-end-handoff' ]]; then
    log 'retaining current lease because the bounded no-diff marker could not be persisted'
    return 0
  fi
  while IFS= read -r number; do
    [[ -n "$number" ]] || continue
    stage="$(current_stage "$number" 'factory:building')"
    release_target "$number" "$stage" "$reason" 'issue'
  done < <(gh issue list --state open --limit 300 --label "$OWNER" --json number --jq '.[].number')

  while IFS= read -r number; do
    [[ -n "$number" ]] || continue
    stage="$(current_stage "$number" 'factory:review')"
    release_target "$number" "$stage" "$reason" 'pr'
  done < <(gh pr list --state open --limit 200 --label "$OWNER" --json number --jq '.[].number')
}

linked_issue_from_branch() {
  sed -nE 's#^factory/[0-9]+-([0-9]+)-.*$#\1#p' <<< "$1"
}

# Use the same trusted linkage policy as the controller, including local PRs.
# The policy is staged from main before switching to the assigned branch.
linked_issue_from_pr() {
  local pr_json
  pr_json="$(gh pr view "$1" --json headRefName,body,title)" || return 3
  printf '%s' "$pr_json" | python3 -c '
import json, sys
from pathlib import Path
sys.path.insert(0, str(Path(sys.argv[1]).parent))
from factory_work_policy import linked_issue_from_pr
issue = linked_issue_from_pr(json.load(sys.stdin))
print(issue if issue is not None else "")
' "$TRUSTED_REVIEW_CONTROLLER"
}

issue_has_open_factory_pr() {
  local issue="$1"
  gh pr list --state open --limit 300 --json headRefName,body | jq -e --arg issue "$issue" '
    any(.[];
      (.headRefName | test("^factory/(work-checkpoints/issue-|[0-9]+-)?" + $issue + "([-/]|$)"))
      or (.headRefName | test("^issue[-/]" + $issue + "([-/]|$)"))
      or ((.body // "") | test("(?im)(closes|fixes|resolves|implements|addresses|refs?|part of)[[:space:]]*:?[[:space:]]+#" + $issue + "([^0-9]|$)"))
    )' >/dev/null
}

release_pr_and_issue() {
  local pr="$1" branch="$2" stage="$3" reason="$4" issue state
  release_target "$pr" "$stage" "$reason" 'pr'
  issue="$(linked_issue_from_pr "$pr")" || return 3
  if [[ -n "$issue" ]]; then
    state="$(gh issue view "$issue" --json state --jq .state 2>/dev/null || true)"
    if [[ "$state" == 'OPEN' ]] && current_owner_is_self "$issue"; then
      release_target "$issue" "$stage" "$reason" 'issue'
    fi
  fi
}

ensure_owner_label() {
  if ! gh api "repos/${GITHUB_REPOSITORY}/labels/factory%3A${WORKER}" >/dev/null 2>&1; then
    gh api --method POST "repos/${GITHUB_REPOSITORY}/labels" \
      -f name="$OWNER" \
      -f color='5319e7' \
      -f description="Owned by fixed-model Factory ${WORKER}: ${DISPLAY}" >/dev/null
    log "created ${OWNER}"
  fi
}

choose_existing_pr() {
  gh pr list --state open --limit 200 --json number,labels,updatedAt | jq -r \
    --arg owner "$OWNER" '
      map(select(([.labels[].name] | index($owner)) != null))
      | sort_by(.updatedAt)
      | .[].number'
}

choose_unowned_pr() {
  gh pr list --state open --limit 200 --label 'factory:unowned' --json number,isDraft,updatedAt | jq -r '
    map(select(.isDraft == false)) | sort_by(.updatedAt) | .[].number'
}

choose_issue() {
  local labels=("$@") candidate
  local args=(issue list --state open --limit 300 --json number,labels,createdAt)
  local label
  for label in "${labels[@]}"; do args+=(--label "$label"); done
  while IFS= read -r candidate; do
    [[ -n "$candidate" ]] || continue
    issue_has_open_factory_pr "$candidate" && continue
    printf '%s\n' "$candidate"
  done < <(gh "${args[@]}" | jq -r --arg owner_re "$OWNER_RE" --argjson reserved "$(python3 "$(dirname "${BASH_SOURCE[0]}")/factory_adopter.py" reserved-issues 2>/dev/null || python3 .github/scripts/factory_adopter.py reserved-issues)" '
    map(select(.number as $n | $reserved | index($n) | not))
    | map(select((([.labels[].name | select(test($owner_re) and . != "factory:unowned")] | length) == 0)))
    | sort_by(.createdAt) | reverse | .[].number')
}

choose_backlog_zero_child() {
  gh api --paginate "repos/${GITHUB_REPOSITORY}/issues/679/sub_issues?per_page=100" 2>/dev/null \
    | jq -s -r --arg owner_re "$OWNER_RE" '
      add
      | map(select(.state == "open"))
      | map(select((([.labels[].name | select(test($owner_re) and . != "factory:unowned")] | length) == 0)))
      | sort_by(.number)
      | .[].number' || true
}

claim_issue() {
  local number="$1" labels target epoch marker
  issue_has_open_factory_pr "$number" && return 1
  labels="$(gh api "repos/${GITHUB_REPOSITORY}/issues/${number}/labels?per_page=100" --jq '[.[].name]')"
  if jq -e --arg owner_re "$OWNER_RE" \
    '[.[] | select(test($owner_re) and . != "factory:unowned")] | length > 0' \
    >/dev/null <<< "$labels"; then
    return 1
  fi
  target="$(jq -c --arg owner "$OWNER" --arg owner_re "$OWNER_RE" --arg stage_re "$STAGE_RE" '
    map(select((test($owner_re)|not) and (test($stage_re)|not) and . != "factory" and . != "factory:available"))
    + ["factory", $owner, "factory:building"] | unique' <<< "$labels")"
  gh api --method PUT "repos/${GITHUB_REPOSITORY}/issues/${number}/labels" \
    --input - <<< "{\"labels\":${target}}" >/dev/null
  epoch="$(date +%s)"
  marker="<!-- ${FACTORY_MARKER_PREFIX:?}-factory-implement-claim-v3:issue-${number}:${WORKER_ID}:${epoch}:attempt-1 -->"
  gh issue comment "$number" --body "$marker" >/dev/null 2>&1 || true
}

pr_head_has_formal_approval_no_findings() {
  # 7448: reuse factory_approval.formal_head_approval (no parallel approval parser).
  local number="$1" head="$2"
  python3 - "$number" "$head" <<'PY'
import json, os, subprocess, sys
sys.path.insert(0, '.github/scripts')
import factory_approval
repo = os.environ['GITHUB_REPOSITORY']
pr, head = int(sys.argv[1]), sys.argv[2]
def fetch(path):
    p = subprocess.run(['gh', 'api', f'repos/{repo}/{path.lstrip("/")}'],
                       text=True, capture_output=True, check=False)
    if p.returncode:
        raise RuntimeError(p.stderr.strip())
    return json.loads(p.stdout) if p.stdout.strip() else {}
if not factory_approval.formal_head_approval(repo, pr, head, fetch):
    raise SystemExit(1)
p = subprocess.run(['gh', 'api', '--paginate', '--slurp',
                    f'repos/{repo}/pulls/{pr}/reviews?per_page=100'],
                   text=True, capture_output=True, check=False)
if p.returncode:
    raise SystemExit(2)
pages = json.loads(p.stdout) if p.stdout.strip() else []
rows = []
for page in pages:
    rows.extend(page if isinstance(page, list) else [page])
for review in rows:
    author = ((review.get('user') or {}).get('login') or '')
    if author in {'coderabbitai', 'coderabbitai[bot]'}:
        continue
    if review.get('state') == 'CHANGES_REQUESTED' and review.get('commit_id') == head:
        raise SystemExit(1)
raise SystemExit(0)
PY
}

claim_unowned_pr() {
  local number="$1" labels owner_count head
  labels="$(gh api "repos/${GITHUB_REPOSITORY}/issues/${number}/labels?per_page=100" --jq '[.[].name]')"
  jq -e 'index("factory:unowned") != null' >/dev/null <<< "$labels" || return 1
  owner_count="$(jq -r --arg owner_re "$OWNER_RE" \
    '[.[] | select(test($owner_re) and . != "factory:unowned")] | length' <<< "$labels")"
  [[ "$owner_count" == "0" ]] || return 1
  # 7448: never displace a formal APPROVE with no blocking findings.
  head="$(gh pr view "$number" --json headRefOid --jq .headRefOid 2>/dev/null || true)"
  if [[ -n "$head" ]] && pr_head_has_formal_approval_no_findings "$number" "$head"; then
    log "skip claim: PR #${number} has formal APPROVE with no findings at ${head:0:12}"
    return 1
  fi

  replace_labels "$number" "$OWNER" 'factory:review'
  labels="$(gh api "repos/${GITHUB_REPOSITORY}/issues/${number}/labels?per_page=100" --jq '[.[].name]')"
  jq -e --arg owner "$OWNER" 'index($owner) != null' >/dev/null <<< "$labels" || return 1

  gh issue comment "$number" --body "$(printf '<!-- free-model-factory-owner:%s -->\nFactory %s adopted this unowned PR with fixed model %s via %s.\n' \
    "$WORKER" "$WORKER" "$MODEL" "$SOURCE")" >/dev/null
}

record_pr_provenance() {
  local pr="$1" issue="$2" labels head epoch marker
  if ! labels="$(gh api "repos/${GITHUB_REPOSITORY}/issues/${issue}/labels?per_page=100" --jq '[.[].name]' 2>/dev/null)"; then
    log "unable to read issue #${issue} ownership before PR provenance; refusing handoff" >&2
    return 1
  fi
  if ! jq -e --arg owner "$OWNER" 'index($owner) != null' >/dev/null <<< "$labels"; then
    log "${OWNER} no longer owns issue #${issue}; refusing stale PR provenance" >&2
    return 1
  fi
  head="$(git rev-parse HEAD)"
  epoch="$(date +%s)"
  marker="<!-- ${FACTORY_MARKER_PREFIX:?}-factory-pr-provenance-v1:pr-${pr}:issue-${issue}:${WORKER_ID}:${epoch}:${head} -->"
  if ! gh issue comment "$pr" --body "$marker" >/dev/null 2>&1; then
    log "unable to persist provenance for PR #${pr}; refusing handoff" >&2
    return 1
  fi
}
