"""Actual dispatch, verification Entry, and worker scope after a partial merge."""
from __future__ import annotations

import json

import pytest

import factory_partial_dispatch as dispatch
import factory_verification_controller as controller
from factory_partial_reconciliation import History, disposition, history, mission, partial_target
from tests.test_factory_verification_controller import ISSUE, PR, assign, env, execute  # noqa: F401


def _original(env, *, failed=False):
    _, repo, host, _ = env
    # This is the original implementation issue, not an acceptance-only child.
    host.row["body"] = "## Acceptance criteria" + host.row["body"].split("## Acceptance criteria", 1)[1]
    original = host.api

    def api(path, *args, **kwargs):
        if path.startswith(f"issues/{ISSUE}/timeline?"):
            return [[{"event": "cross-referenced", "source": {"issue": {
                "number": PR, "pull_request": {}, "repository_url": f"https://api.github.com/repos/{repo}"
            }}}]]
        row = original(path, *args, **kwargs)
        if path == f"pulls/{PR}":
            row.update(body=f"Part of #{ISSUE}.", created_at="2025-12-01T00:00:00Z", state="closed")
        return row

    host.api = api
    if failed:
        host.job_conclusion = "failure"
    return repo, host


def test_current_main_can_finish_original_issue_via_existing_fenced_verifier(env):
    _original(env)
    assignment = assign(env)
    assert assignment["action"] == "verify" and assignment["partial_pr"] == PR
    result = execute(env, assignment)
    assert result["status"] == "verified" and result["prior_delivery"]["ancestor"]
    assert env[2].close_calls == 1 and result["delivery_outcome"] == "none"


def test_a_failed_check_dispatches_only_the_observed_remainder(env, monkeypatch):
    repo, host = _original(env, failed=True)
    assignment = assign(env)
    result = execute(env, assignment)
    assert result["status"] == "implementation-required" and host.close_calls == 0
    new = controller.ledger.acquire_lease(repo, env[3]["worker"], [ISSUE])
    assert new
    resumed = controller.dispatch(repo, env[3] | {"claim_id": new}, host.row, host.api)
    assert resumed["remaining_criteria"] == ["A2"]
    monkeypatch.setenv("FACTORY_ASSIGNMENT", json.dumps(resumed))
    monkeypatch.setattr(dispatch, "GhCli", lambda _: host)
    scoped = dispatch.worker_mission(repo, ISSUE)
    assert "A2:" in scoped and "A1:" not in scoped and f"#{PR}" in scoped
    host.head = "d" * 40
    with pytest.raises(ValueError, match="stale"):
        dispatch.worker_mission(repo, ISSUE)


def test_original_issue_with_extra_requirements_never_uses_a_narrower_plan(env):
    _, host = _original(env)
    host.row["body"] = "## Scope\n- Also deliver a migration.\n" + host.row["body"]
    assert "action" not in assign(env)
    assert host.close_calls == 0


def test_live_successor_owns_remainder_even_after_old_cross_reference(env):
    repo, host = _original(env)
    base = host.api

    def api(path, *args):
        if path.startswith("pulls?state=open"):
            return [[{"number": 81, "head": {"ref": "fix"}, "body": f"Fixes #{ISSUE}"}]]
        return base(path, *args)

    found = history(repo, ISSUE, api)
    assert found == History((PR,), (81,))
    assert disposition(host.row["body"], found) == "continue-pr:#81"
    with pytest.raises(ValueError, match="existing PR"):
        mission(ISSUE, host.row["body"], host.head, found)


def test_related_foreign_and_closed_unmerged_are_not_delivery():
    repo = "owner/project"
    rows = {"pulls/5": {"number": 5, "head": {"ref": "local/x"}, "body": "Related to #8",
                        "base": {"repo": {"full_name": repo}, "ref": "main"}, "merged": True},
            "pulls/6": {"number": 6, "head": {"ref": "local/x"}, "body": "Part of #8.",
                        "base": {"repo": {"full_name": repo}, "ref": "main"}, "state": "closed", "merged": False}}
    def api(path, *args):
        if path.startswith("issues/8/timeline"):
            return [[{"event": "cross-referenced", "source": {"issue": {
                "number": n, "repository_url": f"https://api.github.com/repos/{slug}", "pull_request": {}
            }}} for n, slug in ((5, repo), (6, repo), (9, "other/project"))]]
        return rows[path]
    assert history(repo, 8, api) == History((), ())
    assert partial_target("", "Does not close #8.") is None


