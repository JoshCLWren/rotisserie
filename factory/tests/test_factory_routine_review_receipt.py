"""The real routine dispatcher writes exact-head review receipts (#708)."""

from __future__ import annotations

import importlib.util
import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

from rotisserie.factory_console import runtime
from rotisserie.factory_console.service import review_rounds

START = 1700000000
HEAD = "a" * 40
WORKER = "42"
SCRIPTS = Path(__file__).resolve().parents[1] / ".github" / "scripts"


@pytest.fixture(scope="module")
def controller() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "factory_work_controller_routine_receipt", SCRIPTS / "factory-work-controller.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def harness(controller: ModuleType, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Ranked snapshot and external I/O boundaries only; dispatch and marker are real."""
    state: dict[str, Any] = {
        "candidates": [],
        "prs": [],
        "issues": [],
        "head": HEAD,
        "stage": "factory:review",
        "conflicted": False,
        "claims": [],
        "releases": [],
        "labels": [],
        "comments": [],
        "reviews": [],
    }
    monkeypatch.delenv("FACTORY_JEV_RANKING_FILE", raising=False)
    monkeypatch.setattr(controller, "dispatcher_identity_verified", lambda: True)
    monkeypatch.setattr(controller, "list_issues", lambda: state["issues"])
    monkeypatch.setattr(controller, "list_prs", lambda: state["prs"])
    monkeypatch.setattr(controller.factory_dispatch_holds, "stamp", lambda repo, prs, issues: prs)
    monkeypatch.setattr(controller.factory_dispatch_holds, "released", lambda *args: True)
    monkeypatch.setattr(controller, "load_no_diff_attempt_records", lambda **kw: [])
    monkeypatch.setattr(
        controller, "ready_pool", lambda *a, **kw: SimpleNamespace(candidates=state["candidates"])
    )
    monkeypatch.setattr(controller.factory_issue_intake_guard, "request_splits_gh", lambda *a: None)
    monkeypatch.setattr(controller, "resolve_review_head_contributors", lambda rows, prs: rows)
    # Keep order_candidates_for_worker, including independent review filtering, real.
    monkeypatch.setattr(controller, "candidate_is_live_executable", lambda c: True)
    monkeypatch.setattr(controller, "worker_has_active_lease", lambda worker: False)
    monkeypatch.setattr(controller, "target_still_unowned", lambda number: True)
    monkeypatch.setattr(controller, "target_owned_by", lambda number, owner: True)
    monkeypatch.setattr(controller, "issue_has_open_blocker", lambda n, **kw: False)
    monkeypatch.setattr(controller, "issue_excludes_worker_on_strike_retry", lambda *a: False)
    monkeypatch.setattr(controller, "target_json", lambda n: {"number": n, "state": "open"})
    monkeypatch.setattr(
        controller,
        "live_pr_state",
        lambda n: {
            "head": {"sha": state["head"]},
            "mergeable": not state["conflicted"],
            "mergeable_state": "DIRTY" if state["conflicted"] else "CLEAN",
            "labels": [{"name": name} for name in ("factory", "factory:unowned", state["stage"])],
        },
    )
    def read(args: list[str], **kw: Any) -> Any:
        # Model only the exact external review reads; both approval and
        # change-request guards remain real in this controller harness.
        pull = f"repos/{controller.REPO}/pulls/5"
        if args == ["api", f"{pull}/reviews?per_page=100&page=1"]:
            return state["reviews"]
        if args == ["api", pull]:
            return {"user": {"login": "producer"}}
        assert args == ["api", "--paginate", "--slurp", f"{pull}/reviews?per_page=100"]
        return [state["reviews"]]

    monkeypatch.setattr(controller, "gh_json", read)

    def acquire(repo: str, worker: str, numbers: list[int], ttl: int, **kw: Any) -> str:
        state["claims"].append((repo, worker, numbers, ttl))
        return "claim-uuid"

    monkeypatch.setattr(controller, "acquire_lease", acquire)
    monkeypatch.setattr(controller, "release_lease", lambda *a: state["releases"].append(a))
    monkeypatch.setattr(
        controller, "worker_claim", lambda *a, **kw: ("claim-uuid", state["claims"][-1][2])
    )
    monkeypatch.setattr(
        controller,
        "replace_factory_labels",
        lambda n, o, s=None, **kw: state["labels"].append((n, o, s)) or True,
    )
    monkeypatch.setattr(controller, "time", SimpleNamespace(time=lambda: START))

    def comment(args: list[str], **kw: Any) -> str:
        assert args[:2] == ["issue", "comment"] and args[-2] == "--body"
        policy = runtime.module("factory_review_policy")
        state["comments"].append(
            {
                "user": {"login": policy.TRUSTED_COMMENT_LOGIN},
                "body": args[-1],
                "created_at": datetime.fromtimestamp(START, UTC).isoformat(),
                "updated_at": datetime.fromtimestamp(START, UTC).isoformat(),
                "html_url": "claim",
            }
        )
        return ""

    monkeypatch.setattr(controller, "run_gh", comment)
    return state


