"""Author attestation, issue linkage and provenance reconciliation."""
from __future__ import annotations

from pathlib import Path
from typing import Any
import pytest
from pytest import MonkeyPatch
from tests.workflow_files import adopter_view
from tests.shell_split_support import script_text

from tests.review_gate_support import (
    MOVED_HEAD,
    REVIEWED_HEAD,
    SCRIPTS,
    _reconcile_pr,
    _review_policy,
    agent_model_author_marker,
    head_contributor_marker,
    head_has_authorized_approval,
    head_has_cross_model_review,
    load_review_controller,
    pr_payload,
    producer_contribution,
    reconcile_harness,
    wire_controller,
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


def test_interactive_handoff_uses_explicit_body_issue_without_factory_branch(
    monkeypatch: MonkeyPatch,
) -> None:
    """Review changes-requested transitions propagate to linked manual PR issues."""
    module = load_review_controller()
    transitions: list[tuple[int, str, str]] = []
    monkeypatch.setattr(module, "pr_json", lambda _pr: {"body": "Closes #2380"})
    monkeypatch.setattr(module, "target_json", lambda _issue: {"state": "open"})
    monkeypatch.setattr(module, "target_owned_by_worker", lambda _issue, _worker: True)
    monkeypatch.setattr(
        module, "replace_factory_labels",
        lambda number, owner, stage: transitions.append((number, owner, stage)),
    )
    module.transition_pr_and_linked_issue(
        pr_number=1390, branch="local/feature", worker="17",
        pr_stage="factory:changes-requested",
    )
    assert transitions == [
        (1390, "factory:unowned", "factory:changes-requested"),
        (2380, "factory:unowned", "factory:changes-requested"),
    ]
    assert module.linked_issue_for_pr(1390, "local/feature") == 2380
    monkeypatch.setattr(module, "pr_json", lambda _pr: {"body": "Related to #2380"})
    assert module.linked_issue_for_pr(1390, "local/feature") is None


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("Part of #4348.", 4348),
        ("Part of #4348 and governed by #4335.", 4348),
        ("Objective\n\nPart of #4348 and governed by #4335.\n\nDetails.", 4348),
        ("Closes #2380.\n\nPart of #4348 and governed by #4335.", 2380),
        ("Advances #4348. Parent: #4335.", None),
        ("See #4348 and parent #4335.", None),
        ("Parent: #4335.", None),
        ("- Part of #4348.", None),
        ("Part of #4348", 4348),
        ("Related to #2380", None),
        ("", None),
    ],
)
def test_linked_issue_for_pr_resolves_only_the_canonical_part_of_line(
    monkeypatch: MonkeyPatch, body: str, expected: int | None,
) -> None:
    """A manual PR's canonical non-closing line identifies its reviewable issue."""
    module = load_review_controller()
    monkeypatch.setattr(module, "pr_json", lambda _pr: {"body": body})
    assert module.linked_issue_for_pr(1390, "local/acp-4348") == expected


def test_linked_issue_for_pr_prefers_branch_then_closing_reference(
    monkeypatch: MonkeyPatch,
) -> None:
    """Existing factory-branch and GitHub closing identities outrank ``Part of``."""
    module = load_review_controller()
    body = "Closes #2380.\n\nPart of #4348 and governed by #4335."
    monkeypatch.setattr(module, "pr_json", lambda _pr: {"body": body})
    assert module.linked_issue_for_pr(1390, "factory/11-4353-nvidia") == 4353
    assert module.linked_issue_for_pr(1390, "local/acp-4348") == 2380
    monkeypatch.setattr(
        module, "pr_json", lambda _pr: {"body": "Part of #4348 and governed by #4335."}
    )
    assert module.linked_issue_for_pr(1390, "factory/11-4353-nvidia") == 4353


def test_linked_issue_mode_marks_only_canonical_part_of_as_review_only(
    monkeypatch: MonkeyPatch,
) -> None:
    """``Part of`` is non-closing; branch and closing links remain closing."""
    module = load_review_controller()
    monkeypatch.setattr(module, "pr_json", lambda _pr: {"body": "Part of #4348.\r\n"})
    assert module.linked_issue_mode_for_pr(1390, "local/acp-4348") == (4348, True)
    monkeypatch.setattr(
        module, "pr_json", lambda _pr: {"body": "Closes #2380.\nPart of #4348."}
    )
    assert module.linked_issue_mode_for_pr(1390, "local/acp-4348") == (2380, False)
    monkeypatch.setattr(module, "pr_json", lambda _pr: {"body": "Part of #4348."})
    assert module.linked_issue_mode_for_pr(1390, "factory/11-4353-nvidia") == (4353, False)
    monkeypatch.setattr(module, "pr_json", lambda _pr: {"body": "Advances #4348."})
    assert module.linked_issue_mode_for_pr(1390, "local/acp-4348") == (None, False)


