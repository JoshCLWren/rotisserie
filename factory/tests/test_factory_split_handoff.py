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
from tests.test_factory_split_plan import PARENT, claim, raw


@pytest.fixture(params=support.kinds())
def env(request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    with support.bound(request.param, tmp_path / "state.sqlite", monkeypatch) as (db, repo):
        yield db, repo


def accepted_run() -> tuple[dict[str, Any], str, list[dict[str, Any]]]:
    started, released = 1797997816, 1797998270
    claim_row = claim("7", "split")
    claim_row["body"] = claim_row["body"].replace("1764100000", str(started))
    release_row = {
        **claim_row,
        "body": (
            f"<!-- {MARKER_PREFIX}-factory-claim-released-v3:issue-{PARENT}:"
            f"opencode-free-model-factory-7:{released}:split-plan-handoff -->"
        ),
    }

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
    return assignment, log, [claim_row, release_row]


def test_accepted_plan_is_persisted_once_despite_provider_failure(env) -> None:
    import factory_state_ledger as ledger

    _, repo = env
    assignment, log, comments = accepted_run()
    outcome = {"outcome_class": "provider_failure"}

    def record(entries: list[dict[str, Any]]) -> int:
        return ledger.record_events(repo, entries)

    assert plans.persist(assignment, "7", outcome, log, comments, record, "51241322597") == (
        "recorded a 3-child plan"
    )
    assert plans.persist(assignment, "7", outcome, log, comments, record, "51241322597") == (
        "plan already recorded"
    )
    assert split.state(repo)[PARENT]["plan"] == plans.validate(raw(), PARENT)


def test_lost_store_acknowledgement_keeps_the_one_persisted_plan(env) -> None:
    import factory_state_ledger as ledger

    _, repo = env
    assignment, log, comments = accepted_run()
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
            lambda entries: ledger.record_events(repo, entries),
            "51241322597",
            notes.append,
        )
        == "plan already recorded"
    )


def test_provider_failure_without_exact_trusted_custody_keeps_no_plan() -> None:
    assignment, log, comments = accepted_run()
    cases = [
        (log, comments[:1]),
        (log, [comments[0], {**comments[1], "user": {"login": "someone"}}]),
        (log, [comments[0], {**comments[1], "performed_via_github_app": {"slug": "worker"}}]),
        (
            log,
            [
                comments[0],
                {**comments[1], "body": comments[1]["body"].replace("factory-7:", "factory-17:")},
            ],
        ),
        (
            log,
            [
                comments[0],
                {**comments[1], "body": comments[1]["body"].replace("1797998270", "1797998000")},
            ],
        ),
        (log.replace(f"released issue #{PARENT}", "released issue #999"), comments),
        (log.replace("[factory:7]", "[factory:9]"), comments),
        (log.splitlines()[0] + "\n" + log, comments),
    ]
    recorded: list[dict[str, Any]] = []

    def record(entries: list[dict[str, Any]]) -> int:
        recorded.extend(entries)
        return len(entries)

    for candidate, evidence in cases:
        assert (
            plans.persist(
                assignment,
                "7",
                {"outcome_class": "provider_failure"},
                candidate,
                evidence,
                record,
                "51241322597",
            )
            == "split run ended provider_failure"
        )
    assert recorded == []


