"""Repeated transient review failures cool down on one unchanged head.

The incident behind #163 showed the same PR head consuming worker after worker
while semantic review kept failing before producing a verdict. These tests pin
the bounded cooldown, its escalation and expiry, and the rule that a genuinely
new head never inherits the old evidence.
"""

from __future__ import annotations

import sys
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / ".github" / "scripts"
sys.path.insert(0, str(SCRIPTS))

import factory_dispatch_holds as dispatch  # noqa: E402
import factory_work_policy as policy  # noqa: E402
from factory_work_policy_base import (  # noqa: E402
    FACTORY_NO_DIFF_RETRY_LIMIT,
    FACTORY_NO_DIFF_RETRY_RESET_SECONDS,
    FACTORY_REVIEW_FAILURE_COOLDOWN_SECONDS,
)
from factory_work_policy_priority import Candidate  # noqa: E402

REPO = "acme/widgets"
HEAD = "a" * 40
NEW = "b" * 40
OLD = "c" * 40
PR = 812
NOW = 2_000_000_000


def marker(
    reason: str,
    *,
    epoch: int = NOW - 60,
    sha: str | None = HEAD,
    stage: str | None = "factory:review",
    kind: str = "pr",
    number: int = PR,
) -> dict[str, object]:
    scope = f":sha={sha}" if sha else ""
    scoped_stage = f":stage={stage}" if stage else ""
    return {
        "author_association": "OWNER",
        "body": (
            f"<!-- widgets-factory-claim-released-v3:{kind}-{number}:worker:"
            f"{epoch}:{reason}{scope}{scoped_stage} -->"
        ),
    }


def attempts(*rows: dict[str, object]) -> list[policy.NoDiffAttempt]:
    return policy.parse_no_diff_attempts_from_comments(list(rows), now_epoch=NOW)


def candidate(number: int = PR, stage: str = "factory:review") -> Candidate:
    return Candidate(
        kind="pr",
        number=number,
        lane=3,
        priority=0,
        created_at="2026-08-01T00:00:00Z",
        stage=stage,
    )


def cooling(
    records: list[policy.NoDiffAttempt],
    *,
    head: str = HEAD,
    stage: str | None = "factory:review",
    now: int = NOW,
) -> dispatch.ReviewCooling | None:
    return dispatch.transient_review_cooling(
        records,
        pr_number=PR,
        head_sha=head,
        stage=stage,
        now_epoch=now,
        limit=FACTORY_NO_DIFF_RETRY_LIMIT,
        base_seconds=FACTORY_REVIEW_FAILURE_COOLDOWN_SECONDS,
        window_seconds=FACTORY_NO_DIFF_RETRY_RESET_SECONDS,
    )


def test_repeated_transient_failures_hold_the_unchanged_head() -> None:
    """One unchanged head stops consuming workers after the retry limit."""
    rows = [
        marker("conflicting-semantic-verdict"),
        marker("semantic-review-head-changed"),
        marker("conflicting-semantic-verdict"),
        marker("conflicting-semantic-verdict", epoch=NOW - 30),
    ]
    found = cooling(attempts(*rows))
    assert found is not None
    assert found.count == FACTORY_NO_DIFF_RETRY_LIMIT
    assert found.last_reason == "conflicting-semantic-verdict"
    assert found.until == NOW - 30 + FACTORY_REVIEW_FAILURE_COOLDOWN_SECONDS

    held = dispatch.reasons(
        REPO,
        [candidate()],
        [{"number": PR, "headRefOid": HEAD}],
        attempts=attempts(*rows),
        now_epoch=NOW,
    )
    assert held[PR] == (
        "exact-head review retries cooling: 4 failed claims at aaaaaaaaaaaa; "
        "last conflicting-semantic-verdict"
    )


def test_below_the_limit_still_allows_a_review() -> None:
    rows = [marker("conflicting-semantic-verdict") for _ in range(FACTORY_NO_DIFF_RETRY_LIMIT - 1)]
    assert cooling(attempts(*rows)) is None
    assert (
        dispatch.reasons(
            REPO,
            [candidate()],
            [{"number": PR, "headRefOid": HEAD}],
            attempts=attempts(*rows),
            now_epoch=NOW,
        )
        == {}
    )


def test_cooldown_expires_so_a_recovered_provider_is_retried() -> None:
    rows = [
        marker("conflicting-semantic-verdict", epoch=NOW - 60)
        for _ in range(FACTORY_NO_DIFF_RETRY_LIMIT)
    ]
    records = attempts(*rows)
    active = cooling(records)
    assert active is not None
    assert cooling(records, now=active.until - 1) is not None
    assert cooling(records, now=active.until) is None


def test_cooldown_escalates_per_failure_and_stops_at_six_hours() -> None:
    base = FACTORY_REVIEW_FAILURE_COOLDOWN_SECONDS
    four = [marker("conflicting-semantic-verdict", epoch=NOW - 300) for _ in range(4)]
    assert cooling(attempts(*four)).until == NOW - 300 + base

    five = [*four, marker("conflicting-semantic-verdict", epoch=NOW - 200)]
    assert cooling(attempts(*five)).until == NOW - 200 + base * 2

    nine = [marker("conflicting-semantic-verdict", epoch=NOW - 1000 + index) for index in range(9)]
    capped = cooling(attempts(*nine))
    assert capped is not None
    assert capped.until == NOW - 992 + dispatch.REVIEW_RETRY_MAX_COOLDOWN_SECONDS


