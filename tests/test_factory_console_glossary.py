"""``baste glossary`` and ``baste disposition``: plain words for factory labels.

The label-family fixture below was derived by grepping the repo for
``factory:``, ``ralph-``, ``via:`` and ``agent:`` label constructions; every
family must have a glossary entry. Disposition cases cover the pure builder
(no fetch) and both fetch forms through a fake GitHub.
"""

from __future__ import annotations

import argparse
import io
import json
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

import pytest

from rotisserie.factory_console import commands
from rotisserie.factory_console.commands import entry
from rotisserie.factory_console.github import GitHub
from rotisserie.factory_console.service import disposition, glossary
from rotisserie.factory_console.tracker import Clock

# Every label family found by grepping src/, factory/ and tests/ for
# 'factory:', 'ralph-', 'via:' and 'agent:' constructions (worker numbers and
# agent names are patterns, listed once).
LABEL_FAMILIES = {
    "factory",
    "factory:building",
    "factory:review",
    "factory:changes-requested",
    "factory:ci",
    "factory:ready",
    "factory:blocked",
    "factory:approved",
    "factory:merge-conflict",
    "factory:available",
    "factory:claimed",
    "factory:claim-rejected",
    "factory:override",
    "factory:parked",
    "factory:needs-split",
    "factory:gate-rejected",
    "factory:duplicate",
    "factory:cooling",
    "factory:incident-work",
    "factory:split-user-bug",
    "factory:incident",
    "factory:allow-self-review",
    "factory:migration-wait",
    "factory:unowned",
    "factory:local",
    "factory:<worker id>",
    "agent:*",
    "via:*",
    "ralph-status:blocked",
    "ralph-status:done",
    "ralph-status:*",
    "ralph-priority:critical",
    "ralph-priority:high",
    "ralph-priority:medium",
    "ralph-priority:low",
    "priority:P0",
    "wontfix",
    "invalid",
    "duplicate",
    "epic",
    "prd",
    "umbrella",
    "tracking",
    "main-breakage",
    "deploy-fix",
    "user-reported",
    "bug",
    "e2e-discovered",
    "infrastructure",
}

# The factory terms a reader meets in skills and policy docs (jargon audit).
AUDIT_TERMS = {
    "lane",
    "hold",
    "baste",
    "heartbeat",
    "eligible",
    "preflight",
    "self-hosted",
    "exact-head",
    "receipt",
    "gate",
    "conductor",
    "drain",
    "store",
    "frontier",
    "intake",
    "sweep",
    "wakeup",
    "enrollment",
    "fenced",
    "churn",
    "andon",
    "watchdog",
    "in flight",
    "semantic strike",
    "resume packet",
    "hand-back",
    "backpressure",
    "backoff",
    "benched",
    "cooling",
    "quarantined",
    "adopter",
    "slot map",
    "port slot",
    "claim",
    "claimed",
    "unclaimed",
    "lease",
    "release",
    "settle",
}


def test_glossary_covers_every_label_family_and_audit_term() -> None:
    keys = set(glossary.all_keys())
    assert LABEL_FAMILIES <= keys, sorted(LABEL_FAMILIES - keys)
    assert AUDIT_TERMS <= keys, sorted(AUDIT_TERMS - keys)


def test_glossary_groups_in_fixed_order() -> None:
    assert list(glossary.grouped()) == [
        "Labels & disposition",
        "Claims & ownership",
        "Reviews & merges",
        "System parts",
    ]


def test_glossary_lookup_patterns_and_short_forms() -> None:
    assert glossary.lookup_term("factory:41").term == "factory:<worker id>"  # type: ignore[union-attr]
    assert glossary.lookup_term("agent:claude-wexr").term == "agent:*"  # type: ignore[union-attr]
    assert glossary.lookup_term("via:opencode-free").term == "via:*"  # type: ignore[union-attr]
    assert glossary.lookup_term("building").term == "factory:building"  # type: ignore[union-attr]
    assert glossary.lookup_term("unclaimed").term == "unclaimed"  # type: ignore[union-attr]
    assert glossary.lookup_term("LANE").term == "lane"  # type: ignore[union-attr]


def test_approved_is_defined_honestly() -> None:
    entry_found = glossary.lookup_term("factory:approved")
    assert entry_found is not None
    assert "never grants a merge" in entry_found.detail
    formal = glossary.lookup_term("formal approval")
    assert formal is not None
    assert "never by itself authorizes a merge" in formal.definition


def test_unknown_term_gets_closest_matches() -> None:
    assert glossary.lookup_term("buiding") is None
    assert glossary.suggestions("buiding")[0] == "factory:building"
    assert glossary.suggestions("reciept")[0] == "receipt"


