"""Exercise the actual baste review command against saved GitHub payload shapes."""

import argparse
import io
import json
from datetime import UTC, datetime

from rotisserie.factory_console import runtime
from rotisserie.factory_console.context import Context
from rotisserie.factory_console.github import JSON, GitHub, Obj
from rotisserie.factory_console.service import review_rounds
from rotisserie.factory_console.tracker import Clock
from rotisserie.factory_console.ui import Console, Prompt

HEAD = "1" * 40
START = 1700000000
POLICY = runtime.module("factory_review_policy")
TTL = 60


def row(body: str, at: int, link: str = "receipt") -> Obj:
    return {
        "user": {"login": POLICY.TRUSTED_COMMENT_LOGIN},
        "body": body,
        "html_url": link,
        "created_at": datetime.fromtimestamp(at, UTC).isoformat(),
        "updated_at": datetime.fromtimestamp(at, UTC).isoformat(),
    }


def claim(at: int, head: str = HEAD) -> Obj:
    return row(
        f"<!-- {POLICY.MARKER_PREFIX}-factory-controller-claim-v1:pr-5:42:{at}"
        f":source=operator:action=review:head={head} -->",
        at,
        "claim",
    )


def verdict(at: int, who: str = "42", note: str = "") -> Obj:
    marker = POLICY.review_marker(pr=5, head=HEAD, reviewer=who, producer="99", verdict="approve")
    return row(marker + note, at)


def blocked_receipt(
    at: int,
    *,
    who: str = "42",
    head: str = HEAD,
    pr: int = 5,
    reason: str = "Blocked: trusted controller provenance could not be recorded.",
) -> Obj:
    receipts = runtime.module("factory_review_lease")
    note = receipts.blocked_note(
        pr=pr,
        head=head,
        reviewer=who,
        verdict="not-ready",
        status="provenance-infrastructure-blocked",
        note=reason,
    )
    return row(
        receipts.review_comment_body(
            marker=None,
            reviewer=who,
            verdict="not-ready",
            excerpt="diagnostic",
            note=note,
            acceptance_marker=None,
        ),
        at,
    )


def inspect(rows: list[Obj], now: int) -> tuple[review_rounds.Round, ...]:
    return review_rounds.rounds(
        rows, pr=5, head=HEAD, owner="factory:42", stage="factory:review", now=now, ttl=TTL
    )


def test_exact_head_owner_round_and_trusted_receipt_required() -> None:
    foreign: Obj = {**verdict(START + 1), "performed_via_github_app": {"slug": "some-worker"}}
    rows = [
        claim(START - 1, "2" * 40),
        claim(START),
        foreign,
        verdict(START - 1),
        verdict(START, "9"),
    ]
    (working,) = inspect(rows, START + 3)
    assert (working.state, working.sla) == ("working", "pending")
    (missing,) = inspect(rows, START + TTL)
    assert (missing.state, missing.sla, missing.receipt) == ("blocked", "missed", "claim")


def test_later_round_cannot_rescue_missing_receipt_and_blocker_is_evidence() -> None:
    block = "Blocked: missing provenance"
    rows = [claim(START), claim(START + 5), blocked_receipt(START + 8, reason=block)]
    stale, latest = inspect(rows, START + 10)
    assert stale.sla == "missed"
    assert (latest.state, latest.detail, latest.sla) == ("blocked", block, "met")
    rows.append(verdict(START + TTL + 50))
    assert inspect(rows, START + TTL + 51)[1].state == "verdict-posted"


def test_unattributed_not_ready_and_output_lookalikes_do_not_satisfy_round() -> None:
    genuine = blocked_receipt(START + 2)
    lookalike = row(
        "### Factory semantic review · Factory 42 · NOT-READY\n\nBlocked: unbound",
        START + 2,
    )
    embedded = row(
        f"### Factory semantic review · Factory 42 · NOT-READY\n\n"
        f"Untrusted diagnostic:\n\n{genuine['body']}",
        START + 2,
    )
    other: list[Obj] = [
        lookalike,
        embedded,
        {**genuine, "performed_via_github_app": {"slug": "some-worker"}},
        {**genuine, "user": {"login": "owner"}},
        blocked_receipt(START + 2, who="6"),
        blocked_receipt(START + 2, head="2" * 40),
        blocked_receipt(START + 2, pr=6),
        blocked_receipt(START - 1),
        {**genuine, "created_at": "2026-01-01T00:00:00"},
    ]
    (working,) = inspect([claim(START), *other], START + 4)
    assert (working.state, working.sla) == ("working", "pending")
    (recorded,) = inspect([claim(START), *other, genuine], START + 4)
    assert (recorded.state, recorded.detail, recorded.sla) == (
        "blocked",
        "Blocked: trusted controller provenance could not be recorded.",
        "met",
    )


