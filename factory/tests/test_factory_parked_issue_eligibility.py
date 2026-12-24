"""An issue park excludes implementation even if stale selector labels remain."""

import pytest
from tests.test_factory_eligibility import (
    _controller,
    _issue,
    _legacy_intake,
    _policy,
    _verdict,
    next_task,
)


def test_parked_issue_is_excluded_even_with_stale_pending_labels(monkeypatch) -> None:
    policy = _policy()
    for stale_labels in ([], ["factory", "factory:unowned", "ralph-status:pending"]):
        issue = _issue(10, "ralph-task", "factory:parked", *stale_labels)
        issue["url"] = ""
        names = {label["name"] for label in issue["labels"]}
        assert not _verdict(names).eligible
        assert "parked" in " ".join(_verdict(names).reasons)
        assert not policy.issue_is_static_candidate(issue, set())
        assert next_task.select_next([issue], set()) is None

    monkeypatch.setattr(next_task, "_gh_issue", lambda _: issue)
    monkeypatch.setattr(next_task, "_gh_issue_list", lambda _: [])
    monkeypatch.setattr(next_task, "_run_gh", lambda *_: pytest.fail("parked issue was mutated"))
    with pytest.raises(RuntimeError, match="parked"):
        next_task._start_task(10)

    unparked = _issue(10, "ralph-task", "factory", "factory:unowned", "ralph-status:pending")
    unparked["url"] = ""
    assert policy.issue_is_static_candidate(unparked, set())
    assert next_task.select_next([unparked], set()) is not None


def test_dispatch_pool_and_explain_reject_parked_issue(monkeypatch) -> None:
    _legacy_intake(monkeypatch)
    controller = _controller()
    issues = [
        _issue(10, "factory", "factory:unowned", "factory:parked"),
        _issue(11, "factory", "factory:unowned"),
    ]
    report = controller.explain_issue(
        10,
        issues=issues,
        prs=[],
        no_diff_attempts_by_issue={},
        include_dynamic_gates=False,
    )
    assert not report["eligible"]
    assert "parked" in " ".join(report["reasons"])
    assert [c.number for c in controller.build_candidates(issues, [])] == [11]