def candidate(
    controller: ModuleType,
    h: dict[str, Any],
    *,
    stage: str = "factory:review",
    conflicted: bool = False,
    linked: int | None = None,
    producer: str = "99",
) -> Any:
    item = controller.Candidate(
        "pr",
        5,
        3,
        0,
        "2026-10-30T12:00:00Z",
        stage=stage,
        conflicted=conflicted,
        linked_issue=linked,
        producer_worker=producer,
        head_contributors=frozenset({producer}),
    )
    h["candidates"] = [item]
    h["prs"] = [{"number": 5, "headRefOid": HEAD}]
    h["stage"], h["conflicted"] = stage, conflicted
    return item


def inspect(h: dict[str, Any], *, head: str = HEAD, now: int = START + 5):
    return review_rounds.rounds(
        h["comments"],
        pr=5,
        head=head,
        owner=f"factory:{WORKER}",
        stage="factory:review",
        now=now,
        ttl=60,
    )


def test_routine_dispatch_receipt_reaches_exact_head_review_round(controller, harness) -> None:
    item = candidate(controller, harness, linked=4)
    assert controller.assign_from_pool(WORKER, batch_reconciled=True) == item
    assert [claim[2] for claim in harness["claims"]] == [[4, 5]]
    issue_marker, pr_marker = (comment["body"] for comment in harness["comments"])
    assert issue_marker.endswith(f":issue-4:{WORKER}:{START} -->")
    assert f":pr-5:{WORKER}:{START}:source=deterministic:action=review:head={HEAD} -->" in pr_marker
    (round_,) = inspect(harness)
    assert (round_.worker, round_.state, round_.sla) == (WORKER, "working", "pending")
    (historical,) = inspect(harness, head="b" * 40)
    assert (historical.worker, historical.head) == (WORKER, HEAD)
    assert (historical.state, historical.sla) == ("unknown", "unknown")
    assert historical.receipt == "claim"
    (historical_late,) = inspect(harness, head="b" * 40, now=START + 60)
    assert (historical_late.state, historical_late.sla) == ("unknown", "missed")
    (late,) = inspect(harness, now=START + 60)
    assert (late.state, late.sla) == ("blocked", "missed")
    policy = runtime.module("factory_review_policy")
    harness["comments"].append(
        {
            "user": {"login": policy.TRUSTED_COMMENT_LOGIN},
            "body": policy.review_marker(
                pr=5, head=HEAD, reviewer=WORKER, producer="99", verdict="approve"
            ),
            "created_at": datetime.fromtimestamp(START + 10, UTC).isoformat(),
            "updated_at": datetime.fromtimestamp(START + 10, UTC).isoformat(),
            "html_url": "verdict",
        }
    )
    (done,) = inspect(harness, now=START + 11)
    assert (done.state, done.sla, done.receipt) == ("verdict-posted", "met", "verdict")


@pytest.mark.parametrize(
    ("stage", "conflicted", "action"),
    [
        ("factory:ci", False, "ci-repair"),
        ("factory:changes-requested", False, "review-findings"),
        ("factory:review", True, "merge-conflict"),
    ],
)
def test_routine_repairs_do_not_become_review_rounds(
    controller, harness, stage, conflicted, action
) -> None:
    item = candidate(controller, harness, stage=stage, conflicted=conflicted)
    assert controller.assign_from_pool(WORKER, batch_reconciled=True) == item
    assert (
        f":source=deterministic:action={action}:head={HEAD} -->" in harness["comments"][0]["body"]
    )
    assert inspect(harness) == ()


