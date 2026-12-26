"""Exercise the source cutover and pass-level retry-history deferral."""

import sys
from pathlib import Path

import pytest

from tests.test_factory_attempt_history_shared import (
    CONTROLLER,
    NOW,
    _attempt,
    _cover,
    _stamp,
    core,
)


@pytest.fixture(name="store")
def _local_store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> object:
    monkeypatch.setenv("FACTORY_STATE_SQLITE", str(tmp_path / "retry.sqlite"))
    monkeypatch.delenv("FACTORY_TURSO_URL", raising=False)
    core.use_store(None)
    yield core.store()
    core.use_store(None)


def test_successive_assignments_use_live_history_after_watermark(
    store: object, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import factory_github_webhook as webhook

    monkeypatch.setenv("FACTORY_RECORDED_RETRY_HISTORY", "1")
    monkeypatch.setenv("FACTORY_ATTEMPT_HISTORY_CACHE", str(tmp_path / "pass.json"))
    monkeypatch.setattr(CONTROLLER.time, "time", lambda: NOW)
    _cover(NOW)
    payload = {"issue": {"number": 2264}, "action": "created", "comment": _attempt(1, NOW - 10)}
    webhook.record(store, "recorded", "issue_comment", payload, CONTROLLER.REPO)
    calls = []
    live = _attempt(2, NOW + 1)
    monkeypatch.setattr(CONTROLLER, "gh_json", lambda args: calls.append(args) or [[live]])

    assert CONTROLLER.recent_factory_comments(NOW, target_pr=2264) == [_attempt(1, NOW - 10)]
    assert CONTROLLER.recent_factory_comments(NOW + 2, target_pr=2264) == [live]
    assert CONTROLLER.recent_factory_comments(NOW + 3, target_pr=2264) == [live]
    assert len(calls) == 2
    assert all("/issues/2264/comments?" in call[-1] for call in calls)
    assert "since=2033-05-17T03:33:00Z" in calls[0][-1]
    assert "since=2033-05-18T03:33:00Z" in calls[1][-1]


def test_tied_expired_markers_do_not_block_recorded_history(
    store: object, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import factory_github_webhook as webhook

    monkeypatch.setenv("FACTORY_RECORDED_RETRY_HISTORY", "1")
    monkeypatch.setattr(CONTROLLER.time, "time", lambda: NOW)
    _cover(NOW)
    marker = _attempt(1, NOW - CONTROLLER.FACTORY_NO_DIFF_RETRY_RESET_SECONDS - 1)
    for delivery, body in [("stale", marker["body"]), ("withdrawn", "ordinary prose")]:
        comment = {**marker, "updated_at": _stamp(NOW), "body": body}
        payload = {"issue": {"number": 2264}, "action": "edited", "comment": comment}
        webhook.record(store, delivery, "issue_comment", payload, CONTROLLER.REPO)
    for target in (None, 2264):
        assert CONTROLLER.load_no_diff_attempt_records(NOW, target_pr=target) == []


def test_missing_retry_history_is_not_reported_as_empty_roster(
    store: object, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("FACTORY_RECORDED_RETRY_HISTORY", "1")
    monkeypatch.setattr(CONTROLLER.time, "time", lambda: NOW)
    monkeypatch.setattr(CONTROLLER, "list_issues", list)
    monkeypatch.setattr(CONTROLLER, "list_prs", list)
    monkeypatch.setattr(CONTROLLER.factory_dispatch_holds, "stamp", lambda *_: [])
    monkeypatch.setattr(CONTROLLER, "ready_pool", lambda *_a, **_k: pytest.fail("ranked work"))
    monkeypatch.setattr(CONTROLLER, "is_authorized_fixed_worker", lambda _: True)
    monkeypatch.setattr(CONTROLLER, "worker_skip_reason", lambda _: None)

    def unavailable(_: object) -> object:
        raise RuntimeError("GitHub comment listing unavailable")

    monkeypatch.setattr(CONTROLLER, "gh_json", unavailable)
    monkeypatch.setattr(sys, "argv", ["factory-work-controller.py", "assign", "--worker", "1", "--batch-reconciled"])
    assert CONTROLLER.main() == 0
    assert '"reason": "retry_history_unavailable"' in capsys.readouterr().out



def test_default_live_path_leaves_recorded_store_unread(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FACTORY_RECORDED_RETRY_HISTORY", raising=False)
    monkeypatch.setattr(
        CONTROLLER.factory_recorded_comments, "pages", lambda *_: pytest.fail("recorded history read")
    )
    live = _attempt(1, NOW - 10)
    monkeypatch.setattr(CONTROLLER, "gh_json", lambda _: [[live]])
    assert CONTROLLER.recent_factory_comments(NOW) == [live]


def test_coverage_gap_preserves_budget_refusal(store: object, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FACTORY_RECORDED_RETRY_HISTORY", "1")
    monkeypatch.setattr(CONTROLLER.time, "time", lambda: NOW)
    refusal = CONTROLLER.factory_gh_budget.GitHubBudgetLow("comments", 5, 450)

    def unavailable(_: object) -> object:
        raise refusal

    monkeypatch.setattr(CONTROLLER, "gh_json", unavailable)
    with pytest.raises(type(refusal)) as caught:
        CONTROLLER.recent_factory_comments(NOW)
    assert caught.value is refusal


@pytest.mark.parametrize("recorded", [False, True])
def test_malformed_gh_output_defers_the_roster(
    store: object, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    recorded: bool,
) -> None:
    monkeypatch.setenv("FACTORY_RECORDED_RETRY_HISTORY", "1" if recorded else "0")
    monkeypatch.setattr(CONTROLLER.time, "time", lambda: NOW)
    if recorded:
        _cover(NOW - 1)
    monkeypatch.setattr(CONTROLLER, "list_issues", list)
    monkeypatch.setattr(CONTROLLER, "list_prs", list)
    monkeypatch.setattr(CONTROLLER.factory_dispatch_holds, "stamp", lambda *_: [])
    monkeypatch.setattr(CONTROLLER, "ready_pool", lambda *_a, **_k: pytest.fail("ranked work"))
    monkeypatch.setattr(CONTROLLER, "is_authorized_fixed_worker", lambda _: True)
    monkeypatch.setattr(CONTROLLER, "worker_skip_reason", lambda _: None)
    monkeypatch.setattr(CONTROLLER, "run_gh", lambda *_a, **_k: '[{"id": 1')
    monkeypatch.setattr(sys, "argv", ["factory-work-controller.py", "assign", "--worker", "1", "--batch-reconciled"])
    assert CONTROLLER.main() == 0
    assert '"reason": "retry_history_unavailable"' in capsys.readouterr().out


@pytest.mark.parametrize("configured", [False, True])
def test_unavailable_required_handoff_ledger_defers_roster(
    store: object, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    configured: bool,
) -> None:
    import factory_libsql as libsql

    monkeypatch.setenv("FACTORY_RECORDED_RETRY_HISTORY", "0")
    monkeypatch.setattr(core, "required", lambda: True)
    monkeypatch.setattr(core, "enabled", lambda: configured)
    monkeypatch.setattr(CONTROLLER.time, "time", lambda: NOW)
    monkeypatch.setattr(CONTROLLER, "list_issues", list)
    monkeypatch.setattr(CONTROLLER, "list_prs", list)
    monkeypatch.setattr(CONTROLLER.factory_dispatch_holds, "stamp", lambda *_: [])
    monkeypatch.setattr(CONTROLLER, "ready_pool", lambda *_a, **_k: pytest.fail("ranked work"))
    monkeypatch.setattr(CONTROLLER, "is_authorized_fixed_worker", lambda _: True)
    monkeypatch.setattr(CONTROLLER, "worker_skip_reason", lambda _: None)
    monkeypatch.setattr(CONTROLLER, "run_gh", lambda *_a, **_k: "[[]]")

    def unavailable() -> object:
        raise libsql.StoreUnavailable("required ledger offline")

    monkeypatch.setattr(core, "store", unavailable)
    monkeypatch.setattr(sys, "argv", ["factory-work-controller.py", "assign", "--worker", "1", "--batch-reconciled"])
    assert CONTROLLER.main() == 0
    assert '"reason": "retry_history_unavailable"' in capsys.readouterr().out
