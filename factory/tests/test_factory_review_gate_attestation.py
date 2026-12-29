"""Author attestation, issue linkage and provenance reconciliation."""
from __future__ import annotations

from typing import Any
import pytest
from pytest import MonkeyPatch

from tests.review_gate_support import (
    REVIEWED_HEAD,
    agent_model_author_marker,
    head_contributor_marker,
    head_has_authorized_approval,
    head_has_cross_model_review,
    load_review_controller,
)

pytestmark = pytest.mark.usefixtures("passthrough_line_review")

@pytest.mark.parametrize(
    ("case", "pr_author", "labels", "commit_author", "commit_committer", "message", "expected"),
    [
        (
            "local-agent-head",
            "acme",
            ["factory"],
            None,
            None,
            "Fix behavior\n\nModel: opencode/mimo-v2.6-flash-free",
            ("opencode-mimo-v2.6-flash-free", "interactive-acme"),
        ),
        (
            "numbered-factory-branch",
            "acme",
            ["factory"],
            "github-actions[bot]",
            "github-actions[bot]",
            "Merge branch 'main' into factory/58-3463-catalog-free",
            ("human", "interactive-acme"),
        ),
        (
            "owner-commit",
            "acme",
            ["factory"],
            "acme",
            None,
            "Fix bug",
            ("human", "interactive-acme"),
        ),
        (
            "contributor-head",
            "first-timer",
            ["factory"],
            "first-timer",
            "first-timer",
            "Fix bug",
            ("human", "interactive-first-timer"),
        ),
        (
            "contributor-web-edit",
            "first-timer",
            ["factory"],
            "first-timer",
            "web-flow",
            "Fix bug",
            ("human", "interactive-first-timer"),
        ),
        (
            "contributor-unknown-author",
            "first-timer",
            ["factory"],
            None,
            None,
            "Fix bug",
            ("human", "interactive-first-timer"),
        ),
        (
            "contributor-foreign-committer",
            "first-timer",
            ["factory"],
            "first-timer",
            "other-person",
            "Fix bug",
            None,
        ),
        (
            "fork-author",
            "intruder",
            ["factory"],
            "acme",
            None,
            "Fix bug\n\nModel: cursor-grok-4.6",
            None,
        ),
        (
            "foreign-commit",
            "acme",
            ["factory"],
            "opencode-free-model-factory-51[bot]",
            None,
            "Fix bug\n\nModel: cursor-grok-4.6",
            None,
        ),
        (
            "not-enrolled",
            "acme",
            ["unrelated"],
            None,
            None,
            "Fix bug\n\nModel: cursor-grok-4.6",
            None,
        ),
        (
            "ambiguous-trailers",
            "acme",
            ["factory"],
            None,
            None,
            "Fix bug\n\nModel: cursor-grok-4.6\nModel: gpt-6",
            None,
        ),
    ],
)
def test_attest_exact_head_author_attests_hand_and_local_heads(
    monkeypatch: MonkeyPatch,
    case: str,
    pr_author: str,
    labels: list[str],
    commit_author: str | None,
    commit_committer: str | None,
    message: str,
    expected: tuple[str, str] | None,
) -> None:
    """A hand-made or local-agent head attests automatically, exactly like a robot head."""
    module = load_review_controller()
    payload = {
        "state": "OPEN",
        "headRefName": "factory/58-3463-catalog-free",
        "body": "Closes #3463",
        "author": {"login": pr_author},
        "labels": [{"name": name} for name in labels],
    }
    sent: list[list[str]] = []
    monkeypatch.setattr(module, "model_comment_bodies", lambda _pr: [])
    monkeypatch.setattr(module, "review_comment_bodies", lambda _pr: [])
    monkeypatch.setattr(
        module,
        "gh_json",
        lambda _args: {
            "sha": REVIEWED_HEAD,
            "author": None if commit_author is None else {"login": commit_author},
            "committer": None if commit_committer is None else {"login": commit_committer},
            "commit": {"message": message},
        },
    )
    monkeypatch.setattr(module, "run_gh", lambda args: sent.append(args))
    result = module.attest_exact_head_author(
        pr_number=1390, head=REVIEWED_HEAD, pr=payload
    )
    assert result == expected, case
    if expected is None:
        assert sent == []
    else:
        assert sent and sent[-1][-1] == agent_model_author_marker(
            pr=1390, head=REVIEWED_HEAD, model=expected[0], agent=expected[1]
        )