def test_part_of_reference_never_selects_a_merge_closure_target() -> None:
    """Review-only ``Part of`` links must not close or complete the issue on merge."""
    module = load_review_controller()
    closure = module._post_merge_closure
    assert closure.linked_issue("local/acp-4348", "Part of #4348.") is None
    assert (
        closure.linked_issue("local/acp-4348", "Part of #4348 and governed by #4335.")
        is None
    )
    assert closure.linked_issue("local/acp-4348", "Advances #4348. Parent: #4335.") is None
    assert closure.linked_issue("factory/11-4353-nvidia", "Part of #4348.") == 4353
    assert closure.linked_issue("local/acp-4348", "Closes #4348.\nPart of #4335.") == 4348


@pytest.mark.parametrize(
    "worker_script",
    [
        "free-model-factory-worker.sh",
        "free-model-factory-worker-primitives.sh",
        "nvidia-factory-worker.sh",
        "omniroute-factory-worker.sh",
    ],
)
def test_trusted_review_controller_stages_roster_and_pinned_tsv(worker_script: str) -> None:
    """All worker paths stage code and roster from main before checkout."""
    script = script_text(SCRIPTS / worker_script)
    stage = script.split("stage_trusted_review_controller() {", 1)[1].split("\n}", 1)[0]
    assert 'cp .github/scripts/factory_worker_slots.py "$trusted_dir/factory_worker_slots.py"' in stage
    assert 'cp .github/scripts/factory_provider_registry.py "$trusted_dir/factory_provider_registry.py"' in stage
    assert 'cp .github/free-model-factories.tsv' not in stage


def test_model_author_marker_uses_invoked_runtime_model_not_branch_inventory(
    tmp_path: Path, monkeypatch: MonkeyPatch
) -> None:
    """An untrusted PR cannot rewrite the selected model's trusted provenance."""
    controller = load_review_controller()
    monkeypatch.setenv("FACTORY_RUNTIME_MODEL", "synthetic-provider/executed-model")
    monkeypatch.chdir(tmp_path)
    assert controller.roster_model_for_worker("non-pinned-worker") == (
        "synthetic-provider/executed-model"
    )
    monkeypatch.delenv("FACTORY_RUNTIME_MODEL")
    assert controller.roster_model_for_worker("non-pinned-worker") is None


def test_model_trailer_models_reports_distinct_trailers() -> None:
    """Only the head's own Model trailer values count, one distinct value is safe."""
    assert _review_policy.model_trailer_models(None) == set()
    assert _review_policy.model_trailer_models("") == set()
    assert _review_policy.model_trailer_models("Fix bug\n\nBody text") == set()
    assert _review_policy.model_trailer_models("Fix bug\n\nModel: gpt-6\n") == {"gpt-6"}
    assert _review_policy.model_trailer_models(
        "Fix bug\n\nModel: gpt-6\n\nModel: gpt-6\n"
    ) == {"gpt-6"}
    assert _review_policy.model_trailer_models(
        "Fix bug\n\nModel: gpt-6\n\nModel: grok-4.6\n"
    ) == {"gpt-6", "grok-4.6"}


@pytest.mark.parametrize(
    ("case", "commit_author", "commit_committer", "message", "expected"),
    [
        ("owner-local-merge", None, None, "Merge main\n\nModel: gpt-6", ("gpt-6", "interactive-acme")),
        (
            "trusted-automation",
            "github-actions[bot]",
            "github-actions[bot]",
            "Sync roster",
            ("human", "interactive-acme"),
        ),
        ("owner-commit", "acme", "acme", "Fix", ("human", "interactive-acme")),
        ("foreign-commit", "opencode-free-model-factory-51[bot]", None, "Fix", None),
        ("mixed-foreign", "acme", "intruder", "Fix", None),
        ("ambiguous-trailers", None, None, "Merge\n\nModel: gpt-6\nModel: grok-4.6", None),
    ],
)
def test_owner_attested_head_identity_is_fail_closed(
    case: str,
    commit_author: str | None,
    commit_committer: str | None,
    message: str,
    expected: tuple[str, str] | None,
) -> None:
    """Owner PRs attest only from trusted commit evidence, never a guessed model."""
    result = _review_policy.owner_attested_head_identity(
        pr_author_login="acme",
        owner_login="acme",
        commit_author_login=commit_author,
        commit_committer_login=commit_committer,
        commit_message=message,
    )
    assert result == expected, case
    assert (
        _review_policy.owner_attested_head_identity(
            pr_author_login="intruder",
            owner_login="acme",
            commit_author_login=commit_author,
            commit_committer_login=commit_committer,
            commit_message=message,
        )
        is None
    ), case