def test_store_failure_receipt_discounts_only_accepted_run_and_bounds_retries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assignment, log, comments = accepted_run()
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
            fail,
            "51241322597",
            notes.append,
        )
    assert len(notes) == 1 and handoffs.failed_receipt(notes[0], PARENT) is not None
    trusted_note = {**comments[0], "body": notes[0]}

    # Two rejected runs keep their used attempts; a confirmed failed store
    # write for the third accepted run allows another dispatch, not infinite sends.
    rejected = []
    for worker in ("8", "9"):
        rejected += [
            claim(worker, "split"),
            {
                **claim(worker, "split"),
                "body": f"<!-- {MARKER_PREFIX}-factory-claim-released-v3:issue-{PARENT}:"
                f"opencode-free-model-factory-{worker}:1764100100:split-plan-rejected -->",
            },
        ]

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
    assert [row["end"] for row in plans.history(evidence, PARENT)["runs"]] == [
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


def test_replayed_old_release_cannot_clear_successor_claim() -> None:
    _, log, (new_claim, new_release) = accepted_run()
    old_claim = {
        **new_claim,
        "body": new_claim["body"].replace("1797997816", "1797996816"),
    }
    old_release = {
        **new_release,
        "body": new_release["body"].replace(
            "1797998270:split-plan-handoff", "1797997270:split-plan-rejected"
        ),
    }
    comments = [old_claim, old_release, new_claim, old_release, new_release]
    runs = plans.history(comments, PARENT)["runs"]
    assert [(row["claim_epoch"], row["end"], row["handoff_epoch"]) for row in runs] == [
        ("1797996816", "rejected", "1797997270"),
        ("1797997816", "handoff", "1797998270"),
    ]
    found = handoffs.accepted(log, comments, PARENT, "7")
    assert found is not None and found.claim_epoch == 1797997816


def test_replayed_identical_claim_and_release_do_not_create_another_run() -> None:
    _, log, (claim_row, release_row) = accepted_run()
    comments = [claim_row, release_row, claim_row, release_row]
    assert len(plans.history(comments, PARENT)["runs"]) == 1
    assert handoffs.accepted(log, comments, PARENT, "7") is not None


def test_unresolved_overlapping_claims_cannot_prove_custody() -> None:
    _, log, (new_claim, new_release) = accepted_run()
    old_claim = {
        **new_claim,
        "body": new_claim["body"].replace("1797997816", "1797996816"),
    }
    comments = [old_claim, new_claim, new_release]
    assert [row["end"] for row in plans.history(comments, PARENT)["runs"]] == ["", ""]
    assert handoffs.accepted(log, comments, PARENT, "7") is None


def test_non_split_claim_retires_prior_unresolved_split_for_pairing() -> None:
    _, log, (new_claim, new_release) = accepted_run()
    old_claim = {**new_claim, "body": new_claim["body"].replace("1797997816", "1797996816")}
    other = {**new_claim, "body": new_claim["body"].replace(
        "1797997816", "1797997000"
    ).replace("action=split", "action=implement")}
    comments = [old_claim, other, new_claim, new_release]
    found = handoffs.accepted(log, comments, PARENT, "7")
    assert found is not None and found.claim_epoch == 1797997816
    assert [row["end"] for row in plans.history(comments, PARENT)["runs"]] == ["", "handoff"]


def crashed_run(reason: str) -> tuple[str, list[dict[str, Any]]]:
    """An earlier split run that ended with ``reason``, then a good one by the same worker."""
    _, log, (new_claim, new_release) = accepted_run()
    old_claim = {**new_claim, "body": new_claim["body"].replace("1797997816", "1797996816")}
    old_release = {
        **new_release,
        "body": new_release["body"].replace(
            "1797998270:split-plan-handoff", f"1797997270{reason}"
        ),
    }
    return log, [old_claim, old_release, new_claim, new_release]


@pytest.mark.parametrize(
    "reason",
    [":post-session-exit-run-51241322000", ":agent-failed-handoff", ":cancelled:sha=abcdef0", ""],
)
def test_crashed_split_run_does_not_cost_the_same_worker_its_next_plan(reason: str) -> None:
    log, comments = crashed_run(reason)
    found = handoffs.accepted(log, comments, PARENT, "7")
    assert found is not None
    assert (found.claim_epoch, found.handoff_epoch) == (1797997816, 1797998270)
    runs = plans.history(comments, PARENT)["runs"]
    assert [(row["claim_epoch"], row["end"]) for row in runs] == [
        ("1797996816", "released"),
        ("1797997816", "handoff"),
    ]


def test_only_a_trusted_release_from_the_same_worker_closes_a_crashed_claim() -> None:
    log, (old_claim, old_release, *good) = crashed_run(":post-session-exit-run-1")
    other_worker = old_release["body"].replace("factory-7:", "factory-17:")
    for release in (
        {**old_release, "user": {"login": "someone"}},
        {**old_release, "body": other_worker},
        {**old_release, "body": old_release["body"].replace("1797997270", "1797996000")},
    ):
        comments = [old_claim, release, *good]
        assert handoffs.accepted(log, comments, PARENT, "7") is None
        assert [row["end"] for row in plans.history(comments, PARENT)["runs"]] == ["", ""]


def test_only_a_split_plan_handoff_release_accepts_a_plan() -> None:
    _, log, (claim_row, release_row) = accepted_run()
    for reason in ("post-session-exit-run-1", "split-plan-rejected", "split-plan-handoff:sha=abcdef0"):
        ended = {**release_row, "body": release_row["body"].replace("split-plan-handoff", reason)}
        assert handoffs.accepted(log, [claim_row, ended], PARENT, "7") is None
        assert plans.history([claim_row, ended], PARENT)["runs"][0]["end"] != "handoff"
