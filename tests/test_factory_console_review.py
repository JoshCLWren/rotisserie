"""`baste review`: who may approve a PR, and safe requeue from the old gate."""

from __future__ import annotations

from rotisserie.factory_console import runtime
from rotisserie.factory_console.github import JSON, GitHub, Obj
from rotisserie.factory_console.service import review

REPO = "acme/widgets"
HEAD = "a" * 40
OLD = "b" * 40
BOT: Obj = {"login": "github-actions[bot]"}
policy = runtime.module("factory_review_policy")


class FakeGitHub(GitHub):
    """Serves repo_api paths from a table and records every call."""

    def __init__(self, routes: dict[str, JSON]) -> None:
        super().__init__(REPO)
        self.routes = routes
        self.requests: list[tuple[str, str]] = []

    def repo_api(self, path: str, **kwargs: object) -> JSON:
        method = str(kwargs.get("method", "GET"))
        self.requests.append((method, path))
        if method != "GET":
            return None
        for prefix, value in self.routes.items():
            if path.startswith(prefix):
                return value
        return {}


def pull(labels: list[str], head: str = HEAD, number: int = 7) -> Obj:
    return {
        "number": number,
        "state": "open",
        "title": "Fix #3",
        "body": "Closes #3.",
        "head": {"sha": head, "ref": "factory/43-3-x"},
        "labels": [{"name": name} for name in labels],
    }


def bot(body: str) -> Obj:
    return {"user": BOT, "author_association": "NONE", "body": body}


def approval(head: str = HEAD) -> Obj:
    marker = policy.review_marker(pr=7, head=head, reviewer="17", producer="43", verdict="approve")
    return bot(marker)


def blocked_note(head: str = OLD) -> Obj:
    marker = policy.review_marker(pr=7, head=head, reviewer="17", producer="43", verdict="approve")
    return bot(
        f"{marker}\n\n### Factory semantic review · Factory 17 · APPROVE\n\n"
        "Blocked: current-commit cross-model author/reviewer provenance is missing or invalid."
    )


def author(model: str, head: str = OLD) -> Obj:
    return bot(policy.agent_model_author_marker(pr=7, head=head, model=model, agent="43"))


def contributor(head: str = HEAD) -> Obj:
    return bot(policy.head_contributor_marker(pr=7, head=head, worker="12", epoch=1))


def routes(pr: Obj, comments: list[Obj], issue_labels: list[str] | None = None) -> dict[str, JSON]:
    return {
        "pulls/7": pr,
        "issues/7/comments": comments,  # type: ignore[dict-item]
        "issues/3": {"labels": [{"name": n} for n in (issue_labels or [])]},
        f"commits/{HEAD}": {"sha": HEAD, "parents": [{"sha": OLD}], "commit": {"message": "x"}},
    }


def test_sync_head_blocked_by_the_old_gate_is_requeued_without_inventing_authors() -> None:
    comments = [author("opencode-go/hy4-flash-free"), blocked_note(OLD)]
    github = FakeGitHub(
        routes(pull(["factory", "factory:unowned", "factory:blocked"]), comments,
               ["factory", "factory:unowned", "factory:blocked"])
    )  # fmt: skip
    report = review.inspect(github, 7)
    # The sync head itself carries no author evidence, so it is
    # unattributable: a warning only (owner ruling 2026-12-15), no proven
    # author model is excluded, and with no approval on this head the
    # verdict is simply no-approval. Requeue still invents no authorship.
    assert report.status == "no-approval" and not report.eligible
    assert report.author_unresolved and report.head_author_source == "unattributable"
    assert report.author_models == ("opencode-go+hy4-flash-free",)
    assert not report.head_attributed
    assert report.head_authors == ()
    assert report.blocked_by_review_gate and report.block_head == OLD
    assert [path for _m, path in github.requests] == [
        "pulls/7",
        "issues/7/comments?per_page=100&page=1",
        f"commits/{HEAD}",
    ]

    done = review.requeue(github, report)
    assert done.ok and done.issue == 3
    writes = [(m, p) for m, p in github.requests if m != "GET"]
    assert ("DELETE", "issues/7/labels/factory:blocked") in writes
    assert ("DELETE", "issues/3/labels/factory:blocked") in writes
    assert all("comments" not in path for _m, path in writes)  # no markers written