def test_attest_exact_head_author_repairs_from_worker_record(
    monkeypatch: MonkeyPatch,
) -> None:
    """A partial wrapper record is repaired from the named worker, not the trailer."""
    module = load_review_controller()
    payload = {
        "state": "OPEN",
        "headRefName": "factory/58-3463-catalog-free",
        "author": {"login": "acme"},
        "labels": [{"name": "factory"}],
    }
    sent: list[list[str]] = []
    monkeypatch.setattr(
        module,
        "model_comment_bodies",
        lambda _pr: [head_contributor_marker(pr=1390, head=REVIEWED_HEAD, worker="58", epoch=1)],
    )
    monkeypatch.setattr(module, "review_comment_bodies", lambda _pr: [])
    monkeypatch.setattr(module, "roster_model_for_worker", lambda worker: {"58": "z-ai/glm-4.7-flash"}.get(worker))
    monkeypatch.setattr(
        module,
        "gh_json",
        lambda _args: pytest.fail("worker repair must not read commit evidence"),
    )
    monkeypatch.setattr(module, "run_gh", lambda args: sent.append(args))
    assert module.attest_exact_head_author(
        pr_number=1390, head=REVIEWED_HEAD, pr=payload
    ) == ("z-ai-glm-4.7-flash", "58")
    assert sent[-1][-1] == agent_model_author_marker(
        pr=1390, head=REVIEWED_HEAD, model="z-ai/glm-4.7-flash", agent="58"
    )


def test_attest_exact_head_author_ignores_owner_stream_contributor_marker(
    monkeypatch: MonkeyPatch,
) -> None:
    """A contributor marker on the owner-writable stream must never name the author.

    A spoofed marker must not be laundered into a controller-bot author marker
    naming that worker; the head may still be attested from owner evidence, and
    then only as the interactive owner identity.
    """
    module = load_review_controller()
    payload = {
        "state": "OPEN",
        "headRefName": "factory/58-3463-catalog-free",
        "author": {"login": "acme"},
        "labels": [{"name": "factory"}],
    }
    spoofed = head_contributor_marker(pr=1390, head=REVIEWED_HEAD, worker="58", epoch=1)
    sent: list[list[str]] = []
    monkeypatch.setattr(module, "model_comment_bodies", lambda _pr: [])
    monkeypatch.setattr(module, "review_comment_bodies", lambda _pr: [spoofed])
    monkeypatch.setattr(
        module,
        "roster_model_for_worker",
        lambda worker: pytest.fail(f"spoofed record must not resolve {worker}"),
    )
    monkeypatch.setattr(
        module,
        "gh_json",
        lambda _args: {
            "sha": REVIEWED_HEAD,
            "author": None,
            "committer": None,
            "commit": {"message": "Fix\n\nModel: gpt-6"},
        },
    )
    monkeypatch.setattr(module, "run_gh", lambda args: sent.append(args))
    assert module.attest_exact_head_author(
        pr_number=1390, head=REVIEWED_HEAD, pr=payload
    ) == ("gpt-6", "interactive-acme")
    assert sent[-1][-1] == agent_model_author_marker(
        pr=1390, head=REVIEWED_HEAD, model="gpt-6", agent="interactive-acme"
    )


def test_attest_exact_head_author_fails_closed_on_conflicting_workers(
    monkeypatch: MonkeyPatch,
) -> None:
    """Two recorded contributors for one head is ambiguous and must not attest."""
    module = load_review_controller()
    payload = {
        "state": "OPEN",
        "headRefName": "factory/58-3463-catalog-free",
        "author": {"login": "acme"},
        "labels": [{"name": "factory"}],
    }
    monkeypatch.setattr(
        module,
        "model_comment_bodies",
        lambda _pr: [
            head_contributor_marker(pr=1390, head=REVIEWED_HEAD, worker="58", epoch=1),
            head_contributor_marker(pr=1390, head=REVIEWED_HEAD, worker="46", epoch=2),
        ],
    )
    monkeypatch.setattr(module, "review_comment_bodies", lambda _pr: [])
    monkeypatch.setattr(
        module, "gh_json", lambda _args: pytest.fail("ambiguous records must fail closed")
    )
    monkeypatch.setattr(
        module, "run_gh", lambda *_a: pytest.fail("ambiguous records must not attest")
    )
    assert (
        module.attest_exact_head_author(pr_number=1390, head=REVIEWED_HEAD, pr=payload)
        is None
    )


