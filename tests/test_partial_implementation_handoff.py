"""An accepted claim can publish a nonclosing, independently reviewed delivery."""

from __future__ import annotations

from typing import Any, cast

import pytest

from rotisserie.factory_console import runtime
from rotisserie.factory_console.github import GitHub
from rotisserie.factory_console.service import external_handoff

CLAIM = "123e4567-e89b-12d3-a456-426614174000"
REPO = "acme/widgets"
HEAD = "a" * 40


class ReadOnly:
    repo = REPO

    def repo_api(self, path: str) -> dict[str, object]:
        assert path == "issues/7"
        return {"number": 7, "state": "open"}


def claim() -> dict[str, Any]:
    return {
        "target": "issue:7",
        "action": "implement",
        "claim_id": CLAIM,
        "actor": "alice",
        "offer_at": "2026-12-24T10:00:00+00:00",
    }


def pr() -> dict[str, Any]:
    return {
        "number": 42,
        "state": "open",
        "draft": False,
        "created_at": "2026-12-24T10:01:00Z",
        "user": {"login": "alice"},
        "head": {"sha": HEAD, "ref": "work-7", "repo": {"full_name": REPO}},
        "base": {"repo": {"full_name": REPO}},
        "title": "Implement scoped behavior",
        "body": f"Part of #7\n\nClaim: {CLAIM}\n\nThe remaining criteria stay open.",
    }


def check(row: dict[str, Any]) -> None:
    external_handoff._check_handoff_scope(
        cast(GitHub, ReadOnly()), runtime.module("factory_work_policy"), claim(), 42, row
    )


def test_exact_accepted_partial_scope_is_valid() -> None:
    check(pr())


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("body", f"Part of #8\nClaim: {CLAIM}"),
        ("body", f"Part of #7\nPart of #8\nClaim: {CLAIM}"),
        ("body", f"Part of #7\nDo not close #7\nClaim: {CLAIM}"),
        ("body", "Part of #7"),
        ("body", f"Part of other/repo#7\nClaim: {CLAIM}"),
        ("title", "Close #7"),
        ("created_at", "2026-12-24T09:59:00Z"),
        ("user", {"login": "other"}),
        ("draft", True),
        ("state", "closed"),
        ("head", {"sha": HEAD, "ref": "factory/3-8-work", "repo": {"full_name": REPO}}),
        ("head", {"sha": HEAD, "ref": "work-7", "repo": {"full_name": "other/widgets"}}),
    ],
)
def test_partial_scope_rejects_conflicting_or_untrusted_evidence(key: str, value: Any) -> None:
    with pytest.raises(ValueError):
        check({**pr(), key: value})


def test_publication_receipt_does_not_confuse_partial_with_full_completion() -> None:
    from rotisserie.factory_console.service import handoff_receipt

    answer = handoff_receipt.validate_publication(
        target="issue:7",
        worker="alice",
        issue=7,
        body=pr()["body"],
        expected_head=HEAD,
        actual_head=HEAD,
        labels={"factory:review"},
        commit_models=("model-a",),
        partial_authorized=True,
        checks="waiting",
    )
    assert answer.linkage == "partial"
    assert answer.blockers == () and not answer.verified
    assert answer.next_owner == "factory CI"


def test_partial_discovery_refuses_ambiguity_and_binds_exact_metadata() -> None:
    import json

    from rotisserie.factory_console.service import partial_discovery, partial_handoff

    class Inventory(ReadOnly):
        numbers = [42]

        def gh(self, *_: str) -> str:
            return json.dumps(
                [{"number": n, "body": pr()["body"], "isDraft": False} for n in self.numbers]
            )

        def repo_api(self, path: str) -> dict[str, object]:
            if path.startswith("pulls/"):
                return {**pr(), "number": int(path.split("/")[-1])}
            return super().repo_api(path)

    github = Inventory()
    selected = partial_discovery.discover(cast(GitHub, github), claim())
    assert selected.url.endswith("/42") and selected.head == HEAD
    assert selected.metadata == partial_handoff.metadata_digest(pr())
    assert selected.metadata != partial_handoff.metadata_digest({**pr(), "title": "New title"})
    github.numbers = [42, 43]
    with pytest.raises(ValueError, match="ambiguous"):
        partial_discovery.discover(cast(GitHub, github), claim())


def test_partial_pr_uses_existing_nonclosing_review_target_and_claim_fence() -> None:
    from rotisserie.factory_console.service import external_checks

    assert external_checks._linked_open_issue(cast(GitHub, ReadOnly()), 42, pr()) == 7
    issue, partial = runtime.module("factory_issue_acceptance").linked_issue_mode(
        "work-7", pr()["body"]
    )
    assert (issue, partial) == (7, True)
    assert runtime.module("factory_work_policy").issue_explicitly_closed_by_pr(pr()) is None


def test_partial_delivery_does_not_accept_native_closer_in_commit() -> None:
    import json

    class Commits(ReadOnly):
        def gh(self, *_: str) -> str:
            return json.dumps(
                [
                    [
                        {
                            "sha": HEAD,
                            "commit": {
                                "message": "Do not close #7\n\nModel: model-a",
                            },
                        }
                    ]
                ]
            )

    with pytest.raises(ValueError, match="native closing keyword"):
        external_handoff._delivered_authors(cast(GitHub, Commits()), 42, None, non_closing=True)


def test_publication_projects_review_without_closing_parent() -> None:
    from test_external_agent_claims import GitHubDouble  # type: ignore[import-not-found]

    class PartialGitHub(GitHubDouble):  # type: ignore[misc]
        def repo_api(self, route: str) -> Any:
            original = super().repo_api(route)
            if route.startswith("pulls/"):
                return {**pr(), "labels": original["labels"]}
            return original

    github = PartialGitHub()
    result = external_handoff._verify_and_project_handoff(
        cast(GitHub, github),
        {**claim(), "client": "agent.alpha"},
        f"https://github.com/{REPO}/pull/42",
        {"GITHUB_ACTIONS": "true"},
    )
    assert result is not None and result["linkage"] == "partial"
    assert result["verified"] is False
    assert github.review_labels == ["factory", "factory:review", "factory:unowned"]
    assert github.closed == set()
    assert len(github.comments) == 1  # trusted model record, never review approval


def test_stale_partial_release_rejects_changed_metadata_at_same_head() -> None:
    from test_external_agent_claims import GitHubDouble

    from rotisserie.factory_console.service import partial_handoff

    class Changed(GitHubDouble):  # type: ignore[misc]
        def repo_api(self, route: str) -> Any:
            if route.startswith("pulls/"):
                return {**pr(), "title": "Changed title"}
            return super().repo_api(route)

    github = Changed()
    with pytest.raises(ValueError, match="metadata changed"):
        external_handoff._verify_and_project_handoff(
            cast(GitHub, github),
            {**claim(), "client": "agent.alpha"},
            f"https://github.com/{REPO}/pull/42",
            expected_head=HEAD,
            expected_metadata=partial_handoff.metadata_digest(pr()),
        )
    assert github.label_writes == 0 and github.comments == []


def test_existing_full_closure_with_nonclosing_parent_reference_is_unchanged() -> None:
    check({**pr(), "body": "Closes #7\nPart of #8"})


def test_incomplete_discovery_fails_closed() -> None:
    from rotisserie.factory_console.service import partial_discovery

    class MissingRows(ReadOnly):
        def gh(self, *_: str) -> str:
            return '[{"number":42,"isDraft":false}]'

    with pytest.raises(ValueError, match="incomplete"):
        partial_discovery.discover(cast(GitHub, MissingRows()), claim())