@pytest.mark.parametrize(
    ("labels", "kwargs", "expected"),
    [
        (
            [],
            {},
            "The labels say no label names a worker for this item. "
            "Next, the labels do not say what happens next.",
        ),
        (
            ["factory", "factory:7", "factory:building"],
            {},
            "The labels say factory worker 7 claimed this item. "
            "A factory worker makes this item now. "
            "Next, the worker finishes this step.",
        ),
        (
            ["factory", "factory:claimed", "factory:building"],
            {},
            "The labels say a worker claimed this item. "
            "The status comment names the worker. "
            "A factory worker makes this item now. "
            "Next, the worker who claimed this item holds the next step.",
        ),
        (
            ["factory", "factory:unowned", "factory:ready", "factory:approved"],
            {"review_decision": "REVIEW_REQUIRED"},
            "The labels say no worker claimed this item. "
            "All required checks passed on the current commit. "
            "Next, the serialized merge runner merges this item. "
            "Warning: this item has the label factory:approved. "
            "No formal review approval exists for the current commit. "
            "The label alone does not authorize a merge.",
        ),
        (
            ["factory", "factory:review", "factory:parked"],
            {},
            "The labels say no label names a worker for this item. "
            "A reviewer who did not write the code must review the current commit. "
            "This item is paused. "
            "Next, a person must add a new commit, approve an override, "
            "or claim this item before work starts.",
        ),
    ],
)
def test_disposition_sentences(labels: list[str], kwargs: dict[str, Any], expected: str) -> None:
    assert disposition.sentence(labels, kind="pr", **kwargs) == expected


def test_disposition_approved_match_and_unknown_decision() -> None:
    labels = ["factory:ready", "factory:approved"]
    matched = disposition.sentence(labels, review_decision="APPROVED")
    assert "matches a formal APPROVED review on the current commit" in matched
    unknown = disposition.sentence(labels)
    assert "only a marker" in unknown and "warning" not in unknown


def test_disposition_blockers_are_label_signals_only() -> None:
    text = disposition.sentence(["factory:merge-conflict", "factory:ci"])
    assert "A conflict with main blocks this item." in text
    assert "checks are red" not in text and "failing" not in text
    blocked = disposition.sentence(["factory:blocked"])
    assert "The label factory:blocked blocks this item." in blocked


def test_disposition_closed_item() -> None:
    text = disposition.sentence(["factory:building"], kind="issue", closed=True)
    assert text == (
        "The labels say this issue is closed. The factory sends no worker to this item."
    )


def run_cli(
    monkeypatch: pytest.MonkeyPatch, argv: list[str], answers: dict[str, str]
) -> tuple[int, str, list[list[str]]]:
    calls: list[list[str]] = []

    def github_run(self: GitHub, args: Sequence[str], **_: object) -> str:
        calls.append(list(args))
        key = str(args[-1]) if args[0] == "api" else args[0]
        return answers.get(key, "[]")

    monkeypatch.setattr(GitHub, "_run", github_run)
    parser = argparse.ArgumentParser()
    commands.add_parser(parser.add_subparsers(dest="command"))
    stdout = io.StringIO()
    code = commands.main(
        parser.parse_args(["factory", *argv]),
        env={"FACTORY_REPO": "acme/widgets"},
        stdout=stdout,
        clock=Clock(now=lambda: datetime(2026, 12, 19, tzinfo=UTC)),
    )
    return code, stdout.getvalue(), calls


def test_help_lists_both_commands() -> None:
    text = entry._help_text()
    assert "baste glossary [TERM]" in text
    assert "baste disposition" in text
    root = argparse.ArgumentParser()
    commands.add_parser(root.add_subparsers(dest="command"))
    factory_action: Any = next(
        action for action in root._actions if isinstance(action, argparse._SubParsersAction)
    )
    factory = factory_action.choices["factory"]
    names_action: Any = next(
        action for action in factory._actions if isinstance(action, argparse._SubParsersAction)
    )
    assert "glossary" in names_action.choices and "disposition" in names_action.choices


def test_glossary_cli_all_terms_and_one_term(monkeypatch: pytest.MonkeyPatch) -> None:
    code, out, calls = run_cli(monkeypatch, ["glossary"], {})
    assert code == 0 and calls == []
    for heading in glossary.CATEGORIES:
        assert heading in out
    assert "factory:parked:" in out and "never grants a merge" in out

    code, out, calls = run_cli(monkeypatch, ["glossary", "lane"], {})
    assert code == 0 and calls == []
    assert "A lane is 1 worker session" in out and "factory:parked:" not in out

    code, out, _ = run_cli(monkeypatch, ["glossary", "factory:approved"], {})
    assert code == 0 and "never grants a merge" in out


