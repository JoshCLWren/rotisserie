"""An issue with an open PR is never implemented or published a second time."""

from __future__ import annotations

import factory_issue_pr_guard as guard
import factory_work_policy as policy
import pytest
from tests.test_factory_checkpoint_handoff import BRANCH, REPO, RUN, handoff, harness  # noqa: F401
from tests.test_factory_work_policy import issue_fixture

REPO_PULLS = f"repos/{REPO}/pulls?state=open"


def pull(number: int, ref: str, body: str = "", title: str = "Work", state: str = "open") -> dict:
    return {"number": number, "state": state, "title": title, "body": body, "head": {"ref": ref}}


@pytest.mark.parametrize(
    ("ref", "body"),
    [
        ("chatgpt/exact-metadata", "Refs #4853, #4840 and #4900."),
        ("feat/v2-bugreports", "Implements #4853: adds the endpoint."),
        ("factory/work-checkpoints/issue-4853/hy4/99", ""),
        ("local/anything", "Closes #4853."),
    ],
)
def test_the_guard_reads_closing_references_and_checkpoint_branches(ref: str, body: str) -> None:
    assert guard.claims(pull(1, ref, body)) == 4853


def test_the_guard_takes_the_first_reference_and_ignores_plain_mentions() -> None:
    assert guard.claims(pull(1, "x/y", "Refs #1, #4853")) == 1
    assert guard.claims(pull(1, "x/y", "See #4853")) is None
    assert guard.claims(pull(1, "local/4853-stacked", "")) is None


def test_an_open_pr_that_closes_or_implements_an_issue_keeps_it_out_of_the_queue() -> None:
    """Rule (c): the picker never offers an issue an open PR already targets."""
    for body in ("Closes #4853.", "Implements #4853: details."):
        open_pr = {
            "number": 6108,
            "state": "OPEN",
            "headRefName": "chatgpt/p0",
            "body": body,
            "title": "P0",
            "labels": [{"name": "factory"}, {"name": "factory:local"}],
        }
        assert policy.build_candidates([issue_fixture(4853)], [open_pr]) == []
        open_pr["state"] = "CLOSED"
        found = policy.build_candidates([issue_fixture(4853)], [open_pr])
        assert [(c.kind, c.number) for c in found] == [("issue", 4853)]


def test_rival_pr_finds_the_oldest_other_open_pr_for_the_issue() -> None:
    rows = [
        pull(7, "chatgpt/4853-late", "Refs #4853"),
        pull(5, "feat/4853-early", "Implements #4853"),
        pull(3, "feat/9-other", "Closes #9"),
        pull(2, "feat/4853-gone", "Closes #4853", state="closed"),
        pull(1, BRANCH, "Closes #4853"),
    ]
    rival = guard.rival_pr(REPO, 4853, BRANCH, lambda endpoint: rows)
    assert rival is not None and rival["number"] == 5
    assert guard.rival_pr(REPO, 4853, BRANCH, lambda endpoint: rows[2:]) is None
    assert guard.skipped(rival)["work_pr"] == 5


def test_publish_skips_opening_a_pr_when_another_open_pr_targets_the_issue(harness: dict) -> None:  # noqa: F811
    harness["comments"].append(pull(6108, "chatgpt/4853-p0", "Refs #4853"))
    result = handoff.publish(REPO, RUN)
    assert result["saved"] and not result["published"] and result["work_pr"] == 6108
    assert not any(call[0].endswith("/pulls") for call in harness["calls"])
    assert harness["drafts"] == []


def test_publish_still_opens_the_pr_when_no_other_pr_targets_the_issue(harness: dict) -> None:  # noqa: F811
    harness["comments"].append(pull(6108, "chatgpt/9-other", "Refs #9"))
    result = handoff.publish(REPO, RUN)
    assert result["published"]
    assert any(call[0].endswith("/pulls") for call in harness["calls"])

def test_an_explicit_checkpoint_slice_is_not_a_blanket_issue_claim() -> None:
    ref = "factory/work-checkpoints/issue-4853/model/123"
    partial = pull(12, ref, "Part of #4853.\nA2: review one operation.")
    assert guard.claims(partial) == 4853
    assert guard.whole_issue_claims(partial) is None
    # The checkpoint is retained if the new work's scope cannot yet be proven.
    assert guard.rival_pr(REPO, 4853, "another/slice", lambda _: [partial]) == partial
    partial["head"]["sha"] = "a" * 40
    partial["base"] = {"sha": "f" * 40}

    def read(path: str) -> dict:
        if path.startswith("git/ref"):
            return {"object": {"sha": "b" * 40}}
        endpoint = "new.py" if "b" * 40 in path else "original.py"
        return {"merge_base_commit": {"sha": "c" * 40}, "files": [
            {"filename": endpoint, "status": "modified", "sha": "d" * 40,
             "patch": "@@ -1 +1 @@\n-old\n+new", "additions": 1, "deletions": 1},
        ]}

    assert guard.rival_pr(REPO, 4853, "another/slice", lambda _: [partial], read) is None
