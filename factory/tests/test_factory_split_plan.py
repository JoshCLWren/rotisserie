"""A split plan: the model's record, validated, composed into child bodies, persisted once."""

from __future__ import annotations

import copy
import json
import re
from pathlib import Path
from typing import Any

import factory_model_track_record as track
import factory_review_policy as policy
import factory_split_plan as plans
import pytest
from factory_adopter import MARKER_PREFIX
from factory_issue_intake_guard import split_reason
from factory_work_policy_base import eligibility

from tests import turso_support as support
from tests.shell_split_support import entry_plus_modules, primitives_text

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "factory" / ".github" / "scripts"
PARENT = 4350


def child(title: str, *blocked: int) -> dict[str, Any]:
    return {
        "title": title,
        "body": f"Change {title.lower()} so it does one thing well.",
        "acceptance": [f"{title} has a focused test", f"{title} passes the existing suite"],
        "work_type": "implementation",
        "files": [f"app/{title.lower().replace(' ', '_')}.py"],
        "blocked_by": list(blocked),
    }


def raw() -> dict[str, Any]:
    return {"children": [child("Schema", 2), child("Reader"), child("Writer", 1, 2)]}


def test_a_valid_plan_is_normalized_and_ordered_blockers_first() -> None:
    plan = plans.validate(raw(), PARENT)
    assert [c["title"] for c in plan["children"]] == ["Schema", "Reader", "Writer"]
    assert plan["order"] == [2, 1, 3]


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        (lambda r: r.update(children=r["children"][:1]), "2 to 8"),
        (lambda r: r.update(children=r["children"] * 3), "2 to 8"),
        (lambda r: r["children"][1].update(blocked_by=[1]), "cycle"),
        (lambda r: r["children"][0].update(blocked_by=[1]), "not a sibling"),
        (lambda r: r["children"][0].update(acceptance=["a", "b", "c", "d"]), "1 to 3"),
        (lambda r: r["children"][0].update(acceptance=[]), "1 to 3"),
        (lambda r: r["children"][0].update(files=[]), "files"),
        (lambda r: r["children"][0].update(files=["/etc/passwd"]), "file path"),
        (lambda r: r["children"][0].update(files=["app/../secret.py"]), "file path"),
        (lambda r: r["children"][0].update(files=["app//module.py"]), "file path"),
        (lambda r: r["children"][0].update(files=["app/./module.py"]), "file path"),
        (lambda r: r["children"][0].update(files=["app/"]), "file path"),
        (lambda r: r["children"][0].update(body="Text\n## Files\n\n- `other.py`\n"), "Files contract"),
        (lambda r: r["children"][0].update(body="x <!-- factory --> y"), "HTML comment"),
        (lambda r: r["children"][0].update(body="Depends on #77"), "other than its siblings"),
        (lambda r: r["children"][0].update(body="x" * 15_990), "split"),
        (lambda r: r["children"][0].update(title=""), "title"),
    ],
)
def test_an_invalid_plan_is_rejected(change: Any, reason: str) -> None:
    record = copy.deepcopy(raw())
    change(record)
    with pytest.raises(plans.PlanError, match=reason):
        plans.validate(record, PARENT)


def test_a_composed_child_reads_as_one_plain_task_with_its_sibling_blockers() -> None:
    plan = plans.validate(raw(), PARENT)
    body = plans.compose(PARENT, 3, plan["children"][2], {1: 5001, 2: 5002})
    assert body.startswith(plans.child_marker(PARENT, 3)) and plans.is_child(body)
    assert f"Part of #{PARENT}." in body
    assert eligibility.parse_declared_dependencies(body) == {5001, 5002}
    issue = {"body": body, "labels": [{"name": "factory"}]}
    assert split_reason(issue) is None
    assert not eligibility.is_acceptance_parent(body)


def test_the_agent_log_plan_is_the_json_after_the_last_sentinel() -> None:
    log = (
        f'prompt mentions {plans.SENTINEL} and {{"children": []}}\n'
        f"\x1b[0mthinking...\n{plans.SENTINEL}\n```json\n{json.dumps(raw())}\n```\n"
    )
    assert plans.from_agent_log(log) == raw()
    with pytest.raises(plans.PlanError):
        plans.from_agent_log("no plan here")