@pytest.mark.parametrize(("field", "value"), [("head", "b" * 40), ("stage", "factory:ci")])
def test_changed_live_head_or_action_refuses_routine_claim(
    controller, harness, field, value
) -> None:
    candidate(controller, harness)
    harness[field] = value
    assert controller.assign_from_pool(WORKER, batch_reconciled=True) is None
    assert not harness["labels"] and not harness["comments"]
    assert harness["releases"] == [(controller.REPO, WORKER, "claim-uuid", "claim-rollback")]


@pytest.mark.parametrize(("field", "value"), [("head", "b" * 40), ("stage", "factory:ci")])
def test_paired_stale_decision_writes_no_labels_or_markers(
    controller, harness, field, value
) -> None:
    candidate(controller, harness, linked=4)
    harness[field] = value
    assert controller.assign_from_pool(WORKER, batch_reconciled=True) is None
    assert not harness["labels"] and not harness["comments"]
    assert harness["releases"] == [(controller.REPO, WORKER, "claim-uuid", "claim-rollback")]


@pytest.mark.parametrize(("field", "value"), [("head", "b" * 40), ("stage", "factory:ci")])
def test_paired_decision_revalidates_after_linked_label_write(
    controller, harness, monkeypatch, field, value
) -> None:
    candidate(controller, harness, linked=4)
    replace = controller.replace_factory_labels

    def drift(number, owner, stage=None, **kwargs):
        result = replace(number, owner, stage, **kwargs)
        if number == 4 and owner == f"factory:{WORKER}":
            harness[field] = value
        return result

    monkeypatch.setattr(controller, "replace_factory_labels", drift)
    assert controller.assign_from_pool(WORKER, batch_reconciled=True) is None
    assert harness["labels"] == [(4, f"factory:{WORKER}", None), (4, "factory:unowned", None)]
    assert not harness["comments"]
    assert harness["releases"] == [(controller.REPO, WORKER, "claim-uuid", "claim-rollback")]


@pytest.mark.parametrize("outcome", ["absent", "unknown"])
def test_paired_ambiguous_second_write_keeps_lease_without_marker(
    controller, harness, monkeypatch, outcome
) -> None:
    candidate(controller, harness, linked=4)
    replace = controller.replace_factory_labels

    def ambiguous(number, owner, stage=None):
        if number == 5:
            raise controller.claim_labels.UncertainClaimPut(number, owner, {owner})
        return replace(number, owner, stage)

    monkeypatch.setattr(controller, "replace_factory_labels", ambiguous)
    monkeypatch.setattr(controller.claim_labels, "readback", lambda *args: outcome)
    assert controller.assign_from_pool(WORKER, batch_reconciled=True) is None
    assert harness["labels"] == [(4, f"factory:{WORKER}", None)]
    assert not harness["comments"] and not harness["releases"]


def test_paired_markers_wait_for_both_verified_label_writes(
    controller, harness, monkeypatch
) -> None:
    item = candidate(controller, harness, linked=4)
    comment = controller.run_gh

    def confirmed_comment(args, **kwargs):
        assert harness["labels"] == [(4, f"factory:{WORKER}", None), (5, f"factory:{WORKER}", None)]
        return comment(args, **kwargs)

    monkeypatch.setattr(controller, "run_gh", confirmed_comment)
    assert controller.assign_from_pool(WORKER, batch_reconciled=True) == item
    assert len(harness["comments"]) == 2


def test_paired_receipt_is_not_published_after_final_head_moves(
    controller, harness, monkeypatch
) -> None:
    candidate(controller, harness, linked=4)
    replace = controller.replace_factory_labels

    def drift(number, owner, stage=None, **kwargs):
        result = replace(number, owner, stage, **kwargs)
        if number == 5 and owner == f"factory:{WORKER}":
            harness["head"] = "b" * 40
        return result

    monkeypatch.setattr(controller, "replace_factory_labels", drift)
    assert controller.assign_from_pool(WORKER, batch_reconciled=True) is None
    assert harness["labels"] == [
        (4, f"factory:{WORKER}", None),
        (5, f"factory:{WORKER}", None),
        (4, "factory:unowned", None),
        (5, "factory:unowned", None),
    ]
    assert not harness["comments"]
    assert harness["releases"] == [(controller.REPO, WORKER, "claim-uuid", "claim-rollback")]