def test_checked_work_narrows_scope_but_never_proves_completion():
    rubric = "## Acceptance criteria\n- [x] Write the adapter.\n- [ ] Verify on production."
    found = History((3,), ())
    assert disposition(rubric, found) == "verify-remaining-evidence"
    text = mission(8, rubric, "a" * 40, found)
    assert "do not start an implementation" in text and "Verify on production" in text
    assert "Write the adapter" not in text
    rubric = rubric.replace("Verify on production.", "Wire the adapter.")
    assert "A2:" in mission(8, rubric, "a" * 40, found)
    assert "A1:" not in mission(8, rubric, "a" * 40, found)


def test_nonclosing_direct_merge_still_requires_pr_identity_and_repository():
    calls = []
    def api(path, *args):
        calls.append(path)
        if path.startswith("issues/8/timeline") or path.startswith("pulls?state=open"):
            return [[]]
        return {"number": 7, "body": "Part of #8.", "head": {"ref": "local/a"},
                "base": {"ref": "main", "repo": {"full_name": "owner/project"}}, "merged": True}

    assert history("owner/project", 8, api, direct=7).merged == (7,)
    assert "pulls/7" in calls
    assert history("another/project", 8, api, direct=7).merged == ()


def test_durable_review_only_narrows_scope_while_its_cited_blob_survives(monkeypatch):
    import factory_partial_coverage as coverage

    repo, head, main, merge = "owner/project", "a" * 40, "b" * 40, "c" * 40
    body = "## Acceptance criteria\n- Write the adapter.\n- Wire up the adapter."
    proof = coverage.acceptance.marker(8, head, body)
    report = {"issue": 8, "head": head, "issue_digest": coverage.acceptance.digest(body), "items": [
        {"id": "A1", "status": "pass", "file": "adapter.py:3",
         "evidence": "The changed source defines the adapter interface.", "test": "test_adapter constructs the interface"},
        {"id": "A2", "status": "remaining", "evidence": "Application registration has not been delivered."},
    ]}
    approve = coverage.policy.review_marker(pr=7, head=head, reviewer="31", producer="17", verdict="approve")
    comment = {"user": {"login": "github-actions[bot]"}, "created_at": "2025-12-01T00:00:00Z",
               "updated_at": "2025-12-01T00:00:00Z"}
    comments = [comment | {"body": proof}, comment | {"body": "\n".join(
        [approve, proof, coverage.acceptance.PREFIX + json.dumps(report)])}]
    blob = {"type": "file", "sha": "d" * 40}
    data = {"pulls/7": {"number": 7, "merged": True, "base": {"ref": "main", "repo": {"full_name": repo}},
                        "head": {"sha": head}, "merge_commit_sha": merge, "merged_at": "2025-12-02T00:00:00Z"},
            "issues/7/comments?per_page=100": [comments], "pulls/7/files?per_page=100": [[{
                "filename": "adapter.py", "sha": blob["sha"], "status": "added"}]],
            f"compare/{merge}...{main}": {"status": "ahead", "merge_base_commit": {"sha": merge}},
            f"contents/adapter.py?ref={main}": blob}
    monkeypatch.setattr(coverage, "_authorized_head", lambda *_: True)
    def api(path, *args):
        return data[path]
    covered = coverage.merged_passes(api, repo, 7, 8, body, main)
    assert covered == {"A1"}
    found = History((7,), ())
    scope = mission(8, body, main, found, covered=frozenset(covered))
    assert "A1:" not in scope and "A2:" in scope
    assert "A1:" in mission(8, body, main, found, ("A1",), covered=frozenset(covered))
    blob["sha"] = "e" * 40
    assert coverage.merged_passes(api, repo, 7, 8, body, main) == set()
    blob["sha"] = "d" * 40
    comments.pop()
    assert coverage.merged_passes(api, repo, 7, 8, body, main) == set()