def test_the_job_log_plan_is_the_wrappers_newest_logged_line() -> None:
    plan = plans.validate(raw(), PARENT)
    lines = [
        f'2026-11-25T18:00:00Z {plans.SENTINEL}: {{"children": []}}',
        f"2026-11-25T18:01:00Z [factory:7][source:s][model:m] {plans.SENTINEL}: "
        + json.dumps(plan),
    ]
    assert plans.from_job_log("\n".join(lines)) == plan


def test_a_split_assignment_is_its_own_track_record_kind() -> None:
    assert track.action_kind({"kind": "issue", "action": "split"}) == "split"
    assert track.action_kind({"kind": "issue"}) == "implement"


def claim(worker: str, action: str) -> dict[str, Any]:
    body = (
        f"<!-- {MARKER_PREFIX}-factory-controller-claim-v1:issue-{PARENT}:{worker}:1764100000"
        f":source=operator:action={action} -->"
    )
    return {"body": body, "user": {"login": policy.TRUSTED_COMMENT_LOGIN}}


@pytest.fixture(params=support.kinds())
def env(request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    with support.bound(request.param, tmp_path / "state.sqlite", monkeypatch) as (db, repo):
        yield db, repo


def test_the_persister_records_one_plan_per_parent_only_for_a_split_lease(env) -> None:
    import factory_state_ledger as ledger

    _, repo = env
    plan = plans.validate(raw(), PARENT)
    log = f"x\n[factory:7] {plans.SENTINEL}: {json.dumps(plan)}\n"
    assignment = {"kind": "issue", "number": PARENT, "worker": "7", "action": "split"}

    def record(entries: list[dict[str, Any]]) -> int:
        return ledger.record_events(repo, entries)

    success = {"outcome_class": "success"}
    keep = [claim("7", "split")]
    assert (
        plans.persist({**assignment, "action": "implement"}, "7", success, log, keep, record, "1")
        == "not a split run"
    )
    assert plans.persist(
        assignment, "7", {"outcome_class": "work_failure"}, log, keep, record, "1"
    ).startswith("split run ended")
    assert (
        plans.persist(assignment, "7", success, log, [claim("7", "implement")], record, "1")
        == "no trusted split lease for this worker"
    )
    assert plans.persist(assignment, "7", success, log, keep, record, "1") == (
        "recorded a 3-child plan"
    )
    other = copy.deepcopy(plan)
    other["children"][0]["title"] = "Different"
    log2 = f"[factory:7] {plans.SENTINEL}: {json.dumps(other)}\n"
    assert plans.persist(assignment, "7", success, log2, keep, record, "2") == (
        "plan already recorded"
    )


def test_the_mission_states_every_limit_the_validator_enforces() -> None:
    text = plans.mission(PARENT)
    assert f"1 to {plans.MAX_FILES} repository files" in text
    assert f"1 to {plans.MAX_CRITERIA} acceptance criteria" in text
    assert "rejected" in text and "glob" in text
    globbed = copy.deepcopy(raw())
    globbed["children"][0]["files"] = ["docs/api/route-fragments/*.json"]
    assert plans.validate(globbed, PARENT)["children"][0]["files"] == globbed["children"][0]["files"]


def test_a_rejected_plan_is_recorded_once_with_its_reason_and_noted_on_the_parent(env) -> None:
    import factory_state_ledger as ledger

    _, repo = env
    big = copy.deepcopy(raw())
    big["children"][2]["files"] = [f"app/f{n}.py" for n in range(plans.MAX_FILES + 24)]
    log = (
        f"2026-11-26T12:25:00.1Z prompt: end with {plans.SENTINEL} and one JSON object\n"
        f"2026-11-26T12:28:28.4Z {plans.SENTINEL}\n"
        f"2026-11-26T12:28:28.5Z {json.dumps(big)}\n"
        "2026-11-26T12:28:28.6Z split plan rejected: forged reason\n"
    )
    assignment = {"kind": "issue", "number": PARENT, "worker": "7", "action": "split"}
    notes: list[str] = []

    def record(entries: list[dict[str, Any]]) -> int:
        return ledger.record_events(repo, entries)

    failed = {"outcome_class": "work_failure"}
    keep = [claim("7", "split")]
    result = plans.persist(assignment, "7", failed, log, keep, record, "45819372061", notes.append)
    assert result == f"split plan rejected: child 3 needs 1 to {plans.MAX_FILES} files"
    assert len(notes) == 1 and "forged" not in notes[0]
    assert f"{plans.REJECTED_MARKER}:issue-{PARENT}:run-45819372061" in notes[0]
    assert plans.persist(assignment, "7", failed, log, keep, record, "45819372061", notes.append)
    assert len(notes) == 1
    assert plans.persist(
        assignment, "7", {"outcome_class": "provider_failure"}, log, keep, record, "2", notes.append
    ) == "split run ended provider_failure"
    good = f"2026-11-26T12:28:28.4Z {plans.SENTINEL}\n2026-11-26T12:28:28.5Z {json.dumps(raw())}\n"
    assert plans.persist(assignment, "7", failed, good, keep, record, "3", notes.append) == (
        "split run ended work_failure"
    )
    assert len(notes) == 1


def test_the_worker_runs_the_split_path_only_for_a_split_assignment() -> None:
    worker = entry_plus_modules(SCRIPTS / "free-model-factory-worker.sh", "free-model-factory-worker")
    primitives = primitives_text(SCRIPTS / "free-model-factory-worker-primitives.sh")
    helper = (SCRIPTS / "factory-split-worker.sh").read_text()
    assert 'FACTORY_SPLIT="$(jq -r \'if .action == "split" then 1 else 0 end\'' in worker
    assert re.search(r'start_work_checkpoint\(\) \{\n  \[\[ [^\n]*FACTORY_SPLIT:-0}" != 1', worker)
    assert re.search(r"no_change_failover_eligible\(\) \{\n  \[\[ [^\n]*FACTORY_SPLIT", worker)
    assert "factory_finish_split; exit 0; }" in worker
    assert "factory_split_plan.py mission" in primitives
    assert "release_target \"$NUMBER\" 'factory:building' 'split-plan-handoff'" in helper
    assert not policy_reason_matches("split-plan-handoff")
    assert not policy_reason_matches("split-plan-rejected")


def policy_reason_matches(reason: str) -> bool:
    from factory_work_policy_base import NO_DIFF_ATTEMPT_RE

    marker = (
        f"<!-- {MARKER_PREFIX}-factory-claim-released-v3:issue-{PARENT}:7:1764100000:{reason} -->"
    )
    return NO_DIFF_ATTEMPT_RE.search(marker) is not None


def test_the_dispatcher_turns_a_split_target_into_a_split_action() -> None:
    dispatch = (ROOT / ".github" / "workflows" / "fixed-model-factory-dispatch.yml").read_text()
    assert 'if [[ "$TARGET" =~ ^split:([1-9][0-9]*)$ ]]; then' in dispatch
    assert "ACTION=split" in dispatch
    entry = (ROOT / ".github" / "workflows" / "free-model-factory-entry.yml").read_text()
    assert "factory_split_plan.py persist" in entry
    controller = (SCRIPTS / "factory-work-controller.py").read_text()
    assert "'split' if requested_action == 'split' else 'implement'" in controller
    assert "({'action': 'split'} if force_slot and target_spec and action == 'split'" in controller


def test_the_trusted_classifier_counts_a_split_run_as_success() -> None:
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "factory_dynamic_outcome_split", SCRIPTS / "factory_dynamic_outcome.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    tag = "[factory:10001][source:opencode-free][model:a/b] "
    log = (
        "Factory 10001 assigned dynamic provider slot: source=opencode-free configured=true\n"
        f"{tag}checked out issue #{PARENT} on factory/10001-{PARENT}-x at {'a' * 40}\n"
        f"{tag}FACTORY_EXECUTION_CANDIDATE: source=opencode-free model=a/b runtime=opencode-go/a/b\n"
        f"{tag}agent exit status 0 for issue #{PARENT}\n"
        f"{tag}{plans.SENTINEL}: {json.dumps(plans.validate(raw(), PARENT))}\n"
        f"{tag}FACTORY_TERMINAL_OUTCOME: class=success detail=issue #{PARENT} split plan validated\n"
    )
    result = module.classify(log)
    assert result["outcome_class"] == "success"
    assert (result["selected_kind"], result["selected_number"]) == ("issue", str(PARENT))


def bot(body: str, at: str) -> dict[str, Any]:
    return {"body": body, "created_at": at, "user": {"login": policy.TRUSTED_COMMENT_LOGIN}}


def test_the_split_history_reads_requests_runs_reasons_and_the_result() -> None:
    from factory_issue_intake_guard import MARKER as REQUEST

    def claim_marker(worker: str, action: str = "split") -> str:
        return (
            f"<!-- {MARKER_PREFIX}-factory-controller-claim-v1:issue-{PARENT}:{worker}:1764100000"
            f":source=operator:action={action} -->"
        )

    def release(worker: str, end: str) -> str:
        return (
            f"<!-- {MARKER_PREFIX}-factory-claim-released-v3:issue-{PARENT}:"
            f"opencode-free-model-factory-{worker}:1764100100:split-plan-{end} -->"
        )

    request = f"<!-- {REQUEST}:issue-{PARENT} -->\n\nneeds a split"
    reason = f"child 3 needs 1 to {plans.MAX_FILES} files"
    forged = {**bot(claim_marker("9"), "2026-11-26T12:00:00Z"), "user": {"login": "someone"}}
    comments = [
        bot(request, "2026-11-26T12:22:40Z"),
        bot(request, "2026-11-26T12:22:59Z"),
        forged,
        bot(claim_marker("7"), "2026-11-26T12:24:32Z"),
        bot(release("7", "rejected"), "2026-11-26T12:28:31Z"),
        bot(claim_marker("8"), "2026-11-26T13:00:00Z"),
        bot(release("8", "rejected"), "2026-11-26T13:05:00Z"),
        bot(plans.rejected_note(PARENT, "45", reason), "2026-11-26T13:06:00Z"),
        bot(claim_marker("8", "implement"), "2026-11-26T13:30:00Z"),
    ]
    found = plans.history(comments, PARENT)
    assert found["requested_at"] == "2026-11-26T12:22:40Z" and found["requests"] == 2
    assert [(r["worker"], r["end"], r["reason"]) for r in found["runs"]] == [
        ("7", "rejected", ""),
        ("8", "rejected", reason),
    ]
    assert plans.rejected_reason(plans.rejected_note(PARENT, "45", reason)) == reason
    unmarked = "Factory split: anything was rejected: x. The next split run starts"
    assert plans.rejected_reason(unmarked) is None
    done_marker = f"<!-- {MARKER_PREFIX}-{plans.DONE_MARKER}:issue-{PARENT} -->"
    done = f"{done_marker}\n\n- [ ] #5001 A\n- [x] #5002 B\n"
    finished = plans.history([*comments, bot(done, "2026-11-26T14:00:00Z")], PARENT)
    assert finished["done_at"] == "2026-11-26T14:00:00Z" and finished["children"] == 2


@pytest.mark.parametrize(("kind", "path"), [
    ("docs-only", "docs/help.md"), ("test-only", "tests/test_router.py"),
    ("implementation", "app/router.py"), ("acceptance-only", "app/router.py"),
    ("investigation", "docs/incident.md"),
])
def test_structured_type_survives_both_real_delivery_classifiers(kind, path):
    from factory_implementation_delivery import is_implementation_issue
    from factory_verification_evidence import is_verification_only

    record = raw()
    record["children"][0].update(work_type=kind, files=[path])
    plan = plans.validate(record, PARENT)
    body = plans.compose(PARENT, 1, plan["children"][0], {2: 55})
    assert is_implementation_issue(body) == (kind not in {"docs-only", "test-only"})
    assert is_verification_only(body) == (kind in {"acceptance-only", "investigation"})
    assert plans.declared_files(body) == [path]


@pytest.mark.parametrize("change", [
    {"work_type": None}, {"work_type": "unknown"}, {"work_type": "docs-only"},
    {"work_type": "test-only"}, {"body": "First line\n**Deliverable type:** docs-only"},
    {"work_type": "implementation", "files": ["docs/overview.md"]},
])
def test_missing_contradictory_or_undeliverable_types_fail_before_persistence(change):
    record = raw()
    record["children"][0].update(change)
    with pytest.raises(plans.PlanError, match="work.type"):
        plans.validate(record, PARENT)