def test_author_attestation_counts_as_complete_provenance() -> None:
    """One independent approval authorizes an attested head, like a wrapper head."""
    module = load_review_controller()
    author = agent_model_author_marker(
        pr=1390, head=REVIEWED_HEAD, model="gpt-6", agent="interactive-acme"
    )
    _, provenance_complete = module.exact_head_provenance(
        reviewer_comments=[],
        model_comments=[author],
        pr_number=1390,
        head=REVIEWED_HEAD,
        producer=None,
    )
    assert provenance_complete is True
    assert head_has_authorized_approval(
        contributors=set(),
        approvers={"21"},
        provenance_complete=provenance_complete,
    )


def test_handmade_head_is_promotable_by_one_independent_review(
    monkeypatch: MonkeyPatch,
) -> None:
    """A hand-made head attests during review, then a single approval promotes it.

    This exercises the real ordering and the real cross-model gate: the review
    writes the author attestation, then the cross-model review marker, then the
    exact-head gate, then promotion.
    """
    module = load_review_controller()
    store: list[dict[str, Any]] = []
    transitions: list[dict[str, Any]] = []

    class Result:
        returncode = 0
        stdout = ""
        stderr = ""

    def fake_run_gh(args: list[str], **_kwargs: object) -> Result:
        if args[:2] == ["issue", "comment"]:
            store.append(
                {
                    "body": args[args.index("--body") + 1],
                    "user": {"login": "github-actions[bot]"},
                    "author_association": "NONE",
                }
            )
        return Result()

    payload = {
        "state": "OPEN",
        "isDraft": False,
        "mergeable": "MERGEABLE",
        "headRefOid": REVIEWED_HEAD,
        "headRefName": "local/hand-made-change",
        "body": "Closes #2380",
        "author": {"login": "acme"},
        "labels": [
            {"name": "factory"},
            {"name": "factory:17"},
            {"name": "factory:review"},
        ],
    }
    monkeypatch.setattr(module, "pr_json", lambda _pr: payload)
    monkeypatch.setattr(
        module, "implementation_delivery_gate",
        lambda *_args: {"decision": "pass", "reason": "fixture"},
    )
    monkeypatch.setattr(module, "target_json", lambda _number: {"state": "open", "body": "## Scope\n- Implement target behavior"})
    monkeypatch.setattr(module.issue_acceptance, "validate", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(module, "target_owned_by_worker", lambda _number, _worker: True)
    monkeypatch.setattr(module, "issue_comment_records", lambda _pr: store)
    monkeypatch.setattr(
        module, "review_excerpt", lambda _path, **_kw: "git diff HEAD~1\nsemantic findings"
    )
    monkeypatch.setattr(
        module,
        "gh_json",
        lambda _args: {
            "sha": REVIEWED_HEAD,
            "author": None,
            "committer": None,
            "commit": {"message": "Hand-made fix\n\nModel: gpt-6"},
        },
    )
    monkeypatch.setattr(module, "run_gh", fake_run_gh)
    monkeypatch.setattr(module, "formal_head_approval", lambda *_a: True)
    monkeypatch.setattr(module, "roster_model_for_worker", lambda _worker: "roster-model-17")
    monkeypatch.setattr(
        module,
        "mechanical_merge_gate",
        lambda _pr, _head: {"decision": "pass", "reason": "green"},
    )
    monkeypatch.setattr(
        module,
        "transition_pr_and_linked_issue",
        lambda **kwargs: transitions.append(kwargs),
    )

    result = module.handle_review(
        worker="17",
        pr_number=1390,
        reviewed_head=REVIEWED_HEAD,
        verdict="approve",
        review_log=None,
    )

    assert result["status"] == "ready"
    assert transitions == [
        {
            "pr_number": 1390,
            "branch": "local/hand-made-change",
            "worker": "17",
            "pr_stage": "factory:ready",
        }
    ]
    bodies = [record["body"] for record in store]
    assert agent_model_author_marker(
        pr=1390, head=REVIEWED_HEAD, model="gpt-6", agent="interactive-acme"
    ) in bodies
    assert any(body.startswith("<!-- widgets-agent-model-review-v2:") for body in bodies)
    assert head_has_cross_model_review(bodies, pr=1390, head=REVIEWED_HEAD) is True


def test_exact_head_provenance_ignores_untrusted_streams() -> None:
    """An author marker only counts on the controller-bot stream, never on the owner stream."""
    module = load_review_controller()
    author = agent_model_author_marker(
        pr=1390, head=REVIEWED_HEAD, model="gpt-6", agent="interactive-acme"
    )
    _, provenance_complete = module.exact_head_provenance(
        reviewer_comments=[author],
        model_comments=[],
        pr_number=1390,
        head=REVIEWED_HEAD,
        producer=None,
    )
    assert provenance_complete is False
