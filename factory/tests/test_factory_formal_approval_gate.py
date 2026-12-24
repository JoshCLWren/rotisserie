"""Formal APPROVED review on the exact head is the only merge-approval signal.

Labels never grant approval: the drain strips a stale ``factory:approved``
label, the merge authority denies without the formal reviewer's approval on
the exact head, and the drain wakes on formal approval events plus its
schedule sweep.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from types import SimpleNamespace

import factory_approval
import factory_merge_authority
import factory_merge_guard
import factory_outside_approval as outside
import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / ".github" / "scripts"
sys.path.insert(0, str(SCRIPTS))
ROOT = Path(__file__).resolve().parents[2]

HEAD = "a" * 40
OLD = "b" * 40
PR = 42


def review(
    state: str = "APPROVED",
    *,
    login: str = "RotisserieOven",
    commit: str = HEAD,
    at: str = "2026-12-19T00:00:00Z",
    body: str = "Approved on the exact head.",
) -> dict:
    return {
        "user": {"login": login},
        "state": state,
        "commit_id": commit,
        "submitted_at": at,
        "body": body,
        "html_url": f"https://github.com/acme/widgets/pull/{PR}#pullrequestreview-1",
    }


def test_formal_approval_requires_exact_head_and_reviewer() -> None:
    assert factory_approval.formal_approval([review()], head=HEAD, author_login="acme") is not None
    assert factory_approval.formal_approval(
        [review(commit=OLD)], head=HEAD, author_login="acme"
    ) is None
    assert factory_approval.formal_approval(
        [review(login="someone-else")], head=HEAD, author_login="acme"
    ) is None
    assert factory_approval.formal_approval(
        [review(state="COMMENTED")], head=HEAD, author_login="acme"
    ) is None


def test_later_change_request_on_same_head_supersedes_approval() -> None:
    rows = [
        review(at="2026-12-19T00:00:00Z"),
        review(state="CHANGES_REQUESTED", at="2026-12-19T01:00:00Z"),
    ]
    assert factory_approval.formal_approval(rows, head=HEAD, author_login="acme") is None
    rows.append(review(at="2026-12-19T02:00:00Z"))
    assert factory_approval.formal_approval(rows, head=HEAD, author_login="acme") is not None


def test_formal_reviewer_must_not_be_the_pr_author() -> None:
    rows = [review(login="acme")]
    assert (
        factory_approval.formal_approval(
            rows, head=HEAD, reviewer="acme", author_login="acme"
        )
        is None
    )
    assert (
        factory_approval.formal_approval(
            rows, head=HEAD, reviewer="acme", author_login="writer"
        ) is not None
    )


@pytest.mark.parametrize("author", [None, "", "  ", "null"])
def test_missing_author_cannot_prove_formal_review_independence(author: str | None) -> None:
    assert factory_approval.formal_approval(
        [review()], head=HEAD, author_login=author
    ) is None


def test_formal_rest_lookup_cannot_approve_without_author() -> None:
    def fetch(path: str) -> object:
        return [review()] if "/reviews?" in path else None

    assert not factory_approval.formal_head_approval("acme/widgets", PR, HEAD, fetch)


def test_formal_cli_lookup_cannot_approve_without_author() -> None:
    def gh(args: list[str]) -> str:
        if "/reviews?" in " ".join(args):
            return json.dumps({**review(), "login": "RotisserieOven"})
        return "null"

    assert not factory_approval.formal_approved_at_head("acme/widgets", PR, HEAD, gh=gh)


def test_formal_reviewer_env_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FACTORY_FORMAL_REVIEWER", "OvenBot")
    assert factory_approval.formal_reviewer() == "OvenBot"
    assert (
        factory_approval.formal_approval([review(login="OvenBot")], head=HEAD, author_login="acme")
        is not None
    )


def _outside_fetcher(reviews: list[dict]) -> outside.Fetch:
    pages = {
        f"pulls/{PR}": {
            "state": "open",
            "draft": False,
            "head": {"sha": HEAD},
            "commits": 1,
            "base": {"ref": "main"},
            "user": {"login": "acme"},
        },
        f"pulls/{PR}/reviews": reviews,
        f"issues/{PR}/comments": [],
        f"pulls/{PR}/commits": [{"sha": HEAD, "commit": {"message": "fix"}}],
    }

    def read(path: str) -> object:
        key = path.split("?", 1)[0]
        if "page=" in path and not path.endswith("page=1"):
            return []
        return pages.get(key)

    return read


def test_outside_evaluate_accepts_formal_approval_without_model_line() -> None:
    found = outside.evaluate(
        _outside_fetcher([review()]), PR, owner="acme", diff=None
    )
    assert found.approved, found.reason
    assert found.login == "RotisserieOven"


def test_outside_evaluate_rejects_formal_approval_on_old_head() -> None:
    found = outside.evaluate(
        _outside_fetcher([review(commit=OLD)]), PR, owner="acme", diff=None
    )
    assert not found.approved


def test_merge_authority_denies_without_formal_even_when_semantic_passes() -> None:
    controller = SimpleNamespace(
        REPO="acme/widgets",
        HEAD_RE=re.compile(r"^[0-9a-f]{40}$"),
        factory_merge_guard=factory_merge_guard,
        pr_json=lambda _n: {
            "state": "OPEN",
            "isDraft": False,
            "headRefOid": HEAD,
            "headRefName": "factory/1-2-x",
            "body": "",
            "labels": [{"name": "factory"}, {"name": "factory:ready"}],
            "author": {"login": "acme"},
        },
        labels_of=lambda pr: {label["name"] for label in pr["labels"]},
        outside_claim=lambda *_a: None,
        producer_worker_from_pr=lambda **_k: "1",
        review_comment_bodies=lambda _n: [],
        model_comment_bodies=lambda _n: [],
        _carry=SimpleNamespace(approval=lambda *_a, **_k: ({"9"}, [])),
        exact_head_provenance=lambda **_k: ({"1"}, True),
        review_eligibility=lambda *_a, **_k: SimpleNamespace(
            eligible=True, cleared_agents=(), reason="ok"
        ),
        head_has_authorized_approval=lambda **_k: True,
        _outside_approval=SimpleNamespace(
            authorization=lambda *_a, **_k: {"login": "RotisserieOven"}
        ),
        mechanical_merge_gate=lambda *_a, **_k: {"decision": "pass", "reason": "ok"},
        formal_head_approval=lambda *_a: False,
    )
    result = factory_merge_authority.evaluate(controller, PR, HEAD)
    assert result["authorized"] is False
    assert "formal reviewer APPROVED" in result["reason"]
    controller.formal_head_approval = lambda *_a: True
    result = factory_merge_authority.evaluate(controller, PR, HEAD)
    assert result["authorized"] is True
    assert result["formal_approval"] is True


def _strip_gh(formal: bool, calls: list[list[str]]):
    def gh(args: list[str]) -> str:
        calls.append(list(args))
        joined = " ".join(args)
        if "pulls?state=open" in joined:
            return "\n".join(
                json.dumps(row)
                for row in [
                    {
                        "number": PR,
                        "node_id": "PR_1",
                        "head_ref": "factory/1-2-x",
                        "head_sha": HEAD,
                        "labels": ["factory", "factory:approved"],
                        "mergeable": "MERGEABLE",
                        "auto_merge": False,
                    }
                ]
            )
        if "/reviews?" in joined:
            rows = [review()] if formal else []
            return "\n".join(
                json.dumps(
                    {
                        "login": r["user"]["login"],
                        "state": r["state"],
                        "commit_id": r["commit_id"],
                        "submitted_at": r["submitted_at"],
                    }
                )
                for r in rows
            )
        if f"pulls/{PR}" in joined and "reviews" not in joined:
            return "acme"
        return ""

    return gh


def test_strip_stale_approved_removes_label_without_formal_approval() -> None:
    calls: list[list[str]] = []
    result = factory_merge_guard.strip_stale_approved(
        "acme/widgets", gh=_strip_gh(False, calls)
    )
    assert [row["pr"] for row in result["stripped"]] == [PR]  # type: ignore[union-attr]
    assert any("--method" in call and "DELETE" in call for call in calls)


def test_strip_stale_approved_keeps_label_with_formal_approval() -> None:
    calls: list[list[str]] = []
    result = factory_merge_guard.strip_stale_approved(
        "acme/widgets", gh=_strip_gh(True, calls)
    )
    assert result["stripped"] == []
    assert [row["pr"] for row in result["kept"]] == [PR]  # type: ignore[union-attr]


def test_drain_caller_triggers_on_formal_approval_and_schedule() -> None:
    caller = (
        ROOT / "factory" / "install" / "callers" / "factory-ready-merge-drain.yml"
    ).read_text(encoding="utf-8")
    assert "pull_request_review:" in caller
    assert "schedule:" in caller
    reusable = (
        ROOT / ".github" / "workflows" / "factory-ready-merge-drain.yml"
    ).read_text(encoding="utf-8")
    assert "github.event.review.state == 'approved'" in reusable
    assert "RotisserieOven" in reusable


def test_drain_reusable_sweeps_promotion_and_strip_before_merging() -> None:
    reusable = (
        ROOT / ".github" / "workflows" / "factory-ready-merge-drain.yml"
    ).read_text(encoding="utf-8")
    strip_at = reusable.index("strip-stale-approved")
    sweep_at = reusable.index("factory_outside_approval.py sweep")
    merge_at = reusable.index("Drain exact-head ready factory PRs")
    assert strip_at < merge_at and sweep_at < merge_at


def test_reconciler_promote_step_accepts_formal_reviewer_sender() -> None:
    workflow = (
        ROOT / ".github" / "workflows" / "factory-issue-pr-state-reconciler.yml"
    ).read_text(encoding="utf-8")
    assert "github.event.sender.login == 'RotisserieOven'" in workflow


def _load_controller():
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "formal_gate_controller", SCRIPTS / "factory-review-controller.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_semantic_readers_do_not_read_reviews_only_formal_gate_does() -> None:
    import inspect

    module = _load_controller()
    assert "/reviews" not in inspect.getsource(module.review_comment_bodies)
    assert "/reviews" not in inspect.getsource(module.model_comment_bodies)
    assert "/reviews" not in inspect.getsource(module.authorize_ready)
    assert callable(module.formal_head_approval)


def test_merge_drain_merges_only_via_controller_authority() -> None:
    reusable = (
        ROOT / ".github" / "workflows" / "factory-ready-merge-drain.yml"
    ).read_text(encoding="utf-8")
    assert "authorized --pr" in reusable
    assert "gates --pr" not in reusable
    assert "factory-visibility" not in reusable
    assert "author_association" not in reusable



def _formal_history_fetch(pages: list[object]):
    def fetch(path: str) -> object:
        if "/reviews?" not in path:
            return {"user": {"login": "writer"}}
        page = int(path.rsplit("page=", 1)[1])
        return pages[page - 1] if page <= len(pages) else []

    return fetch


def _full_formal_page(start: int = 1) -> list[dict]:
    return [
        {**review(at="2026-12-19T00:00:00Z"), "id": index}
        for index in range(start, start + 100)
    ]


@pytest.mark.parametrize("later", [None, {}, "", [None], [{}]])
def test_formal_rest_approval_refuses_unreadable_later_page(later: object) -> None:
    fetch = _formal_history_fetch([_full_formal_page(), later])
    assert not factory_approval.formal_head_approval("acme/widgets", PR, HEAD, fetch)


def test_formal_rest_approval_refuses_history_past_page_cap() -> None:
    pages = [_full_formal_page(start) for start in range(1, 3001, 100)]
    veto = {**review("CHANGES_REQUESTED", at="2026-12-19T01:00:00Z"), "id": 3001}
    fetch = _formal_history_fetch([*pages, [veto]])
    assert not factory_approval.formal_head_approval("acme/widgets", PR, HEAD, fetch)


def test_formal_rest_approval_accepts_complete_history_and_respects_veto() -> None:
    pages = [_full_formal_page()]
    assert factory_approval.formal_head_approval(
        "acme/widgets", PR, HEAD, _formal_history_fetch([*pages, []])
    )
    veto = {**review("CHANGES_REQUESTED", at="2026-12-19T01:00:00Z"), "id": 101}
    assert not factory_approval.formal_head_approval(
        "acme/widgets", PR, HEAD, _formal_history_fetch([*pages, [veto]])
    )


def test_formal_rest_approval_refuses_duplicate_review_identity() -> None:
    fetch = _formal_history_fetch([_full_formal_page(), [_full_formal_page()[0]]])
    assert not factory_approval.formal_head_approval("acme/widgets", PR, HEAD, fetch)



def test_formal_rest_approval_cap_requires_empty_terminal_probe() -> None:
    pages = [_full_formal_page(start) for start in range(1, 3001, 100)]
    assert factory_approval.formal_head_approval(
        "acme/widgets", PR, HEAD, _formal_history_fetch([*pages, []])
    )
    assert not factory_approval.formal_head_approval(
        "acme/widgets", PR, HEAD, _formal_history_fetch([*pages, None])
    )


@pytest.mark.parametrize(
    "broken",
    [
        {"id": False},
        {"id": 0},
        {"user": None},
        {"user": {"login": ""}},
        {"state": "UNKNOWN"},
        {"commit_id": None},
        {"submitted_at": None},
    ],
)
def test_formal_rest_approval_rejects_malformed_review_record(broken: dict) -> None:
    incomplete = {**review("CHANGES_REQUESTED"), "id": 101, **broken}
    fetch = _formal_history_fetch([_full_formal_page(), [incomplete]])
    assert not factory_approval.formal_head_approval("acme/widgets", PR, HEAD, fetch)


def test_formal_rest_reader_accepts_pending_review_without_submission_time() -> None:
    pending = {**review("PENDING"), "id": 101, "submitted_at": None}
    fetch = _formal_history_fetch([_full_formal_page(), [pending]])
    assert factory_approval.formal_head_approval("acme/widgets", PR, HEAD, fetch)


@pytest.mark.parametrize(
    "stamp", [" ", "0", "2026-02-30T01:00:00Z", "2026-01-01T25:00:00Z"]
)
def test_formal_rest_reader_refuses_invalid_veto_timestamp(stamp: str) -> None:
    approval = {**review(), "id": 1}
    veto = {**review("CHANGES_REQUESTED", at=stamp), "id": 2}
    fetch = _formal_history_fetch([[approval, veto]])
    assert not factory_approval.formal_head_approval("acme/widgets", PR, HEAD, fetch)


def test_formal_rest_reader_ranks_valid_utc_submission_times() -> None:
    approval = {**review(at="2026-12-19T00:00:00Z"), "id": 1}
    veto = {**review("CHANGES_REQUESTED", at="2026-12-19T01:00:00Z"), "id": 2}
    renewed = {**review(at="2026-12-19T02:00:00Z"), "id": 3}
    assert not factory_approval.formal_head_approval(
        "acme/widgets", PR, HEAD, _formal_history_fetch([[veto, approval]])
    )
    assert factory_approval.formal_head_approval(
        "acme/widgets", PR, HEAD, _formal_history_fetch([[veto, renewed, approval]])
    )
