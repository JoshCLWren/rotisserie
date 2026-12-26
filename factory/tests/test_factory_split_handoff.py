"""Accepted split custody survives provider classification; failed store receipts are bounded."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

import factory_self_heal_split as split
import factory_split_handoff as handoffs
import factory_split_plan as plans
from factory_adopter import MARKER_PREFIX
from tests import turso_support as support
from tests.release_rows import release
from tests.test_factory_split_plan import PARENT, claim, raw


@pytest.fixture(params=support.kinds())
def env(request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    with support.bound(request.param, tmp_path / "state.sqlite", monkeypatch) as (db, repo):
        yield db, repo


Rows = list[dict[str, Any]]


def accepted_run() -> tuple[dict[str, Any], str, Rows, Rows]:
    started, released = 1797997816, 1797998270
    claim_row = claim("7", "split")
    claim_row["body"] = claim_row["body"].replace("1764100000", str(started))

    def stamp(seconds: int) -> str:
        return datetime.fromtimestamp(seconds, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")

    plan = json.dumps(plans.validate(raw(), PARENT))
    log = (
        f"{stamp(released)} [factory:7][source:opencode-free][model:m] "
        f"FACTORY_SPLIT_PLAN: {plan}\n"
        f"{stamp(released + 2)} [factory:7][source:opencode-free][model:m] "
        f"released issue #{PARENT} to factory:unowned at factory:building (split-plan-handoff)\n"
        f"{stamp(released + 3)} [factory:7][source:opencode-free][model:m] provider failure"
    )
    assignment = {"kind": "issue", "number": PARENT, "worker": "7", "action": "split"}
    return assignment, log, [claim_row], [release(PARENT, released, "split-plan-handoff")]


def test_accepted_plan_is_persisted_once_despite_provider_failure(env) -> None:
    import factory_state_ledger as ledger

    _, repo = env
    assignment, log, comments, releases = accepted_run()
    outcome = {"outcome_class": "provider_failure"}

    def record(entries: list[dict[str, Any]]) -> int:
        return ledger.record_events(repo, entries)

    assert plans.persist(assignment, "7", outcome, log, comments, releases, record, "51241322597") == (
        "recorded a 3-child plan"
    )
    assert plans.persist(assignment, "7", outcome, log, comments, releases, record, "51241322597") == (
        "plan already recorded"
    )
    assert split.state(repo)[PARENT]["plan"] == plans.validate(raw(), PARENT)


def test_lost_store_acknowledgement_keeps_the_one_persisted_plan(env) -> None:
    import factory_state_ledger as ledger

    _, repo = env
    assignment, log, comments, releases = accepted_run()
    notes: list[str] = []

    def lost_receipt(entries: list[dict[str, Any]]) -> int:
        assert ledger.record_events(repo, entries) == 1
        raise RuntimeError("fixture acknowledgement lost")

    with pytest.raises(RuntimeError, match="acknowledgement lost"):
        plans.persist(
            assignment,
            "7",
            {"outcome_class": "provider_failure"},
            log,
            comments,
            releases,
            lost_receipt,
            "51241322597",
            notes.append,
        )
    assert split.state(repo)[PARENT]["plan"] == plans.validate(raw(), PARENT)
    assert len(notes) == 1
    assert (
        plans.persist(
            assignment,
            "7",
            {"outcome_class": "provider_failure"},
            log,
            comments,
            releases,
            lambda entries: ledger.record_events(repo, entries),
            "51241322597",
            notes.append,
        )
        == "plan already recorded"
    )


def test_provider_failure_without_exact_trusted_custody_keeps_no_plan() -> None:
    assignment, log, comments, releases = accepted_run()
    good = releases[0]
    cases = [
        (log, comments, []),
        (log, comments, [{**good, "worker": "17"}]),
        (log, comments, [{**good, "epoch": 1797998000}]),
        (log.replace(f"released issue #{PARENT}", "released issue #999"), comments, releases),
        (log.replace("[factory:7]", "[factory:9]"), comments, releases),
        (log.splitlines()[0] + "\n" + log, comments, releases),
    ]
    recorded: list[dict[str, Any]] = []

    def record(entries: list[dict[str, Any]]) -> int:
        recorded.extend(entries)
        return len(entries)

    for candidate, evidence, ended in cases:
        assert (
            plans.persist(
                assignment,
                "7",
                {"outcome_class": "provider_failure"},
                candidate,
                evidence,
                ended,
                record,
                "51241322597",
            )
            == "split run ended provider_failure"
        )
    assert recorded == []


def test_store_failure_receipt_discounts_only_accepted_run_and_bounds_retries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assignment, log, comments, releases = accepted_run()
    notes: list[str] = []

    def fail(_entries: list[dict[str, Any]]) -> int:
        raise RuntimeError("fixture store unavailable")

    with pytest.raises(RuntimeError, match="fixture store unavailable"):
        plans.persist(
            assignment,
            "7",
            {"outcome_class": "provider_failure"},
            log,
            comments,
            releases,
            fail,
            "51241322597",
            notes.append,
        )
    assert len(notes) == 1 and handoffs.failed_receipt(notes[0], PARENT) is not None
    trusted_note = {**comments[0], "body": notes[0]}

    # Two rejected runs keep their used attempts; a confirmed failed store
    # write for the third accepted run allows another dispatch, not infinite sends.
    rejected = [claim(worker, "split") for worker in ("8", "9")]
    releases += [
        release(PARENT, 1764100100, "split-plan-rejected", worker=worker) for worker in ("8", "9")
    ]
    monkeypatch.setattr(handoffs, "issue_releases", lambda *_: releases)

    class Hub:
        repo = "acme/widgets"

        def __init__(self, rows):
            self.rows = rows
            self.writes = []

        def comments(self, _number):
            return self.rows

        def api(self, path, *_args, **_kwargs):
            if path.startswith("issues?labels="):
                return [
                    {
                        "number": PARENT,
                        "state": "open",
                        "body": "x" * (plans.body_limit() + 1),
                        "labels": [
                            {"name": n}
                            for n in ("factory", "factory:unowned", "factory:needs-split")
                        ],
                    }
                ]
            self.writes.append(path)
            return {}

    class Store:
        def record(self, _entries):
            return 1

    now = datetime.now(UTC)
    tries = [now - timedelta(seconds=n) for n in (3, 2, 1)]
    evidence = [*rejected, *comments, trusted_note]
    assert [row["end"] for row in plans.history(evidence, releases, PARENT)["runs"]] == [
        "rejected",
        "rejected",
        "store-failed",
    ]
    assert split.due(Hub(evidence), PARENT, tries, 2, now) == (True, 3)
    assert split.due(Hub(evidence), PARENT, [now] * split.MAX_SENDS, 2, now)[0] is False

    from factory_self_heal_actions import Budget

    monkeypatch.setattr(
        split, "dispatch_inputs", lambda *_: ({"target": f"split:{PARENT}"}, "m", "s")
    )
    hub = Hub(evidence)
    found = split.dispatch_splits(
        hub, Store(), {PARENT: {"dispatches": tries}}, Budget(actions=1, syncs=0), now
    )
    assert found[0]["status"] == "split run dispatched"
    assert hub.writes == [f"actions/workflows/{split.DISPATCH_WORKFLOW}/dispatches"]

    for forged in [
        {**trusted_note, "user": {"login": "someone"}},
        {**trusted_note, "body": notes[0].replace("claim-1797997816", "claim-1797997817")},
    ]:
        assert split.due(Hub([*rejected, *comments, forged]), PARENT, tries, 2, now) == (False, 3)


OLD, NEW = 1797996816, 1797997816


def claim_at(epoch: int, action: str = "split") -> dict[str, Any]:
    row = claim("7", action)
    return {**row, "body": row["body"].replace("1764100000", str(epoch))}


def ended(epoch: int = 1797998270, reason: str = "split-plan-handoff", **more: Any) -> dict[str, Any]:
    return release(PARENT, epoch, reason, **more)


def ends(comments: Rows, releases: Rows) -> list[tuple[str, str]]:
    return [(r["claim_epoch"], r["end"]) for r in plans.history(comments, releases, PARENT)["runs"]]


def test_each_release_ends_only_the_run_it_belongs_to() -> None:
    log = accepted_run()[1]
    comments = [claim_at(OLD), claim_at(NEW)]
    releases = [ended(), ended(1797997270, "split-plan-rejected")]
    assert ends(comments, releases) == [(str(OLD), "rejected"), (str(NEW), "handoff")]
    found = handoffs.accepted(log, comments, releases, PARENT, "7")
    assert found is not None and found.claim_epoch == NEW


def test_a_replayed_claim_does_not_create_another_run() -> None:
    log = accepted_run()[1]
    comments = [claim_at(NEW), claim_at(NEW)]
    assert ends(comments, [ended()]) == [(str(NEW), "handoff")]
    assert handoffs.accepted(log, comments, [ended()], PARENT, "7") is not None


def test_unresolved_overlapping_claims_cannot_prove_custody() -> None:
    log = accepted_run()[1]
    comments = [claim_at(OLD), claim_at(NEW)]
    assert ends(comments, [ended()]) == [(str(OLD), ""), (str(NEW), "")]
    assert handoffs.accepted(log, comments, [ended()], PARENT, "7") is None


def test_non_split_claim_retires_prior_unresolved_split_for_pairing() -> None:
    log = accepted_run()[1]
    comments = [claim_at(OLD), claim_at(1797997000, "implement"), claim_at(NEW)]
    found = handoffs.accepted(log, comments, [ended()], PARENT, "7")
    assert found is not None and found.claim_epoch == NEW
    assert ends(comments, [ended()]) == [(str(OLD), ""), (str(NEW), "handoff")]


@pytest.mark.parametrize("reason", ["post-session-exit-run-51241322000", "agent-failed-handoff"])
def test_crashed_split_run_does_not_cost_the_same_worker_its_next_plan(reason: str) -> None:
    log = accepted_run()[1]
    comments, releases = [claim_at(OLD), claim_at(NEW)], [ended(1797997270, reason), ended()]
    found = handoffs.accepted(log, comments, releases, PARENT, "7")
    assert found is not None
    assert (found.claim_epoch, found.handoff_epoch) == (NEW, 1797998270)
    assert ends(comments, releases) == [(str(OLD), "released"), (str(NEW), "handoff")]


def test_only_a_release_from_the_same_worker_closes_a_crashed_claim() -> None:
    log, comments = accepted_run()[1], [claim_at(OLD), claim_at(NEW)]
    exit_reason = "post-session-exit-run-1"
    for other in (ended(1797997270, exit_reason, worker="17"), ended(1797996000, exit_reason)):
        assert handoffs.accepted(log, comments, [other, ended()], PARENT, "7") is None
        assert ends(comments, [other, ended()]) == [(str(OLD), ""), (str(NEW), "")]


def test_only_a_split_plan_handoff_release_accepts_a_plan() -> None:
    log, comments = accepted_run()[1], [claim_at(NEW)]
    for reason in ("post-session-exit-run-1", "split-plan-rejected"):
        assert handoffs.accepted(log, comments, [ended(reason=reason)], PARENT, "7") is None
        assert ends(comments, [ended(reason=reason)])[0][1] != "handoff"