def test_glossary_cli_unknown_term_exits_nonzero_with_suggestion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    code, out, calls = run_cli(monkeypatch, ["glossary", "buiding"], {})
    assert code != 0 and calls == []
    assert "No glossary entry for 'buiding'" in out
    assert "factory:building" in out


def test_disposition_labels_form_is_pure(monkeypatch: pytest.MonkeyPatch) -> None:
    code, out, calls = run_cli(
        monkeypatch,
        ["disposition", "--labels", "factory:7, factory:building", "--json"],
        {},
    )
    assert code == 0 and calls == []
    data = json.loads(out)
    assert data["sentence"] == (
        "The labels say factory worker 7 claimed this item. "
        "A factory worker makes this item now. "
        "Next, the worker finishes this step."
    )
    assert data["labels"] == ["factory:7", "factory:building"]


PR_VIEW = json.dumps(
    {
        "title": "Fix the queue",
        "state": "OPEN",
        "headRefOid": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
        "reviewDecision": "REVIEW_REQUIRED",
        "labels": [
            {"name": n} for n in ("factory", "factory:unowned", "factory:ready", "factory:approved")
        ],
    }
)


def test_disposition_pr_fetch_warns_on_approved_mismatch(monkeypatch: pytest.MonkeyPatch) -> None:
    code, out, calls = run_cli(
        monkeypatch,
        ["disposition", "--pr", "5963", "--json"],
        {"pr": PR_VIEW, "repos/acme/widgets/pulls/5963/reviews": "[]"},
    )
    assert code == 0 and calls and calls[0][:2] == ["pr", "view"]
    data = json.loads(out)
    assert data["target"] == "pr:5963"
    assert data["head"] == "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    assert data["review_decision"] == ""
    assert "Warning: this item has the label factory:approved." in data["sentence"]
    assert "The label alone does not authorize a merge." in data["sentence"]


def test_disposition_pr_fetch_approval_on_current_head_counts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    head = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
    pr = json.dumps(
        {
            "title": "Fix the queue",
            "state": "OPEN",
            "headRefOid": head,
            "reviewDecision": "APPROVED",
            "labels": [
                {"name": n}
                for n in ("factory", "factory:unowned", "factory:ready", "factory:approved")
            ],
        }
    )
    reviews = json.dumps(
        [[{"state": "APPROVED", "commit_id": head, "user": {"login": "reviewer-a"}}]]
    )
    code, out, calls = run_cli(
        monkeypatch,
        ["disposition", "--pr", "77", "--json"],
        {"pr": pr, "repos/acme/widgets/pulls/77/reviews": reviews},
    )
    assert code == 0
    assert any(c[0] == "api" and str(c[-1]).endswith("/pulls/77/reviews") for c in calls)
    data = json.loads(out)
    assert data["head"] == head
    assert data["review_decision"] == "APPROVED"
    assert "matches a formal APPROVED review on the current commit" in data["sentence"]
    assert "Warning:" not in data["sentence"]


def test_disposition_pr_fetch_stale_approval_does_not_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    head = "cccccccccccccccccccccccccccccccccccccccc"
    old = "dddddddddddddddddddddddddddddddddddddddd"
    pr = json.dumps(
        {
            "title": "Fix the queue",
            "state": "OPEN",
            "headRefOid": head,
            "reviewDecision": "APPROVED",
            "labels": [
                {"name": n}
                for n in ("factory", "factory:unowned", "factory:ready", "factory:approved")
            ],
        }
    )
    # Approval exists, but on a superseded head — must NOT suppress the warning.
    reviews = json.dumps(
        [[{"state": "APPROVED", "commit_id": old, "user": {"login": "reviewer-a"}}]]
    )
    code, out, _ = run_cli(
        monkeypatch,
        ["disposition", "--pr", "88", "--json"],
        {"pr": pr, "repos/acme/widgets/pulls/88/reviews": reviews},
    )
    assert code == 0
    data = json.loads(out)
    assert data["head"] == head
    assert data["review_decision"] == ""
    assert "Warning: this item has the label factory:approved." in data["sentence"]
    assert "No formal review approval exists for the current commit." in data["sentence"]
    assert "The label alone does not authorize a merge." in data["sentence"]


def test_disposition_issue_fetch_sets_no_review_decision(monkeypatch: pytest.MonkeyPatch) -> None:
    item = json.dumps(
        {
            "title": "Broken thing",
            "state": "open",
            "labels": [{"name": n} for n in ("factory", "factory:review", "factory:parked")],
        }
    )
    code, out, _ = run_cli(
        monkeypatch,
        ["disposition", "--issue", "123", "--json"],
        {"repos/acme/widgets/issues/123": item},
    )
    assert code == 0
    data = json.loads(out)
    assert data["target"] == "issue:123" and data["review_decision"] is None
    assert "This item is paused." in data["sentence"]
