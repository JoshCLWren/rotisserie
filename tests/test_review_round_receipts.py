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
    rows = [claim(START), claim(START + 5), verdict(START + 8, note=f"\n\n{block}")]
    stale, latest = inspect(rows, START + 10)
    assert stale.sla == "missed"
    assert (latest.state, latest.detail, latest.sla) == ("blocked", block, "met")
    rows.append(verdict(START + TTL + 50))
    assert inspect(rows, START + TTL + 51)[1].state == "verdict-posted"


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