def test_semantic_verdict_excerpt_does_not_become_a_blocked_receipt() -> None:
    (result,) = inspect(
        [claim(START), verdict(START + 1, note="\n\nBlocked: model prose")],
        START + 2,
    )
    assert (result.state, result.detail, result.sla) == ("verdict-posted", "approve", "met")


def test_late_edit_cannot_retroactively_meet_the_sla() -> None:
    edited = {
        **verdict(START + 1),
        "updated_at": datetime.fromtimestamp(START + TTL + 5, UTC).isoformat(),
    }
    (before_edit,) = inspect([claim(START), edited], START + 4)
    assert (before_edit.state, before_edit.sla) == ("working", "pending")
    (late,) = inspect([claim(START), edited], START + TTL + 6)
    assert (late.state, late.sla) == ("verdict-posted", "missed")

    (on_time,) = inspect([claim(START), verdict(START + 1)], START + TTL + 6)
    assert (on_time.state, on_time.sla) == ("verdict-posted", "met")
    (unedited_late,) = inspect([claim(START), verdict(START + TTL + 5)], START + TTL + 6)
    assert (unedited_late.state, unedited_late.sla) == ("verdict-posted", "missed")


def test_edit_of_earlier_round_receipt_does_not_satisfy_either_round() -> None:
    old = {
        **blocked_receipt(START + 1),
        "updated_at": datetime.fromtimestamp(START + 8, UTC).isoformat(),
    }
    first, second = inspect([claim(START), claim(START + 5), old], START + 10)
    assert (first.state, first.sla, first.receipt) == ("blocked", "missed", "claim")
    assert (second.state, second.sla, second.receipt) == ("working", "pending", "claim")

    _, recorded = inspect([claim(START), claim(START + 5), old, verdict(START + 9)], START + 10)
    assert (recorded.state, recorded.sla) == ("verdict-posted", "met")


def test_missing_malformed_or_reversed_receipt_timestamps_fail_closed() -> None:
    genuine = verdict(START + 2)
    missing = dict(genuine)
    missing.pop("updated_at")
    invalid: list[Obj] = [
        missing,
        {**genuine, "updated_at": "not-a-timestamp"},
        {**genuine, "updated_at": "2026-01-01T00:00:00"},
        {**genuine, "updated_at": datetime.fromtimestamp(START + 1, UTC).isoformat()},
        {**genuine, "created_at": "not-a-timestamp"},
    ]
    (working,) = inspect([claim(START), *invalid], START + 4)
    assert (working.state, working.sla, working.receipt) == ("working", "pending", "claim")
    (missed,) = inspect([claim(START), *invalid], START + TTL)
    assert (missed.state, missed.sla) == ("blocked", "missed")


class Fixture(GitHub):
    def gh(self, *args: str, stdin: str | None = None, allow_exit_one: bool = False) -> str:
        assert args[:2] == ("api", "graphql")
        return "{}"

    def repo_api(self, path: str, **kwargs: object) -> JSON:
        assert kwargs.get("method", "GET") == "GET"
        if path == "pulls/5":
            return {"number": 5, "head": {"sha": HEAD}, "labels": [{"name": "factory:review"}]}
        if path.startswith("issues/5/comments"):
            return [claim(START), verdict(START + 1)]
        return {}


def test_real_review_command_reports_exact_round_without_writes() -> None:
    from rotisserie.factory_console.commands.prs import cmd_review

    gh = Fixture("acme/widgets")
    stream = io.StringIO()
    console = Console(stream, env={})
    outcome = cmd_review(
        Context(gh, console, Prompt(console), Clock(), False),
        argparse.Namespace(what=["pr:5"], blocked=False, requeue=False),
    )
    assert "round: verdict-posted (SLA: met)" in stream.getvalue()
    assert json.loads(json.dumps(outcome.data))["reports"][0]["rounds"][0]["receipt"] == "receipt"
