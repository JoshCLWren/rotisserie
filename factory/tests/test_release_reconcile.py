"""Tests for deterministic release reconciliation.

The drain is the batching unit: one reconcile pass ledger-checks every
merged PR first, then spends exactly one model run on the missing sources
together. The controller re-checks each exact source after the run, so a
durable ledger record — never the model's exit code — decides success.
"""

from __future__ import annotations

import subprocess

import pytest

from scripts import release_reconcile as reconcile


def _source(number: int = 12) -> reconcile.Source:
    return reconcile.Source(
        number=number,
        merged_at="2026-09-25T12:00:00Z",
        merge_commit_sha=f"{number:040d}",
        title=f"PR {number}",
    )


def _attempt(code: int, output: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(
        args=["opencode"],
        returncode=code,
        stdout=output,
        stderr="",
    )


class _Ledger:
    """In-memory exact-source ledger behind the ``_check_source`` seam."""

    def __init__(self, existing: dict[int, str] | None = None) -> None:
        self.records: dict[int, str] = dict(existing or {})
        self.checked: list[int] = []

    def check(self, _repository: str, source: reconcile.Source) -> reconcile.CheckResult:
        self.checked.append(source.number)
        visibility = self.records.get(source.number)
        if visibility is None:
            return reconcile.CheckResult(False, None)
        return reconcile.CheckResult(True, {"visibility": visibility})


def _batch_recorder(calls: list[list[int]]):
    def run_batch(_repository, sources, _model):
        calls.append([source.number for source in sources])
        return _attempt(0)

    return run_batch


def test_existing_source_is_idempotent(monkeypatch):
    """Existing durable sources must not invoke a model."""
    ledger = _Ledger({12: "public"})
    monkeypatch.setattr(reconcile, "_check_source", ledger.check)

    def fail_model(*args, **kwargs):
        raise AssertionError("model should not run")

    monkeypatch.setattr(reconcile, "_run_batch_model", fail_model)

    results, conflict, unexamined = reconcile.reconcile("acme/widgets", [_source()], ["model-a"])

    assert [item["status"] for item in results] == ["already_present"]
    assert conflict is False
    assert unexamined == 0


def test_drain_burst_runs_one_batched_model_pass(monkeypatch):
    """N merged PRs in one drain produce one model run, one outcome each."""
    ledger = _Ledger()
    monkeypatch.setattr(reconcile, "_check_source", ledger.check)
    calls: list[list[int]] = []

    def run_batch(_repository, sources, _model):
        calls.append([source.number for source in sources])
        for source in sources:
            ledger.records[source.number] = "internal" if source.number == 2 else "public"
        return _attempt(0)

    monkeypatch.setattr(reconcile, "_run_batch_model", run_batch)

    results, conflict, unexamined = reconcile.reconcile(
        "acme/widgets", [_source(1), _source(2), _source(3)], ["model-a"]
    )

    assert calls == [[1, 2, 3]]
    assert [item["pr"] for item in results] == [1, 2, 3]
    assert [item["status"] for item in results] == [
        "newly_published",
        "newly_skipped_internal",
        "newly_published",
    ]
    assert conflict is False
    assert unexamined == 0
    # The controller ledger-checks every exact source before the run and
    # again after it, inside the same drain pass.
    assert ledger.checked[:3] == [1, 2, 3]
    assert ledger.checked[3:] == [1, 2, 3]


def test_idempotent_rerun_of_a_drain_spends_no_additional_model_run(monkeypatch):
    """Re-running a finished drain short-circuits on ``exists`` alone."""
    ledger = _Ledger()
    monkeypatch.setattr(reconcile, "_check_source", ledger.check)
    calls: list[list[int]] = []

    def run_batch(_repository, sources, _model):
        calls.append([source.number for source in sources])
        for source in sources:
            ledger.records[source.number] = "public"
        return _attempt(0)

    monkeypatch.setattr(reconcile, "_run_batch_model", run_batch)
    sources = [_source(1), _source(2)]

    first, _, _ = reconcile.reconcile("acme/widgets", sources, ["model-a"])
    second, conflict, unexamined = reconcile.reconcile("acme/widgets", sources, ["model-a"])

    assert calls == [[1, 2]]
    assert [item["status"] for item in first] == ["newly_published"] * 2
    assert [item["status"] for item in second] == ["already_present"] * 2
    assert conflict is False
    assert unexamined == 0


@pytest.mark.parametrize(
    ("visibility", "expected"),
    [
        ("public", "newly_published"),
        ("internal", "newly_skipped_internal"),
    ],
)
def test_durable_postcondition_decides_success(monkeypatch, visibility, expected):
    """Publish and skip both pass only after the exact source exists."""
    ledger = _Ledger()
    monkeypatch.setattr(reconcile, "_check_source", ledger.check)

    def run_batch(_repository, sources, _model):
        for source in sources:
            ledger.records[source.number] = visibility
        return _attempt(0)

    monkeypatch.setattr(reconcile, "_run_batch_model", run_batch)

    results, _, _ = reconcile.reconcile("acme/widgets", [_source()], ["model-a"])

    assert results[0]["status"] == expected


def test_false_green_falls_through_to_next_model(monkeypatch):
    """Exit zero without a source record is not success; retry the batch."""
    ledger = _Ledger()
    monkeypatch.setattr(reconcile, "_check_source", ledger.check)
    calls: list[list[int]] = []
    models: list[str] = []

    def run_batch(_repository, sources, model):
        calls.append([source.number for source in sources])
        models.append(model)
        if model == "model-b":
            for source in sources:
                ledger.records[source.number] = "public"
        return _attempt(0)

    monkeypatch.setattr(reconcile, "_run_batch_model", run_batch)

    results, _, _ = reconcile.reconcile("acme/widgets", [_source()], ["model-a", "model-b"])

    assert results[0]["status"] == "newly_published"
    assert models == ["model-a", "model-b"]
    assert calls == [[12], [12]]


def test_work_done_during_a_pass_is_not_repeated_in_the_follow_up(monkeypatch):
    """A trigger landing during a pass gets exactly one follow-up pass.

    The first model finishes PR 1 and exits 0 without the rest; the
    follow-up batch re-lists only the still-missing PRs, so completed work
    is short-circuited by the ledger instead of being re-run or dropped.
    """
    ledger = _Ledger()
    monkeypatch.setattr(reconcile, "_check_source", ledger.check)
    calls: list[list[int]] = []

    def run_batch(_repository, sources, model):
        calls.append([source.number for source in sources])
        for source in sources:
            if model == "model-b" or source.number == 1:
                ledger.records[source.number] = "public"
        return _attempt(0)

    monkeypatch.setattr(reconcile, "_run_batch_model", run_batch)

    results, conflict, unexamined = reconcile.reconcile(
        "acme/widgets",
        [_source(1), _source(2), _source(3)],
        ["model-a", "model-b"],
    )

    assert calls == [[1, 2, 3], [2, 3]]
    assert [item["status"] for item in results] == ["newly_published"] * 3
    assert [item["model"] for item in results] == ["model-a", "model-b", "model-b"]
    assert conflict is False
    assert unexamined == 0


def test_rate_limit_falls_through_to_next_model(monkeypatch):
    """A 429 may use a healthy fallback model for the still-missing batch."""
    ledger = _Ledger()
    monkeypatch.setattr(reconcile, "_check_source", ledger.check)
    attempts = iter([_attempt(1, "HTTP 429"), _attempt(0)])

    def run_batch(_repository, sources, _model):
        attempt = next(attempts)
        if attempt.returncode == 0:
            for source in sources:
                ledger.records[source.number] = "internal"
        return attempt

    monkeypatch.setattr(reconcile, "_run_batch_model", run_batch)

    results, _, _ = reconcile.reconcile("acme/widgets", [_source()], ["model-a", "model-b"])

    assert results[0]["status"] == "newly_skipped_internal"


def test_non_rate_limit_failure_is_not_hidden(monkeypatch):
    """Unexpected model failures fail the batch instead of masking the error."""
    ledger = _Ledger()
    monkeypatch.setattr(reconcile, "_check_source", ledger.check)
    seen: list[str] = []

    def run_batch(_repository, _sources, model):
        seen.append(model)
        return _attempt(7, "broken")

    monkeypatch.setattr(reconcile, "_run_batch_model", run_batch)

    results, _, _ = reconcile.reconcile("acme/widgets", [_source()], ["model-a", "model-b"])

    assert results[0]["status"] == "failed"
    assert seen == ["model-a"]


def test_all_false_green_models_fail(monkeypatch):
    """Every model exiting zero without durability must fail the batch."""
    ledger = _Ledger()
    monkeypatch.setattr(reconcile, "_check_source", ledger.check)
    monkeypatch.setattr(reconcile, "_run_batch_model", _batch_recorder([]))

    results, _, _ = reconcile.reconcile("acme/widgets", [_source()], ["model-a", "model-b"])

    assert results[0]["status"] == "failed"
    assert "false-green models" in str(results[0]["reason"])


def test_no_models_marks_missing_failed_without_a_run(monkeypatch):
    """Missing sources with no healthy model fail without invoking one."""
    ledger = _Ledger()
    monkeypatch.setattr(reconcile, "_check_source", ledger.check)
    monkeypatch.setattr(
        reconcile,
        "_run_batch_model",
        lambda *_args: (_ for _ in ()).throw(AssertionError("model should not run")),
    )

    results, _, _ = reconcile.reconcile("acme/widgets", [_source()], [])

    assert results[0]["status"] == "failed"
    assert "no healthy" in str(results[0]["reason"])


def test_multiple_prs_are_processed_independently(monkeypatch):
    """One failed PR must not discard later reconciliation candidates."""
    ledger = _Ledger({2: "public", 3: "public"})
    monkeypatch.setattr(reconcile, "_check_source", ledger.check)

    def run_batch(_repository, _sources, _model):
        return _attempt(7, "broken")

    monkeypatch.setattr(reconcile, "_run_batch_model", run_batch)

    results, conflict, unexamined = reconcile.reconcile(
        "acme/widgets",
        [_source(1), _source(2), _source(3)],
        ["model-a"],
    )

    assert [item["pr"] for item in results] == [1, 2, 3]
    assert [item["status"] for item in results] == [
        "failed",
        "already_present",
        "already_present",
    ]
    assert conflict is False
    assert unexamined == 0


def test_conflict_precheck_stops_before_later_sources_are_touched(monkeypatch):
    """Provenance conflicts stop before later sources are touched."""
    ledger = _Ledger({1: "public", 3: "public"})
    monkeypatch.setattr(
        reconcile,
        "_check_source",
        lambda repository, source: (
            (_ for _ in ()).throw(reconcile.SourceConflictError("HTTP 409 conflict"))
            if source.number == 2
            else ledger.check(repository, source)
        ),
    )
    monkeypatch.setattr(reconcile, "_run_batch_model", _batch_recorder([]))

    results, conflict, unexamined = reconcile.reconcile(
        "acme/widgets",
        [_source(1), _source(2), _source(3)],
        ["model-a"],
    )

    assert ledger.checked == [1]
    assert [item["status"] for item in results] == ["already_present", "conflict"]
    assert conflict is True
    assert unexamined == 1


def test_conflict_after_the_batch_stops_before_later_postchecks(monkeypatch):
    """A conflict surfacing after the model run stops the remaining drain."""
    checked: dict[int, int] = {}
    postchecked: list[int] = []

    def check(_repository, source):
        checked[source.number] = checked.get(source.number, 0) + 1
        if checked[source.number] == 1:
            return reconcile.CheckResult(False, None)
        postchecked.append(source.number)
        if source.number == 2:
            raise reconcile.SourceConflictError("HTTP 409 conflict")
        return reconcile.CheckResult(True, {"visibility": "public"})

    monkeypatch.setattr(reconcile, "_check_source", check)
    calls: list[list[int]] = []
    monkeypatch.setattr(reconcile, "_run_batch_model", _batch_recorder(calls))

    results, conflict, unexamined = reconcile.reconcile(
        "acme/widgets",
        [_source(1), _source(2), _source(3)],
        ["model-a"],
    )

    assert calls == [[1, 2, 3]]
    assert postchecked == [1, 2]
    assert [item["pr"] for item in results] == [1, 2]
    assert [item["status"] for item in results] == ["newly_published", "conflict"]
    assert conflict is True
    assert unexamined == 1


def test_batch_prompt_lists_the_drain_in_order_and_stops_on_conflict(monkeypatch):
    """The single run sees the whole drain and the per-PR check discipline."""
    monkeypatch.delenv("RELEASE_WRITER_STAGE_FILE", raising=False)

    prompt = reconcile._batch_prompt("acme/widgets", [_source(1), _source(2), _source(3)])

    assert prompt.index("#1") < prompt.index("#2") < prompt.index("#3")
    assert "in this one session" in prompt
    assert "Check its exact source first" in prompt
    assert "Run the exact check again before moving to the next listed PR" in prompt
    assert "stop immediately" in prompt
    assert "Do not process any PR that is not listed above" in prompt


def test_discover_since_recovers_merges_missed_by_earlier_events(monkeypatch):
    """The bounded ``--since`` discovery window re-derives missed merges."""
    items = [
        {
            "number": 1,
            "merged_at": "2026-09-25T10:00:00Z",
            "merge_commit_sha": "a" * 40,
            "title": "before anchor",
            "updated_at": "2026-09-25T11:00:00Z",
        },
        {
            "number": 2,
            "merged_at": "2026-09-25T13:00:00Z",
            "merge_commit_sha": "b" * 40,
            "title": "missed merge",
            "updated_at": "2026-09-25T13:05:00Z",
        },
    ]
    monkeypatch.setattr(reconcile, "_github_request", lambda _url: items)

    found = reconcile._discover("acme/widgets", limit=100, since="2026-09-25T12:00:00Z")

    assert [source.number for source in found] == [2]


def test_summary_reports_required_backfill_counters():
    """Machine-readable summaries expose every required reconciliation counter."""
    summary = reconcile._summary(
        "acme/widgets",
        [
            {"pr": 1, "status": "already_present"},
            {"pr": 2, "status": "newly_published"},
            {"pr": 3, "status": "newly_skipped_internal"},
            {"pr": 4, "status": "failed"},
        ],
        conflict=False,
        unexamined=0,
    )

    assert summary["total_merged_prs_examined"] == 4
    assert summary["already_present"] == 1
    assert summary["newly_published"] == 1
    assert summary["newly_skipped_internal"] == 1
    assert summary["conflicts"] == 0
    assert summary["failures"] == 1
    assert summary["still_missing"] == 1