def test_unknown_author_approval_counts_by_attestation() -> None:
    """Owner ruling 2026-12-15: an unattributable author warns, never blocks
    a model-attested approval."""
    reviewer = bot(
        policy.reviewer_model_marker(
            pr=7, head=HEAD, reviewer_model="zai/glm-4.6", reviewer_agent="17"
        )
    )
    github = FakeGitHub(
        routes(pull(["factory", "factory:unowned", "factory:review"]), [approval(), reviewer])
    )
    report = review.inspect(github, 7)
    assert report.eligible and report.status == "eligible"
    assert report.author_models == () and report.head_authors == ()
    assert report.head_author_source == "unattributable" and report.author_unresolved
    assert "unresolved" in report.reason
    lines = review.authorship_lines(report)
    assert lines[0].startswith("! Head author: unknown")
    assert "any recorded approval counts" in lines[0]


def test_unknown_author_bare_approval_without_attestation_does_not_count() -> None:
    """A bare worker approval marker with no reviewer-model record and no
    recognized bridge identity is unattested, exactly as on a resolved head
    (repair on #573): not eligible, never an author block."""
    github = FakeGitHub(
        routes(pull(["factory", "factory:unowned", "factory:review"]), [approval()])
    )
    report = review.inspect(github, 7)
    assert not report.eligible and report.status == "reviewer-model-unrecorded"
    assert report.author_unresolved and report.head_author_source == "unattributable"
    assert "cannot count" in report.reason


def test_unknown_author_bridge_identity_approval_counts() -> None:
    """Recognized ``external-`` claimant identity is attributable review
    evidence even without a separate reviewer-model record."""
    marker = bot(
        policy.review_marker(
            pr=7, head=HEAD, reviewer="external-alice", producer=None, verdict="approve"
        )
    )
    github = FakeGitHub(routes(pull(["factory", "factory:unowned", "factory:review"]), [marker]))
    report = review.inspect(github, 7)
    assert report.eligible and report.status == "eligible" and report.author_unresolved


def test_unknown_author_without_approval_is_no_approval_not_blocked() -> None:
    github = FakeGitHub(routes(pull(["factory", "factory:unowned", "factory:review"]), []))
    report = review.inspect(github, 7)
    assert not report.eligible and report.status == "no-approval"
    assert report.author_unresolved and report.head_author_source == "unattributable"
    assert "No approval of this current commit yet" in report.reason
    assert "unresolved" in report.reason


def test_unknown_author_earlier_recorded_model_approval_counts() -> None:
    """No proven head author means no exclusion, even for a model recorded
    on an earlier head (the resolver's fail-closed list must not block)."""
    reviewer = bot(
        policy.reviewer_model_marker(
            pr=7, head=HEAD, reviewer_model="zai/glm-4.6", reviewer_agent="17"
        )
    )
    github = FakeGitHub(
        routes(pull(["factory", "factory:unowned", "factory:review"]),
               [author("zai/glm-4.6"), approval(), reviewer])
    )  # fmt: skip
    report = review.inspect(github, 7)
    assert report.eligible and report.status == "eligible"
    assert report.author_unresolved and report.head_authors == ()
    assert report.author_models == ("zai+glm-4.6",)
    assert report.reviewer_models == ("zai+glm-4.6",)


def test_unrecorded_worker_approval_by_recorded_author_counts() -> None:
    """A contributor record with no model is unresolved (repair on #573):
    the contributor is recorded, the model is not, so the earlier recorded
    model is not excluded at the gate and any recorded approval counts."""
    reviewer = bot(
        policy.reviewer_model_marker(
            pr=7, head=HEAD, reviewer_model="zai/glm-4.6", reviewer_agent="17"
        )
    )
    github = FakeGitHub(
        routes(pull(["factory", "factory:unowned", "factory:review"]),
               [author("zai/glm-4.6"), contributor(), approval(), reviewer])
    )  # fmt: skip
    report = review.inspect(github, 7)
    assert report.eligible and report.status == "eligible"
    assert report.head_author_source == "unrecorded-worker" and report.author_unresolved
    assert report.head_authors == () and report.author_models == ("zai+glm-4.6",)
    assert report.reviewer_models == ("zai+glm-4.6",)
    lines = review.authorship_lines(report)
    assert lines[0].startswith("! Head author: unknown")
    assert "factory worker pushed the head without a model record" in lines[0]
    assert "any recorded approval counts" in lines[0]
    assert not any(line.startswith("Excluded from reviewing") for line in lines)