def test_a_genuinely_new_head_is_never_suppressed() -> None:
    """Evidence recorded at the previous head cannot hold the new one."""
    stale = attempts(*[marker("conflicting-semantic-verdict", sha=OLD) for _ in range(5)])
    assert cooling(stale, head=OLD) is not None
    assert cooling(stale, head=NEW) is None
    assert (
        dispatch.reasons(
            REPO,
            [candidate()],
            [{"number": PR, "headRefOid": NEW}],
            attempts=stale,
            now_epoch=NOW,
        )
        == {}
    )


def test_head_change_diagnosis_counts_only_at_the_head_it_compared() -> None:
    """A false head-change is an unchanged-head failure; a real one is not."""
    pinned_to_current = attempts(
        *[marker("semantic-review-head-changed") for _ in range(FACTORY_NO_DIFF_RETRY_LIMIT)]
    )
    assert cooling(pinned_to_current) is not None

    pinned_to_previous = attempts(
        *[
            marker("semantic-review-head-changed", sha=OLD)
            for _ in range(FACTORY_NO_DIFF_RETRY_LIMIT)
        ]
    )
    assert cooling(pinned_to_previous, head=HEAD) is None

    unscoped = attempts(marker("semantic-review-head-changed", sha=None))
    assert unscoped == []


def test_substantive_and_unrelated_failures_never_cool() -> None:
    """Retirement handles no-change repairs; other stages stay independent."""
    repairs = attempts(*[marker("repair-no-persisted-change-handoff") for _ in range(5)])
    assert len(repairs) == 5
    assert cooling(repairs) is None

    other_stage = attempts(*[marker("conflicting-semantic-verdict") for _ in range(5)])
    assert cooling(other_stage, stage="factory:ci") is None
    assert cooling(other_stage, stage=None) is None

    on_issue = attempts(*[marker("transient-model-interruption", kind="issue") for _ in range(5)])
    assert on_issue == []


def test_transient_evidence_outlives_the_old_cooldown_but_not_the_reset_window() -> None:
    """Escalation needs history beyond one cooldown; the window still bounds it."""
    older_than_one_cooldown = attempts(
        *[
            marker("conflicting-semantic-verdict", epoch=epoch)
            for epoch in (
                NOW - 100,
                NOW - FACTORY_REVIEW_FAILURE_COOLDOWN_SECONDS - 60,
                NOW - FACTORY_REVIEW_FAILURE_COOLDOWN_SECONDS - 120,
                NOW - FACTORY_REVIEW_FAILURE_COOLDOWN_SECONDS - 180,
            )
        ]
    )
    found = cooling(older_than_one_cooldown)
    assert found is not None
    assert found.count == FACTORY_NO_DIFF_RETRY_LIMIT

    expired = attempts(
        *[
            marker(
                "conflicting-semantic-verdict",
                epoch=NOW - FACTORY_NO_DIFF_RETRY_RESET_SECONDS - 10 - index,
            )
            for index in range(FACTORY_NO_DIFF_RETRY_LIMIT)
        ]
    )
    assert expired == []
    assert cooling(expired) is None


def test_the_dispatcher_reads_the_parsed_attempt_records() -> None:
    """The hold reader must receive the trusted marker evidence, not re-read it."""
    controller = (SCRIPTS / "factory-work-controller.py").read_text(encoding="utf-8")
    assert "factory_dispatch_holds.reader(REPO, prs, attempts=attempt_records)" in controller


INFRA = sorted(dispatch.INFRASTRUCTURE_REVIEW_FAILURE_REASONS)


def test_infrastructure_failures_need_a_larger_budget_than_strict_ones() -> None:
    """Timeouts and unparseable output do not park a PR at the strict limit."""
    for reason in INFRA:
        rows = [marker(reason) for _ in range(FACTORY_NO_DIFF_RETRY_LIMIT * 3 - 1)]
        assert cooling(attempts(*rows)) is None, reason
    assert "semantic-review-recovery-failed" in INFRA
    assert "missing-semantic-verdict" in INFRA


def test_infrastructure_hold_is_short_and_expires_for_another_model() -> None:
    """A true retry loop still cools, but only up to a bounded short hold."""
    count = FACTORY_NO_DIFF_RETRY_LIMIT * 3
    rows = [marker("missing-semantic-verdict", epoch=NOW - 1000 + i) for i in range(count + 20)]
    found = cooling(attempts(*rows))
    assert found is not None
    ceiling = FACTORY_REVIEW_FAILURE_COOLDOWN_SECONDS * dispatch.INFRASTRUCTURE_MAX_COOLDOWN_FACTOR
    assert found.until - (NOW - 1000 + count + 19) == ceiling
    assert ceiling < dispatch.REVIEW_RETRY_MAX_COOLDOWN_SECONDS
    assert cooling(attempts(*rows), now=found.until) is None


def test_six_infrastructure_failures_no_longer_hold_the_head() -> None:
    """Regression: 6 failed claims (timeouts) used to produce the cooling hold."""
    rows = [marker("semantic-review-recovery-failed") for _ in range(6)]
    assert (
        dispatch.reasons(
            REPO,
            [candidate()],
            [{"number": PR, "headRefOid": HEAD}],
            attempts=attempts(*rows),
            now_epoch=NOW,
        )
        == {}
    )


def test_strict_failures_mixed_with_infrastructure_still_cool() -> None:
    rows = [marker("conflicting-semantic-verdict") for _ in range(FACTORY_NO_DIFF_RETRY_LIMIT)]
    rows += [marker("missing-semantic-verdict") for _ in range(3)]
    found = cooling(attempts(*rows))
    assert found is not None
    assert found.count == FACTORY_NO_DIFF_RETRY_LIMIT
