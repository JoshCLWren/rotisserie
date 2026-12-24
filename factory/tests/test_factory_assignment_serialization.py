"""Lane groups coalesce duplicates; the store claim batch is the real mutex.

Incident #2727 proved that independent workflow concurrency groups let two
controllers observe the same worker as idle and lease unrelated targets to it.
That made one repository-wide job lock the safety mechanism. The store claim
batch replaced it: every claim is one guarded transaction (worker, target,
provider reservation and event, with budget/WIP checks in-statement), proven
by the multi-process races in ``test_turso_concurrency`` (one worker raced by
independent targets admits exactly one claim) and ``test_store_slot_leases``
(eight clients racing one slot yield exactly one holder). Job-level groups now
only coalesce duplicate runs within a lane; roster, schedule and smoke passes
are run-unique so their read phases overlap and only claims serialize.
"""

from pathlib import Path

from tests.roster_dispatch_source import roster_dispatch_source
from tests.workflow_files import adopter_view, read_only, resolved_group

REPO_ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = REPO_ROOT.parent / ".github" / "workflows"
OLD_GLOBAL_GROUP = "fixed-model-factory-dispatch"


def _load_workflow(filename: str) -> dict:
    """Parse a workflow file with a real YAML parser.

    The workflow surface is intentionally flat: every assignment writer carries
    exactly one workflow-level ``concurrency`` block and one ``jobs:`` mapping.
    Parsing with a YAML parser instead of string splitting keeps the test robust
    against indentation changes, extra concurrency blocks, and reordered keys.
    """
    import yaml

    return yaml.safe_load(adopter_view(filename))


def _ingress_group(workflow: dict) -> str:
    """Return the workflow-level concurrency group expression, or ""."""
    concurrency = workflow.get("concurrency") or {}
    return str(concurrency.get("group", ""))


def _ingress_queue(workflow: dict) -> str:
    """Return the workflow-level concurrency queue mode, or ""."""
    concurrency = workflow.get("concurrency") or {}
    return str(concurrency.get("queue", ""))


def _ingress_cancel(workflow: dict) -> bool:
    """Return the workflow-level cancel-in-progress flag, defaulting True."""
    concurrency = workflow.get("concurrency") or {}
    return bool(concurrency.get("cancel-in-progress", True))


def _writer_jobs(workflow: dict) -> list[dict]:
    """Jobs that can write; a job granted only read scopes holds no lease."""
    return [job for job in (workflow.get("jobs") or {}).values() if not read_only(job)]


def _job_group(workflow: dict) -> str:
    """Return the first writing job's concurrency group expression, or ""."""
    for job in _writer_jobs(workflow):
        concurrency = job.get("concurrency") or {}
        return str(concurrency.get("group", ""))
    return ""


def _job_queue(workflow: dict) -> str:
    """Return the first writing job's concurrency queue mode, or ""."""
    for job in _writer_jobs(workflow):
        concurrency = job.get("concurrency") or {}
        return str(concurrency.get("queue", ""))
    return ""


def _job_cancel(workflow: dict) -> bool:
    """Return the first writing job's cancel-in-progress flag, defaulting True."""
    for job in _writer_jobs(workflow):
        concurrency = job.get("concurrency") or {}
        return bool(concurrency.get("cancel-in-progress", True))
    return True


def test_all_factory_assignment_writers_carry_a_lane_group() -> None:
    """Assignment authority stays inside a queueing lane, never the old global lock."""
    writers = {
        "fixed-model-factory-dispatch.yml": 'python3 "$controller" assign --worker "$worker"',
        "factory-migration-lane-release.yml": "factory_migration_lane.py reconcile",
        "free-model-factory-dispatch.yml": "gh workflow run fixed-model-factory-dispatch.yml",
    }

    for filename, marker in writers.items():
        text = (
            roster_dispatch_source()
            if filename == "fixed-model-factory-dispatch.yml"
            else (WORKFLOWS / filename).read_text(encoding="utf-8")
        )
        assert marker in text, f"{filename} no longer matches its writer marker"


def test_completion_signal_has_no_assignment_authority_or_writer_lock() -> None:
    """Signals cannot revive the incident's second assignment authority."""
    entry_text = adopter_view("free-model-factory-entry.yml")
    signal_text = entry_text.split("  signal_completion:", 1)[1].split(
        "  persist_outcome:", 1
    )[0]
    assert " assign --worker " not in signal_text
    assert " release --worker " not in signal_text
    signal_job = _load_workflow("free-model-factory-entry.yml")["jobs"]["signal_completion"]
    assert "concurrency" not in signal_job
    assert not (WORKFLOWS / "fixed-model-factory-capacity-refill.yml").exists()


def test_all_assignment_workflows_preserve_pending_lanes() -> None:
    """All writers FIFO-queue within their lane; a job group is never the old global one."""
    # Regression: migration-lane release runs were cancelled repeatedly while
    # dispatcher and completion work arrived in the same shared group.
    writers = (
        "fixed-model-factory-dispatch.yml",
        "factory-migration-lane-release.yml",
        "free-model-factory-dispatch.yml",
    )
    for filename in writers:
        workflow = _load_workflow(filename)
        ingress = _ingress_group(workflow)
        writer = _job_group(workflow)
        assert _ingress_queue(workflow) == "single", filename
        assert _ingress_cancel(workflow) is False, filename
        # A lane group must not double as the workflow ingress group.
        assert ingress != writer, filename
        assert resolved_group(writer, {}) != OLD_GLOBAL_GROUP, filename
        assert _job_queue(workflow) == "max", filename
        assert _job_cancel(workflow) is False, filename