def test_paired_receipt_failure_retains_bounded_custody(controller, harness, monkeypatch) -> None:
    candidate(controller, harness, linked=4)

    def unavailable(*args, **kwargs):
        raise RuntimeError("synthetic receipt outage")

    monkeypatch.setattr(controller, "run_gh", unavailable)
    assert controller.assign_from_pool(WORKER, batch_reconciled=True) is None
    assert harness["labels"] == [(4, f"factory:{WORKER}", None), (5, f"factory:{WORKER}", None)]
    assert not harness["comments"] and not harness["releases"]


def test_paired_newer_token_prevents_receipt_or_rollback(controller, harness, monkeypatch) -> None:
    candidate(controller, harness, linked=4)
    monkeypatch.setattr(controller, "worker_claim", lambda *a, **kw: ("successor-uuid", [4, 5]))
    assert controller.assign_from_pool(WORKER, batch_reconciled=True) is None
    assert harness["labels"] == [(4, f"factory:{WORKER}", None), (5, f"factory:{WORKER}", None)]
    assert not harness["comments"] and not harness["releases"]


@pytest.mark.parametrize("when", ["linked", "final"])
@pytest.mark.parametrize("custody", ["successor", "unreadable"])
def test_stale_paired_rollback_never_cleans_up_a_successor_or_unknown_claim(
    controller, harness, monkeypatch, when, custody
) -> None:
    candidate(controller, harness, linked=4)
    replace = controller.replace_factory_labels
    live = controller.live_pr_state
    moved = False

    def worker_claim(*args, **kwargs):
        if moved:
            if custody == "unreadable":
                raise RuntimeError("synthetic store outage")
            return "successor-uuid", [4, 5]
        return "claim-uuid", [4, 5]

    def drift(number, owner, stage=None, **kwargs):
        nonlocal moved
        result = replace(number, owner, stage, **kwargs)
        if when == "linked" and number == 4 and owner == f"factory:{WORKER}":
            harness["head"] = "b" * 40
            moved = True
        return result

    def final_drift(number):
        nonlocal moved
        # Final verification reads the old token first, then reads PR state.
        if when == "final" and len(harness["labels"]) == 2:
            harness["head"] = "b" * 40
            moved = True
        return live(number)

    monkeypatch.setattr(controller, "replace_factory_labels", drift)
    monkeypatch.setattr(controller, "worker_claim", worker_claim)
    monkeypatch.setattr(controller, "live_pr_state", final_drift)
    assert controller.assign_from_pool(WORKER, batch_reconciled=True) is None
    expected = [(4, f"factory:{WORKER}", None)]
    if when == "final":
        expected.append((5, f"factory:{WORKER}", None))
    assert harness["labels"] == expected
    assert not harness["comments"] and not harness["releases"]


def test_unverified_ranked_head_is_not_fabricated(controller, harness) -> None:
    candidate(controller, harness)
    harness["prs"][0]["headRefOid"] = ""
    assert controller.assign_from_pool(WORKER, batch_reconciled=True) is None
    assert not harness["claims"] and not harness["comments"]


def test_independence_filter_still_excludes_the_contributor(controller, harness) -> None:
    candidate(controller, harness, producer=WORKER)
    assert controller.assign_from_pool(WORKER, batch_reconciled=True) is None
    assert not harness["claims"] and not harness["comments"]


def test_routine_issue_marker_is_unchanged(controller, harness) -> None:
    item = controller.Candidate("issue", 4, 3, 0, "2026-10-30T12:00:00Z")
    harness["candidates"] = [item]
    assert controller.assign_from_pool(WORKER, batch_reconciled=True) == item
    assert harness["comments"][0]["body"].endswith(f":issue-4:{WORKER}:{START} -->")
    assert inspect(harness) == ()


