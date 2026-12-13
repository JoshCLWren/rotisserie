"""Regression coverage for factory assignment-writer serialization.

Incident #2727 proved that independent workflow concurrency groups let two
controllers observe the same worker as idle and lease unrelated targets to it.
Every workflow with assignment authority must therefore share one repository-
wide serialization group.
"""

from pathlib import Path

from tests.workflow_files import adopter_view, read_only, resolved_group


REPO_ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = REPO_ROOT.parent / ".github" / "workflows"
ASSIGNMENT_GROUP = "fixed-model-factory-dispatch"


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


def test_all_factory_assignment_writers_share_one_concurrency_group() -> None:
    """No assignment-capable workflow may mutate leases outside the shared lock."""
    writers = {
        "fixed-model-factory-dispatch.yml": 'python3 "$controller" assign --worker "$worker"',
    }

    for filename, assignment_marker in writers.items():
        text = (WORKFLOWS / filename).read_text(encoding="utf-8")
        assert assignment_marker in text, f"{filename} no longer matches its assignment marker"
        assert ASSIGNMENT_GROUP in text, (
            f"{filename} can assign factory work without the shared serialization group"
        )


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


def test_all_shared_assignment_workflows_preserve_pending_reconciliation() -> None:
    """All writers must opt into FIFO queuing; a single-mode entrant evicts waiters."""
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
        # The shared assignment group must not be used at workflow ingress level; it is only allowed in the job section.
        assert ingress != ASSIGNMENT_GROUP, filename
        assert resolved_group(writer, {}) == ASSIGNMENT_GROUP, filename
        assert _job_queue(workflow) == "max", filename
        assert _job_cancel(workflow) is False, filename


def _dispatch_group(**inputs: str) -> str:
    workflow = _load_workflow("fixed-model-factory-dispatch.yml")
    group = str(workflow["jobs"]["dispatch"]["concurrency"]["group"])
    return resolved_group(group, inputs)


def test_roster_provider_and_force_slot_dispatches_share_the_global_lock() -> None:
    """Anything that picks workers from the pool stays serialized with every writer."""
    assert _dispatch_group() == ASSIGNMENT_GROUP
    assert _dispatch_group(provider="openai", model="auto") == ASSIGNMENT_GROUP
    assert _dispatch_group(provider="openai", target="issue:5") == ASSIGNMENT_GROUP


def test_roster_completion_dispatches_share_the_single_slot_ingress() -> None:
    """Duplicate completion signals coalesce at the dispatcher ingress.

    Roster dispatches carry no target/provider/measure, so every completion
    signal -- whatever its source_run_id -- resolves to the same single-slot
    ingress group with no cancellation of the running pass. This existing
    coalescing is what the deleted bridge relied on downstream; the entry
    signal now reaches it directly.
    """
    workflow = _load_workflow("fixed-model-factory-dispatch.yml")
    ingress = workflow["concurrency"]
    group = str(ingress["group"])
    first = resolved_group(group, {"mode": "roster", "source_run_id": "111"})
    second = resolved_group(group, {"mode": "roster", "source_run_id": "222"})
    scheduled = resolved_group(group, {})
    assert first == second == scheduled == "fixed-model-factory-dispatch-ingress"
    assert ingress["queue"] == "single"
    assert ingress["cancel-in-progress"] is False


def test_plain_targeted_dispatches_queue_per_target_not_globally() -> None:
    """Independent targets run in parallel; the same target still serializes."""
    first = _dispatch_group(target="issue:5")
    assert first != ASSIGNMENT_GROUP
    assert first == _dispatch_group(target="issue:5", action="advance")
    assert first != _dispatch_group(target="issue:6")
    assert first != _dispatch_group(target="pr:5")