def _dispatch_group(github: dict[str, str] | None = None, **inputs: str) -> str:
    workflow = _load_workflow("fixed-model-factory-dispatch.yml")
    group = str(workflow["jobs"]["dispatch"]["concurrency"]["group"])
    return resolved_group(group, inputs, github=github)


def test_migration_lane_release_uses_its_own_lane_not_the_dispatch_group() -> None:
    workflow = _load_workflow("factory-migration-lane-release.yml")
    assert resolved_group(_job_group(workflow), {}) == "factory-migration-lane-release"


def test_roster_dispatches_queue_per_target_not_globally() -> None:
    """Roster dispatches coalesce per target so disjoint targets overlap (issue #519).

    The dispatch group expression keys on target first, so a roster-mode
    dispatch with a target queues in the same per-target lane as a plain
    targeted dispatch: same target serializes; different targets are
    independent groups. A plain roster/smoke pass with no target/provider
    keeps a run-unique lane so read phases overlap; store batch claims remain
    the real mutex.
    """
    first = _dispatch_group({"run_id": "111"}, mode="roster", target="issue:5")
    second = _dispatch_group({"run_id": "222"}, mode="roster", target="issue:5")
    assert first == second == "fixed-model-factory-dispatch-target-issue:5"
    # Plain targeted dispatches use the same per-target lane (must not weaken).
    assert _dispatch_group(target="issue:5") == first
    assert _dispatch_group(target="issue:5") != _dispatch_group(target="issue:6")
    assert _dispatch_group({"run_id": "111"}, mode="roster", target="issue:6") != first
    # The adopter caller keys its ingress lane by action; this reusable job
    # group does not, so another action on the same target shares the lane.
    assert _dispatch_group({"run_id": "111"}, mode="roster", target="issue:5", action="review") == first
    # Plain roster/smoke passes with no target still get a run-unique lane
    # (no target to key on) so their read phases overlap; only store claims
    # serialize them.
    run_unique = _dispatch_group({"run_id": "111"}, mode="roster")
    assert run_unique.startswith("fixed-model-factory-dispatch-run-")
    assert run_unique != _dispatch_group({"run_id": "222"}, mode="roster")
    assert _dispatch_group({"run_id": "111"}, mode="smoke") == run_unique


def test_provider_and_force_slot_dispatches_queue_per_provider() -> None:
    """Provider runs (force-slot/roster included) coalesce per provider/model (issue #519)."""
    group = _dispatch_group(provider="openai", model="auto")
    assert group == "fixed-model-factory-dispatch-provider-openai-auto"
    # Same provider/model serializes with itself, including roster-mode runs.
    assert group == _dispatch_group(provider="openai", target="issue:5")
    assert group == _dispatch_group({"run_id": "111"}, mode="roster", provider="openai", model="auto")
    assert group == _dispatch_group({"run_id": "222"}, mode="roster", provider="openai", model="auto", force_slot="true")
    # Different providers/models resolve to different concurrency groups.
    assert group != _dispatch_group(provider="nvidia", model="auto")
    assert group != _dispatch_group({"run_id": "111"}, mode="roster", provider="nvidia", model="auto")
    # A plain roster pass (no provider/target) is not the provider lane.
    assert group != _dispatch_group({"run_id": "111"}, mode="roster")
    assert group != OLD_GLOBAL_GROUP


def test_worker_and_completion_dispatches_queue_per_lane() -> None:
    assert _dispatch_group(worker="6") == _dispatch_group(worker="6")
    assert _dispatch_group(worker="6") != _dispatch_group(worker="7")
    completion = _dispatch_group(source_run_id="9001")
    assert completion == _dispatch_group(source_run_id="9001")
    assert completion != _dispatch_group(source_run_id="9002")
    assert completion != _dispatch_group({"run_id": "111"}, mode="roster")


def test_roster_completion_signals_reach_the_entry_without_cancelling_a_pass() -> None:
    """Duplicate completion signals reach the entry caller, not a shared ingress.

    The deleted bridge handed completion signals to the dispatcher through one
    `queue: single` ingress group. They now arrive per completion source, so a
    burst of signals starts no bridge and cancels no running pass; the roster
    chain restarts only when no completion source is already pending (pinned in
    `test_factory_roster_successor_lock`). Nothing is cancelled into a race,
    because the store claim batch is the only serialized admission decision.
    """
    workflow = _load_workflow("fixed-model-factory-dispatch.yml")
    ingress = workflow["concurrency"]
    group = str(ingress["group"])
    first = resolved_group(group, {"mode": "roster", "source_run_id": "111"})
    second = resolved_group(group, {"mode": "roster", "source_run_id": "222"})
    scheduled = resolved_group(group, {"mode": "roster"}, github={"run_id": "333"})
    assert first == "factory-completion-111"
    assert first != second
    assert second != scheduled
    assert scheduled == "factory-dispatch-run-333"
    assert ingress["queue"] == "single"
    assert ingress["cancel-in-progress"] is False


def test_plain_targeted_dispatches_queue_per_target_not_globally() -> None:
    """Independent targets run in parallel; the same target still serializes."""
    first = _dispatch_group(target="issue:5")
    assert first != OLD_GLOBAL_GROUP
    assert first == _dispatch_group(target="issue:5", action="advance")
    assert first != _dispatch_group(target="issue:6")
    assert first != _dispatch_group(target="pr:5")