def test_reconcile_provenance_attests_wrapperless_factory_head(
    monkeypatch: MonkeyPatch,
) -> None:
    """An owner-pushed merge head is attested and returned to review."""
    module = load_review_controller()
    sent, transitions = reconcile_harness(
        monkeypatch,
        module,
        pr=_reconcile_pr(),
        commit={
            "sha": REVIEWED_HEAD,
            "author": None,
            "committer": None,
            "commit": {
                "message": "Merge main into issue creation performance fix\n\nModel: gpt-6"
            },
        },
    )
    result = module.reconcile_provenance(3747, REVIEWED_HEAD)
    assert result == {
        "pr": 3747,
        "status": "attested",
        "head": REVIEWED_HEAD,
        "model": "gpt-6",
        "agent": "interactive-acme",
    }
    assert agent_model_author_marker(
        pr=3747, head=REVIEWED_HEAD, model="gpt-6", agent="interactive-acme"
    ) in [command[-1] for command in sent]
    assert transitions == [(3747, "factory:unowned", "factory:review")]


def test_reconcile_provenance_is_idempotent_for_attested_head(
    monkeypatch: MonkeyPatch,
) -> None:
    """An already-attested head is released to review without a second marker."""
    module = load_review_controller()
    existing = agent_model_author_marker(
        pr=3747, head=REVIEWED_HEAD, model="gpt-6", agent="interactive-acme"
    )
    sent, transitions = reconcile_harness(
        monkeypatch,
        module,
        pr=_reconcile_pr(),
        commit={"sha": REVIEWED_HEAD, "commit": {"message": "Merge main\n\nModel: gpt-6"}},
        comments=[existing],
    )
    result = module.reconcile_provenance(3747, REVIEWED_HEAD)
    assert result == {"pr": 3747, "status": "already-attested", "head": REVIEWED_HEAD}
    assert sent == []
    assert transitions == [(3747, "factory:unowned", "factory:review")]


def test_reconcile_provenance_fails_closed_without_mutation(
    monkeypatch: MonkeyPatch,
) -> None:
    """Mismatched authors, moved heads, and foreign commits never get attested.

    An unattestable head is released to review with nothing invented; the author stays unknown (warning only, 2026-12-15).
    """
    module = load_review_controller()
    sent, transitions = reconcile_harness(
        monkeypatch,
        module,
        pr=_reconcile_pr(author="intruder"),
        commit={
            "sha": REVIEWED_HEAD,
            "author": {"login": "acme"},
            "commit": {"message": "Fix\n\nModel: gpt-6"},
        },
    )
    result = module.reconcile_provenance(3747, REVIEWED_HEAD)
    assert result["status"] == "released-unattested" and "unattributable" in result["reason"]
    assert sent == []
    assert transitions == [(3747, "factory:unowned", "factory:review")]

    sent, transitions = reconcile_harness(
        monkeypatch,
        module,
        pr=_reconcile_pr(),
        commit={"sha": REVIEWED_HEAD, "commit": {"message": "Fix\n\nModel: gpt-6"}},
    )
    assert module.reconcile_provenance(3747, MOVED_HEAD)["status"] == "stale-head"
    assert sent == []
    assert transitions == []

    sent, transitions = reconcile_harness(
        monkeypatch,
        module,
        pr=_reconcile_pr(),
        commit={
            "sha": REVIEWED_HEAD,
            "author": {"login": "opencode-free-model-factory-51[bot]"},
            "committer": None,
            "commit": {"message": "Merge branch 'main'"},
        },
    )
    assert module.reconcile_provenance(3747, None)["status"] == "released-unattested"
    assert sent == []
    assert transitions == [(3747, "factory:unowned", "factory:review")]


def test_attestation_is_idempotent_and_never_rewrites_a_recorded_head(
    monkeypatch: MonkeyPatch,
) -> None:
    """An already-attested head is left alone, whichever writer recorded it."""
    module = load_review_controller()
    existing = agent_model_author_marker(
        pr=1390, head=REVIEWED_HEAD, model="z-ai/glm-4.7-flash", agent="58"
    )
    payload = {
        "state": "OPEN",
        "headRefName": "factory/58-3463-catalog-free",
        "author": {"login": "acme"},
        "labels": [{"name": "factory"}],
    }
    monkeypatch.setattr(module, "model_comment_bodies", lambda _pr: [existing])
    monkeypatch.setattr(
        module, "gh_json", lambda _args: pytest.fail("attested heads must not re-read evidence")
    )
    monkeypatch.setattr(
        module, "run_gh", lambda *_a: pytest.fail("attested heads must not be re-recorded")
    )
    assert (
        module.attest_exact_head_author(pr_number=1390, head=REVIEWED_HEAD, pr=payload)
        is None
    )


