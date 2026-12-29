"""Contributor recording and repairer review exclusion."""
from __future__ import annotations

import pytest
from pytest import MonkeyPatch
from tests.shell_split_support import script_text

from tests.review_gate_support import (
    REVIEWED_HEAD,
    SCRIPTS,
    agent_model_author_marker,
    contributor_comment,
    current_head_contributors,
    head_contributor_marker,
    load_review_controller,
    pr_payload,
    producer_contribution,
    wire_controller,
)

pytestmark = pytest.mark.usefixtures("passthrough_line_review")

def test_controller_records_contribution_for_the_exact_head(
    monkeypatch: MonkeyPatch,
) -> None:
    """The controller binds the pushing worker to the head it actually produced."""
    module = load_review_controller()
    head = "e" * 40
    commands: list[list[str]] = []
    posted: list[dict[str, object]] = []

    class Result:
        returncode = 0
        stdout = ""
        stderr = ""

    monkeypatch.setattr(
        module,
        "pr_json",
        lambda _pr: {
            "state": "OPEN",
            "headRefOid": head,
            "labels": [{"name": "factory"}, {"name": "factory:review"}],
        },
    )
    monkeypatch.setattr(
        module,
        "run_gh",
        lambda args, **_kwargs: commands.append(list(args)) or Result(),
    )
    monkeypatch.setattr(
        module.time,
        "time",
        lambda: 1234567890,
    )
    monkeypatch.setattr(module, "post_review_comment", lambda **kwargs: posted.append(kwargs))
    monkeypatch.setattr(module, "roster_model_for_worker", lambda _worker: "nemotron-3-ultra-free")

    result = module.record_contribution(worker="42", pr_number=1390, head=head)

    assert result["status"] == "recorded"
    assert result["head"] == head
    marker = head_contributor_marker(pr=1390, head=head, worker="42", epoch=1234567890)
    author_marker = agent_model_author_marker(
        pr=1390,
        head=head,
        model="nemotron-3-ultra-free",
        agent="42",
    )
    assert ["issue", "comment", "1390", "--repo", module.REPO, "--body", marker] in commands
    assert ["issue", "comment", "1390", "--repo", module.REPO, "--body", author_marker] in commands
    assert result["author_model_marker"] == author_marker
    assert current_head_contributors([marker], pr=1390, head=head) == {"42"}


def test_controller_refuses_to_record_provenance_for_a_stale_head(
    monkeypatch: MonkeyPatch,
) -> None:
    """A racing push cannot be misattributed to the worker that recorded it."""
    module = load_review_controller()
    monkeypatch.setattr(
        module,
        "pr_json",
        lambda _pr: {
            "state": "OPEN",
            "headRefOid": "f" * 40,
            "labels": [{"name": "factory"}],
        },
    )
    monkeypatch.setattr(module.time, "sleep", lambda _seconds: None)

    with pytest.raises(RuntimeError, match="does not match expected"):
        module.record_contribution(worker="42", pr_number=1390, head="e" * 40)


def test_controller_retries_while_the_pushed_head_propagates(
    monkeypatch: MonkeyPatch,
) -> None:
    """Normal GitHub ref lag must not silently discard contributor provenance.

    The worker records the commit its own push just created, and the PR head can
    still report the previous SHA for a moment. Dropping the record there would
    leave every repaired head needing two distinct reviewers.
    """
    module = load_review_controller()
    head = "e" * 40
    reads: list[str] = ["f" * 40, "f" * 40, head]
    commands: list[list[str]] = []

    class Result:
        returncode = 0
        stdout = ""
        stderr = ""

    def pr_json(_pr: int) -> dict[str, object]:
        return {
            "state": "OPEN",
            "headRefOid": reads.pop(0),
            "labels": [{"name": "factory"}],
        }

    monkeypatch.setattr(module, "pr_json", pr_json)
    monkeypatch.setattr(module, "run_gh", lambda args, **_kwargs: commands.append(list(args)) or Result())
    monkeypatch.setattr(module.time, "time", lambda: 1234567890)
    sleeps: list[float] = []
    monkeypatch.setattr(module.time, "sleep", lambda seconds: sleeps.append(seconds))

    result = module.record_contribution(worker="42", pr_number=1390, head=head)

    assert result["status"] == "recorded"
    assert sleeps == [module.CONTRIBUTION_HEAD_SYNC_INTERVAL_SECONDS] * 2
    assert current_head_contributors(
        [commands[0][-1]], pr=1390, head=head
    ) == {"42"}


def test_controller_refuses_contributor_provenance_for_non_factory_prs(
    monkeypatch: MonkeyPatch,
) -> None:
    """Only factory pull requests participate in factory review independence."""
    module = load_review_controller()
    head = "e" * 40
    monkeypatch.setattr(
        module,
        "pr_json",
        lambda _pr: {
            "state": "OPEN",
            "headRefOid": head,
            "labels": [{"name": "enhancement"}],
        },
    )

    with pytest.raises(RuntimeError, match="not a factory pull request"):
        module.record_contribution(worker="42", pr_number=1390, head=head)