def test_targeted_manual_marker_is_unchanged(controller, harness) -> None:
    item = candidate(controller, harness)
    assert controller.assign_from_pool(WORKER, target=("pr", 5), batch_reconciled=True) == item
    assert harness["comments"][0]["body"].endswith(f":pr-5:{WORKER}:{START}:source=manual -->")
    assert inspect(harness) == ()


def test_operator_forced_pool_marker_remains_legacy(controller, harness) -> None:
    item = candidate(controller, harness)
    assert controller.assign_from_pool(WORKER, operator_force=True, batch_reconciled=True) == item
    assert harness["comments"][0]["body"].endswith(f":pr-5:{WORKER}:{START} -->")
    assert inspect(harness) == ()


@pytest.mark.parametrize("valid_alternate", [True, False])
def test_stale_jev_choice_reselects_only_exact_canonical_head(
    controller, harness, tmp_path, monkeypatch, valid_alternate
) -> None:
    first = candidate(controller, harness)
    second = controller.Candidate("pr", 6, 3, 0, "2026-10-31T12:00:00Z", stage="factory:ci")
    harness["candidates"] = [first, second]
    harness["prs"].append({"number": 6, "headRefOid": "b" * 40})
    selection = tmp_path / "jev.json"
    selection.write_text(
        json.dumps(
            {
                "surface": "pr-completion",
                "status": "chosen",
                "chosen": "pr-6",
                "baseline": ["pr-5", "pr-6"],
                "action_map": {"pr-6": {"pr": 6, "action": "ci-repair", "head": "b" * 40}},
            }
        )
    )
    monkeypatch.setenv("FACTORY_JEV_RANKING_FILE", str(selection))
    monkeypatch.setattr(
        controller,
        "live_pr_state",
        lambda n: {
            "head": {"sha": (HEAD if valid_alternate else "d" * 40) if n == 5 else "c" * 40},
            "mergeable": True,
            "mergeable_state": "CLEAN",
            "labels": [{"name": "factory:review" if n == 5 else "factory:ci"}],
        },
    )
    selected = controller.assign_from_pool(WORKER, batch_reconciled=True)
    assert harness["claims"][0][2] == [6]  # The promoted Jev choice really reached the lease.
    assert harness["releases"][0] == (controller.REPO, WORKER, "claim-uuid", "claim-rollback")
    if valid_alternate:
        assert selected == first and [n for n, *_ in harness["labels"]] == [5]
        assert len(harness["comments"]) == 1
        assert (
            f":source=deterministic:action=review:head={HEAD} -->" in harness["comments"][0]["body"]
        )
    else:
        assert selected is None and not harness["labels"] and not harness["comments"]
        assert [claim[2] for claim in harness["claims"]] == [[6], [5], [6]]
        assert len(harness["releases"]) == 3


@pytest.mark.parametrize(
    ("review_head", "app", "stage", "conflicted", "held"),
    [
        (HEAD, None, "factory:review", False, True),
        ("b" * 40, None, "factory:review", False, False),
        (HEAD, {"slug": "worker-app"}, "factory:review", False, False),
        (HEAD, None, "factory:changes-requested", False, False),
        (HEAD, None, "factory:review", True, False),
    ],
)
def test_exact_review_evidence_holds_only_redundant_review(
    controller, harness, review_head, app, stage, conflicted, held
) -> None:
    item = candidate(controller, harness, linked=4, stage=stage, conflicted=conflicted)
    harness["reviews"] = [{
        "user": {"login": "RotisserieOven"},
        "author_association": "MEMBER",
        "performed_via_github_app": app,
        "state": "CHANGES_REQUESTED",
        "commit_id": review_head,
    }]
    result = controller.assign_from_pool(WORKER, batch_reconciled=True)
    if held:
        assert result is None
        assert harness["labels"] == [(4, f"factory:{WORKER}", None), (4, "factory:unowned", None)]
        assert not harness["comments"]
        assert harness["releases"] == [(controller.REPO, WORKER, "claim-uuid", "claim-rollback")]
    else:
        assert result == item
        assert len(harness["comments"]) == 2
        assert not harness["releases"]