def test_provenance_reconcile_workflow_runs_trusted_main() -> None:
    """The reconciliation entry point is an explicit, maintainer-run workflow."""
    workflow = adopter_view("factory-provenance-reconcile.yml")
    assert "workflow_dispatch:" in workflow
    assert "reconcile-provenance" in workflow
    assert "factory-review-controller.py" in workflow
    assert "ref: main" in workflow
    assert "pull-requests: write" in workflow


@pytest.mark.parametrize("phase", ["attest_exact_head_author", "persist_cross_model_review_marker"])
@pytest.mark.parametrize("error", [
    ModuleNotFoundError("No module named 'factory_roster'"),
    FileNotFoundError("trusted roster snapshot is missing"),
    ValueError("trusted roster snapshot is malformed"),
    RuntimeError("GH_TOKEN=ghp_abcdefghijklmnopqrstuvwxyz cannot persist provenance"),
])
def test_provenance_infrastructure_failure_blocks_unchanged_review_head(
    monkeypatch: MonkeyPatch, phase: str, error: Exception,
) -> None:
    """Controller failures must release a blocked head with actionable, redacted evidence."""
    module = load_review_controller()
    payload = pr_payload(worker="17", branch_worker="43")
    transitions, posted, _commands = wire_controller(
        monkeypatch, module, [payload], comments=producer_contribution(),
    )
    monkeypatch.setattr(module, "attest_exact_head_author", lambda **_kwargs: None)
    monkeypatch.setattr(module, "persist_cross_model_review_marker", lambda **_kwargs: None)

    def fail(**_kwargs: object) -> None:
        raise error

    monkeypatch.setattr(module, phase, fail)
    result = module.handle_review(
        worker="17", pr_number=1390, verdict="approve",
        reviewed_head=REVIEWED_HEAD, review_log="/tmp/model.log",
    )
    assert result["status"] == "provenance-infrastructure-blocked"
    assert result["head"] == REVIEWED_HEAD
    assert transitions[-1]["pr_stage"] == "factory:blocked"
    assert all(item["pr_stage"] != "factory:ready" for item in transitions)
    note = str(posted[-1]["note"])
    assert type(error).__name__ in note
    assert "trusted" in note
    assert "Do not re-review this unchanged head" in note
    assert "ghp_abcdefghijklmnopqrstuvwxyz" not in note


@pytest.mark.parametrize("phase", ["attest_exact_head_author", "persist_cross_model_review_marker"])
@pytest.mark.parametrize("fallback_error", [
    OSError("GitHub API unreachable while writing the diagnostic comment"),
    RuntimeError("gh: comment write failed after the provenance failure"),
    ValueError("diagnostic comment payload was rejected"),
])
def test_provenance_failure_with_failed_fallback_comment_still_blocks(
    monkeypatch: MonkeyPatch, phase: str, fallback_error: Exception,
) -> None:
    """A failed fallback diagnostic write must not prevent the blocked transition."""
    module = load_review_controller()
    payload = pr_payload(worker="17", branch_worker="43")
    transitions, posted, _commands = wire_controller(
        monkeypatch, module, [payload], comments=producer_contribution(),
    )
    monkeypatch.setattr(module, "attest_exact_head_author", lambda **_kwargs: None)
    monkeypatch.setattr(module, "persist_cross_model_review_marker", lambda **_kwargs: None)

    def fail(**_kwargs: object) -> None:
        raise ModuleNotFoundError("No module named 'factory_roster'")

    monkeypatch.setattr(module, phase, fail)

    writes: list[int] = []

    def failing_fallback_comment(**_kwargs: object) -> None:
        writes.append(1)
        raise fallback_error

    monkeypatch.setattr(module, "post_review_comment", failing_fallback_comment)

    result = module.handle_review(
        worker="17", pr_number=1390, verdict="approve",
        reviewed_head=REVIEWED_HEAD, review_log="/tmp/model.log",
    )
    assert len(writes) == 1
    assert posted == []
    assert result["status"] == "provenance-infrastructure-blocked"
    assert result["head"] == REVIEWED_HEAD
    assert transitions[-1]["pr_stage"] == "factory:blocked"
    assert all(item["pr_stage"] != "factory:ready" for item in transitions)