def test_controller_blocks_a_repairer_from_attesting_its_own_repair(
    monkeypatch: MonkeyPatch,
) -> None:
    """The #2846 shape is refused by the controller, not just the pure policy."""
    module = load_review_controller()
    payload = pr_payload(worker="59", branch_worker="29")
    contributions = [
        contributor_comment(pr=1390, head=REVIEWED_HEAD, worker="29", epoch=1),
        contributor_comment(pr=1390, head=REVIEWED_HEAD, worker="59", epoch=2),
    ]
    transitions, posted, _commands = wire_controller(
        monkeypatch, module, [payload], comments=contributions, include_diff_inspection=True
    )

    result = module.handle_review(
        worker="59",
        pr_number=1390,
        verdict="approve",
        reviewed_head=REVIEWED_HEAD,
        review_log="/tmp/model.log",
    )

    assert result["status"] == "self-review-blocked"
    assert transitions[-1]["pr_stage"] == "factory:review"
    assert all(item["pr_stage"] != "factory:ready" for item in transitions)
    assert not any(item.get("marker") for item in posted)


def test_controller_promotes_without_recorded_contributors(
    monkeypatch: MonkeyPatch,
) -> None:
    """A missing contributor record does not demand a second independent approval."""
    module = load_review_controller()
    payload = pr_payload(worker="17", branch_worker="43")
    transitions, _posted, _commands = wire_controller(
        monkeypatch, module, [payload, payload], include_diff_inspection=True
    )

    result = module.handle_review(
        worker="17",
        pr_number=1390,
        verdict="approve",
        reviewed_head=REVIEWED_HEAD,
        review_log="/tmp/model.log",
    )

    assert result["status"] == "ready"
    assert transitions[-1]["pr_stage"] == "factory:ready"


def test_controller_promotes_once_provenance_is_recorded(
    monkeypatch: MonkeyPatch,
) -> None:
    """Recorded provenance keeps ordinary single-reviewer promotion working."""
    module = load_review_controller()
    payload = pr_payload(worker="17", branch_worker="43")
    contributions = producer_contribution()
    transitions, _posted, _commands = wire_controller(
        monkeypatch,
        module,
        [payload, payload],
        comments=contributions,
        include_diff_inspection=True,
    )

    result = module.handle_review(
        worker="17",
        pr_number=1390,
        verdict="approve",
        reviewed_head=REVIEWED_HEAD,
        review_log="/tmp/model.log",
    )

    assert result["status"] == "ready"
    assert transitions[-1]["pr_stage"] == "factory:ready"


def test_controller_rechecks_contributor_record_before_promoting(
    monkeypatch: MonkeyPatch,
) -> None:
    """A contribution recorded during the review window still blocks promotion.

    The controller reads comments before it decides whether the reviewer is a
    contributor and again after it posts the verdict. A repairer's record for
    this exact head can land in between, so promotion must use the second read
    rather than the snapshot taken before the review was written.
    """
    module = load_review_controller()
    payload = pr_payload(worker="17", branch_worker="43")
    transitions, _posted, _commands = wire_controller(
        monkeypatch,
        module,
        [payload, payload],
        include_diff_inspection=True,
    )
    reads: list[list[str]] = [
        [],
        [contributor_comment(pr=1390, head=REVIEWED_HEAD, worker="17", epoch=2)],
    ]
    monkeypatch.setattr(
        module,
        "review_comment_bodies",
        lambda _pr: list(reads.pop(0)) if reads else [],
    )

    result = module.handle_review(
        worker="17",
        pr_number=1390,
        verdict="approve",
        reviewed_head=REVIEWED_HEAD,
        review_log="/tmp/model.log",
    )

    assert result["status"] == "approved-not-ready"
    assert all(item["pr_stage"] != "factory:ready" for item in transitions)
    assert transitions[-1]["pr_stage"] == "factory:review"


def test_worker_records_head_contribution_after_labeling_a_new_pr() -> None:
    """Provenance survives the factory-label precondition on the open path.

    ``record_contribution`` refuses anything that is not a factory pull request
    and ``gh pr create`` leaves a new PR unlabeled. Recording before the label
    write therefore always fails, leaving every fresh PR with no controller
    provenance and permanently needing two distinct reviewers.
    """
    for script in (
        "free-model-factory-worker-primitives.sh",
        "free-model-factory-worker.sh",
        "nvidia-factory-worker.sh",
        "omniroute-factory-worker.sh",
    ):
        source = script_text(SCRIPTS / script)
        record_index = source.index('record_head_contribution "$pr" \'pr-opened-handoff\'')
        label_index = source.rindex('replace_labels "$pr"', 0, record_index)
        assert label_index < record_index, script
        assert "|| true" in source[record_index : record_index + 80], script
        assert source.count('record_head_contribution "') == 2, script
