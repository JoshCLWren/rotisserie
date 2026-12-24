#!/usr/bin/env bash
# Trusted review/checkpoint staging — split from free-model-factory-worker.sh (sourced by the entry loader; do not run directly).
# New functions for this area belong in a new file in this directory.


# A PR branch may predate the Kilo integration entirely. Stage the backend
# runner from trusted main before any checkout so cross-worker takeover never
# executes a missing or stale branch copy, mirroring the trusted guard model.
# Stage on every lane: same-run failover can move another provider's run into Kilo.
# Semantic state transitions are more privileged than the reviewed branch.
# Copy the controller and its pure policy module from trusted main before any
# checkout_target switch so a stale or contaminated PR cannot replace the
# authority code that interprets its model verdict.
stage_trusted_review_controller() {
  # Stage once from trusted main; later contribution calls run on the target branch.
  [[ -z "${TRUSTED_REVIEW_CONTROLLER:-}" ]] || return 0
  local trusted_dir
  trusted_dir="$(mktemp -d /tmp/factory-review-controller.XXXXXX)"
  cp .github/scripts/factory-review-controller.py "$trusted_dir/factory-review-controller.py"
  cp .github/scripts/factory_adopter.py .github/scripts/factory_merge_authority.py "$trusted_dir/"
  cp .github/scripts/factory_review_policy.py .github/scripts/factory_model_trailer.py "$trusted_dir/"
  cp .github/scripts/factory_issue_acceptance.py .github/scripts/factory_acceptance_criteria.py .github/scripts/factory_issue_references.py .github/scripts/factory_owner_provenance.py .github/scripts/factory_acceptance_escalation.py .github/scripts/factory_crash.py "$trusted_dir/"
  cp .github/scripts/factory_implementation_delivery.py "$trusted_dir/factory_implementation_delivery.py"
  cp .github/scripts/factory_post_merge_closure.py .github/scripts/factory_post_merge_closure_policy.py .github/scripts/factory_post_merge_closure_github.py .github/scripts/factory_merge_linkage.py .github/scripts/factory_issue_references.py .github/scripts/factory_owner_provenance.py .github/scripts/factory_review_exclusion.py .github/scripts/factory_review_findings.py .github/scripts/factory_review_blockers.py .github/scripts/factory_review_line_gate.py .github/scripts/factory_review_controller_checks.py .github/scripts/factory_quick_checks.py .github/scripts/factory_review_lease.py .github/scripts/factory_self_review_allowance.py .github/scripts/factory_gh_budget.py .github/scripts/factory_outside_approval.py .github/scripts/factory_semantic_carry.py .github/scripts/factory_semantic_carry_rules.py .github/scripts/factory_strict_pagination.py .github/scripts/factory_outside_verdict.py .github/scripts/factory_duplicate_context.py .github/scripts/factory_migration_versions.py .github/scripts/factory_migration_families.py .github/scripts/factory_partial_coverage.py .github/scripts/factory_partial_dispatch.py .github/scripts/factory_partial_reconciliation.py .github/scripts/factory_self_heal.py .github/scripts/factory_self_heal_rules.py .github/scripts/factory_verification_contract.py .github/scripts/factory_verification_evidence.py "$trusted_dir/"
  cp .github/scripts/factory_main_health.py "$trusted_dir/factory_main_health.py" && cp .github/scripts/factory_main_health_policy.py "$trusted_dir/factory_main_health_policy.py" && cp .github/scripts/factory_merge_guard.py "$trusted_dir/factory_merge_guard.py" && cp .github/scripts/factory_deploy_dispatch.py "$trusted_dir/factory_deploy_dispatch.py" && cp .github/scripts/factory_approval.py "$trusted_dir/factory_approval.py" && cp .github/scripts/factory_approval_policy.py "$trusted_dir/factory_approval_policy.py" && cp .github/scripts/factory_approval_evidence.py "$trusted_dir/factory_approval_evidence.py" && cp .github/scripts/factory_review_history.py "$trusted_dir/factory_review_history.py" && cp .github/scripts/factory_merge_independence.py "$trusted_dir/factory_merge_independence.py"
  # Bind model provenance to a trusted main checkout snapshot, not PR data.
  cp .github/scripts/factory_worker_slots.py "$trusted_dir/factory_worker_slots.py"
  cp .github/scripts/factory_provider_registry.py "$trusted_dir/factory_provider_registry.py"
  cp .github/scripts/factory_work_policy.py .github/scripts/factory_work_policy_assignment.py .github/scripts/factory_work_policy_backlog.py .github/scripts/factory_work_policy_base.py .github/scripts/factory_work_policy_candidates.py .github/scripts/factory_issue_intake_guard.py .github/scripts/factory_issue_pr_guard.py .github/scripts/factory_work_policy_priority.py .github/scripts/factory_work_policy_wip.py .github/scripts/factory_incident.py .github/scripts/factory_capacity_policy.py .github/scripts/factory_partial_reconciliation.py .github/scripts/factory_verification_contract.py .github/scripts/factory_verification_evidence.py "$trusted_dir/"
  cp .github/scripts/factory_settings.py "$trusted_dir/factory_settings.py"
  cp .github/scripts/factory_fork_control.py .github/scripts/factory_model_redline.py .github/scripts/factory_model_boost.py "$trusted_dir/"
  # factory-fork-worker.sh reads this from the environment.
  export TRUSTED_FORK_CONTROL="$trusted_dir/factory_fork_control.py"
  # Stage the eligibility policy and its extension from the trusted overlay.
  cp scripts/_rotisserie_native.abi3.so "$trusted_dir/"
  cp scripts/factory_eligibility.py "$trusted_dir/factory_eligibility.py"
  chmod +x "$trusted_dir/factory-review-controller.py"
  TRUSTED_REVIEW_CONTROLLER="$trusted_dir/factory-review-controller.py"
  export TRUSTED_REVIEW_CONTROLLER
}

# Pin the checkpoint writer to trusted main before loading arbitrary PR code.
# The model may edit repository scripts but cannot replace this running helper.
stage_trusted_checkpoint_helper() {
  TRUSTED_WORK_CHECKPOINT="$(mktemp "${RUNNER_TEMP:-/tmp}/factory-work-checkpoint.XXXXXXXX")"
  cp .github/scripts/factory-work-checkpoint.sh "$TRUSTED_WORK_CHECKPOINT" && cp .github/scripts/factory_crash_trap.sh "$(dirname "$TRUSTED_WORK_CHECKPOINT")/"
  chmod +x "$TRUSTED_WORK_CHECKPOINT"
  TRUSTED_CHECKPOINT_HANDOFF="$(mktemp -d "${RUNNER_TEMP:-/tmp}/factory-checkpoint-handoff.XXXXXXXX")/factory_checkpoint_handoff.py"
  cp .github/scripts/factory_checkpoint_handoff.py .github/scripts/factory_adopter.py .github/scripts/factory_crash.py .github/scripts/factory_issue_pr_guard.py .github/scripts/factory_lease_first.py "$(dirname "$TRUSTED_CHECKPOINT_HANDOFF")/"
  export TRUSTED_CHECKPOINT_HANDOFF
}