def test_unrecorded_worker_without_approval_is_no_approval_not_blocked() -> None:
    github = FakeGitHub(
        routes(pull(["factory", "factory:unowned", "factory:review"]),
               [author("zai/glm-4.6"), contributor()])
    )  # fmt: skip
    report = review.inspect(github, 7)
    assert not report.eligible and report.status == "no-approval"
    assert report.head_author_source == "unrecorded-worker" and report.author_unresolved
    assert report.head_authors == () and report.author_models == ("zai+glm-4.6",)
    assert "No approval of this current commit yet" in report.reason
    assert "unresolved" in report.reason


def test_known_author_reviewing_itself_is_self_review() -> None:
    reviewer = bot(
        policy.reviewer_model_marker(
            pr=7, head=HEAD, reviewer_model="zen/hy4-flash", reviewer_agent="17"
        )
    )
    github = FakeGitHub(
        routes(pull(["factory", "factory:unowned", "factory:review"]),
               [author("opencode-go/hy4-flash-free", HEAD), approval(), reviewer])
    )  # fmt: skip
    report = review.inspect(github, 7)
    assert report.status == "self-review" and not report.eligible
    assert report.head_authors == ("opencode-go+hy4-flash-free",)
    assert not report.author_unresolved
    assert any("different model" in action for action in report.actions)


def test_earlier_head_author_may_review_and_the_head_author_is_shown() -> None:
    reviewer = bot(
        policy.reviewer_model_marker(
            pr=7, head=HEAD, reviewer_model="zen/hy4-flash", reviewer_agent="17"
        )
    )
    github = FakeGitHub(
        routes(pull(["factory", "factory:unowned", "factory:review"]),
               [author("opencode-go/hy4-flash-free"), author("zai/glm-4.6", HEAD),
                approval(), reviewer])
    )  # fmt: skip
    report = review.inspect(github, 7)
    assert report.eligible and report.head_authors == ("zai+glm-4.6",)
    assert not report.author_unresolved
    assert review.authorship_lines(report) == [
        "Head author: zai+glm-4.6 (its controller record)",
        "Excluded from reviewing this head: zai+glm-4.6",
        "Earlier-head authors, now eligible to review: opencode-go+hy4-flash-free",
    ]


def test_legacy_split_trailer_head_is_attributed_by_the_shared_reader() -> None:
    """A blank-line-split Model trailer still attributes the head (#544)."""
    table = routes(pull(["factory", "factory:unowned", "factory:review"]), [approval()])
    table[f"commits/{HEAD}"] = {
        "sha": HEAD,
        "parents": [{"sha": OLD}],
        "commit": {
            "message": "Fix\n\nModel: opencode-go/deepseek-v4.1-flash\n\nAuthoring session: s"
        },
    }
    report = review.inspect(FakeGitHub(table), 7)
    assert report.head_author_source == "trailer"
    assert report.head_authors == ("opencode-go/deepseek-v4.1-flash",)
    assert review.authorship_lines(report)[0] == (
        "Head author: opencode-go/deepseek-v4.1-flash (its Model: trailer)"
    )


def test_requeue_refuses_other_blocks_held_prs_and_moved_heads() -> None:
    other = bot(
        "### Factory semantic review · Factory 17 · REPAIR\n\nBlocked: issue is manual-only."
    )
    github = FakeGitHub(routes(pull(["factory", "factory:unowned", "factory:blocked"]), [other]))
    report = review.inspect(github, 7)
    assert not report.blocked_by_review_gate
    assert not review.requeue(github, report).ok

    held = FakeGitHub(routes(pull(["factory", "factory:12", "factory:blocked"]), [blocked_note()]))
    held_report = review.inspect(held, 7)
    assert held_report.blocked_by_review_gate
    assert "held by factory:12" in review.requeue(held, held_report).text

    moved = FakeGitHub(
        routes(pull(["factory", "factory:unowned", "factory:blocked"]), [blocked_note()])
    )
    moved_report = review.inspect(moved, 7)
    moved.routes["pulls/7"] = pull(["factory", "factory:unowned", "factory:blocked"], head="c" * 40)
    result = review.requeue(moved, moved_report)
    assert not result.ok and "changed" in result.text
    assert all(method == "GET" for method, _path in moved.requests)


def test_blocked_candidates_filter_one_listing() -> None:
    rows = [
        pull(["factory", "factory:blocked"], number=1),
        pull(["factory", "factory:review"], number=2),
        pull(["factory:blocked"], number=3),
    ]
    github = FakeGitHub({})
    found = review.blocked_candidates(github, pulls=rows)
    assert [row["number"] for row in found] == [1]
    assert github.requests == []
