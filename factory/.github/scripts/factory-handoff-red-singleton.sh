#!/usr/bin/env bash
# A singleton's real integrated CI failure belongs on the repair queue, not
# another identical preview. Use the already tested merge commit as ordinary
# maintenance of the same PR. The caller holds the serialized main claim.
factory_handoff_red_singleton() {
  local pr="$1" head="$2" base="$3" results="$4"
  local preview metadata branch remote_head claim
  [[ "${MAIN_STATE:-}" == green ]] || return 1
  preview="$(jq -er '.[] | select(.prefix_len == 1 and .state == "red" and .repairable_red == true) | .sha | select(test("^[0-9a-f]{40}$"))' "$results")" || return 1
  [[ "$preview" =~ ^[0-9a-f]{40}$ ]] || return 1
  # Only the real singleton merge of the original PR into this exact main.
  [[ "$(git show -s --format=%P "$preview")" == "$base $head" ]] || return 1
  check_ready_candidate "$pr" "$head" || return 1
  recheck_holds_before_merge "$pr" || return 1
  factory_reconcile_auto_merge "$pr" "$head" || return 1
  metadata="$(gh api "repos/${GITHUB_REPOSITORY}/pulls/${pr}")" || return 1
  branch="$(jq -er --arg repo "$GITHUB_REPOSITORY" --arg head "$head" '
      select(.state == "open" and .draft == false and .head.sha == $head
        and .head.repo.full_name == $repo and .base.repo.full_name == $repo
        and .base.ref == "main" and .head.ref != "main")
      | .head.ref | select(type == "string" and length > 0)' <<< "$metadata")" || return 1
  git check-ref-format "refs/heads/$branch" || return 1
  remote_head="$(git ls-remote --heads origin "refs/heads/$branch")" || return 1
  [[ "$remote_head" == "$head"$'\t'"refs/heads/$branch" ]] || return 1
  claim="$(python3 "$batch_script" step --repo "$GITHUB_REPOSITORY" \
    --claim-sha "$base" --expected-main "$base" --pr "$pr")" || return 1
  [[ "$(jq -r '.allow // false' <<< "$claim")" == true ]] || return 1
  # Checkout has the workflow token: no new Actions run is required to learn
  # this failure. A normal nonforce push cannot overwrite divergent work.
  git push origin "$preview:refs/heads/$branch" || return 1
  echo "PR #${pr} now points at failed singleton preview ${preview}; repair its real CI failure"
}
