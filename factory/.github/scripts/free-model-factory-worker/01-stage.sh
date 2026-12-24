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
  # Bundle contents derive from the canonical staging manifest.
  source .github/scripts/factory-stage-trusted.sh
  stage_trusted_bundle "$trusted_dir" review delivery work fork
  # factory-fork-worker.sh reads this from the environment.
  export TRUSTED_FORK_CONTROL="$trusted_dir/factory_fork_control.py"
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
