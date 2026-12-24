"""The lock-free precheck drops only targeted wakeups the pool would defer."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

import factory_dispatch_precheck as precheck
import pytest


def fetcher(items: Mapping[int, Mapping[str, Any]]) -> precheck.Fetch:
    calls: list[int] = []

    def fetch(number: int) -> Mapping[str, Any]:
        calls.append(number)
        return items[number]

    fetch.calls = calls  # type: ignore[attr-defined]
    return fetch


def issue(state: str = "open", body: str = "") -> dict[str, Any]:
    return {"state": state, "body": body}


def pr(state: str = "open", body: str = "") -> dict[str, Any]:
    return {"state": state, "body": body, "pull_request": {"url": "x"}}


def test_closed_issue_and_merged_pr_skip() -> None:
    assert precheck.decide("issue:5", fetcher({5: issue("closed")}))[0] is False
    assert precheck.decide("pr:7", fetcher({7: pr("closed")}))[0] is False


def test_open_issue_without_prerequisites_runs() -> None:
    assert precheck.decide("issue:5", fetcher({5: issue(body="Plain work.")})) == (
        True, "issue:5 has no open declared prerequisite",
    )


def test_open_pr_runs_without_reading_dependencies() -> None:
    fetch = fetcher({7: pr(body="Depends on #3")})
    assert precheck.decide("pr:7", fetch)[0] is True
    assert fetch.calls == [7]  # type: ignore[attr-defined]


def test_open_declared_prerequisite_skips_and_closed_one_does_not() -> None:
    held = fetcher({5: issue(body="Depends on #3\nDepends on #4"), 3: issue("closed"), 4: issue()})
    assert precheck.decide("issue:5", held) == (False, "issue:5 waits on open prerequisite #4")
    free = fetcher({5: issue(body="Depends on #3"), 3: issue("closed")})
    assert precheck.decide("issue:5", free)[0] is True


def test_an_open_pr_named_as_prerequisite_does_not_hold() -> None:
    fetch = fetcher({5: issue(body="Depends on #3"), 3: pr()})
    assert precheck.decide("issue:5", fetch)[0] is True


def test_casual_mentions_are_not_prerequisites() -> None:
    fetch = fetcher({5: issue(body="Related to #3; see #4"), 3: issue(), 4: issue()})
    assert precheck.decide("issue:5", fetch)[0] is True
    assert fetch.calls == [5]  # type: ignore[attr-defined]


def test_manual_only_issue_and_pr_skip() -> None:
    body = "<!-- factory-execution:manual-only -->\nOperator work."
    assert precheck.decide("issue:5", fetcher({5: issue(body=body)}))[0] is False
    assert precheck.decide("pr:7", fetcher({7: pr(body=body)}))[0] is False


def test_acceptance_parent_skips(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(precheck.policy, "is_acceptance_parent", lambda body: body == "parent")
    assert precheck.decide("issue:5", fetcher({5: issue(body="parent")})) == (
        False, "issue:5 is an acceptance parent",
    )


@pytest.mark.parametrize("target", ["split:5", "issue:0", "", "issue:5x"])
def test_other_targets_are_left_to_the_dispatcher(target: str) -> None:
    assert precheck.decide(target, fetcher({}))[0] is True


def test_read_failure_fails_open(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(_repo: str) -> precheck.Fetch:
        def fetch(_number: int) -> Mapping[str, Any]:
            raise RuntimeError("network")
        return fetch

    output = tmp_path / "out"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setattr(precheck, "github_fetch", broken)
    assert precheck.main(["--target", "issue:5", "--repo", "acme/widgets"]) == 0
    assert output.read_text() == "run=true\n"


def test_skip_is_written_to_outputs_and_summary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    output, summary = tmp_path / "out", tmp_path / "summary"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    monkeypatch.setattr(precheck, "github_fetch", lambda _repo: fetcher({7: pr("closed")}))
    assert precheck.main(["--target", "pr:7", "--repo", "acme/widgets"]) == 0
    assert output.read_text() == "run=false\n"
    assert "pr:7 is closed" in summary.read_text()


def test_workflow_runs_the_precheck_outside_the_lock_and_fails_open() -> None:
    import yaml

    from tests.workflow_files import adopter_view, resolved_group

    jobs = yaml.safe_load(adopter_view("fixed-model-factory-dispatch.yml"))["jobs"]
    gate, dispatch = jobs["precheck"], jobs["dispatch"]
    assert "concurrency" not in gate
    assert set(gate["permissions"].values()) == {"read"}
    assert "inputs.provider == ''" in gate["if"]
    assert dispatch["needs"] == "precheck"
    # Roster/default passes are run-unique; the precheck job itself takes no lane.
    assert resolved_group(dispatch["concurrency"]["group"], {}, github={"run_id": "111"}) == (
        "fixed-model-factory-dispatch-run-111"
    )
    assert resolved_group(dispatch["concurrency"]["group"], {"target": "issue:7"}) == (
        "fixed-model-factory-dispatch-target-issue:7"
    )
    assert "!cancelled()" in dispatch["if"]
    assert "needs.precheck.outputs.run != 'false'" in dispatch["if"]
    assert jobs["chain_rescue"]["needs"] == "dispatch"


def _owned(owner: str, updated: str, *, is_pr: bool = False) -> dict[str, Any]:
    item: dict[str, Any] = {
        "state": "open",
        "body": "Plain work.",
        "labels": [{"name": "factory"}, {"name": owner}],
        "updated_at": updated,
    }
    if is_pr:
        item["pull_request"] = {"url": "x"}
    return item


def test_fresh_owner_coalesces_duplicate_wakeup() -> None:
    from datetime import UTC, datetime

    now = datetime(2026, 12, 24, 18, 0, tzinfo=UTC)
    for owner in ("factory:123456", "factory:local", "agent:muse-707"):
        run, reason = precheck.decide(
            "issue:5", fetcher({5: _owned(owner, "2026-12-24T17:30:00Z")}), now=now
        )
        assert run is False
        assert owner in reason and "duplicate wakeup coalesced" in reason
    run, _ = precheck.decide(
        "pr:7", fetcher({7: _owned("factory:123456", "2026-12-24T17:59:00Z", is_pr=True)}),
        now=now,
    )
    assert run is False


def test_stale_or_unowned_target_still_runs_for_pool_reconcile() -> None:
    from datetime import UTC, datetime

    now = datetime(2026, 12, 24, 18, 0, tzinfo=UTC)
    stale = _owned("factory:123456", "2026-12-24T10:00:00Z")
    assert precheck.decide("issue:5", fetcher({5: stale}), now=now)[0] is True
    no_time = _owned("factory:123456", "")
    assert precheck.decide("issue:5", fetcher({5: no_time}), now=now)[0] is True
    unowned = _owned("factory:unowned", "2026-12-24T17:59:00Z")
    assert precheck.decide("issue:5", fetcher({5: unowned}), now=now)[0] is True
    claimed = _owned("factory:claimed", "2026-12-24T17:59:00Z")
    assert precheck.decide("issue:5", fetcher({5: claimed}), now=now)[0] is True
