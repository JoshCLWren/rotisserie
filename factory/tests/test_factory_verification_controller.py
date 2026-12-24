"""Run a real SQLite/libSQL claim through the trusted evidence-only Entry path."""

from __future__ import annotations

import copy
import json
import subprocess
from pathlib import Path

import pytest

import factory_review_policy as policy
import factory_state_ledger as ledger
import factory_verification_contract as checks
import factory_verification_controller as controller
from factory_work_policy_candidates import body_depends_on_unresolved, build_candidates
from tests import turso_support as support

ISSUE = 5955
DEPENDENT = 5956
PR = 5939


def git(*args: str) -> str:
    return subprocess.check_output(["git", *args], text=True).strip()


def body(checks_list: list[dict] | None = None, *, prior: bool = True) -> str:
    contract = {"checks": checks_list if checks_list is not None else [
        {"criterion": "A1", "kind": "absent", "paths": ["frontend/src"], "text": "/v1/bug-reports/"},
        {"criterion": "A2", "kind": "contains", "paths": ["frontend/src/service.py"], "text": "/v2/bugReports"},
        {"criterion": "A2", "kind": "ci", "workflow": "ci.yml", "job": "Focused Vitest"},
    ]}
    if prior:
        contract["prior_pr"] = PR
    return (
        "<!-- example-factory-split-child-v1:parent-5718:index-3 -->\n\n"
        "Part of #5718.\n\nWork type: acceptance-only\n\n"
        "## Acceptance criteria\n- No legacy callers.\n- Canonical caller and focused test.\n\n"
        "## Verification checks\n```json\n" + json.dumps(contract) + "\n```\n"
    )


class GitHub:
    def __init__(self, repo: str, head: str, merge: str, worker: str, pr_head: str) -> None:
        self.repo, self.head, self.merge = repo, head, merge
        self.pr_head = pr_head
        self.pr_ref = "factory/17-5955-existing"
        stamp = "2026-01-01T00:00:00Z"
        self.review = {"user": {"login": "github-actions[bot]"}, "created_at": stamp, "updated_at": stamp,
                       "body": policy.review_marker(pr=PR, head=pr_head, reviewer="31", producer="17", verdict="approve")}
        # The prior head's author is resolved (marker + trailer on the topic
        # commit) and reviewer 31's executed model is recorded as a
        # different model, so the cross-model gate can pass (issue #544).
        self.pr_comments = [
            self.review,
            {"user": {"login": "github-actions[bot]"}, "created_at": stamp, "updated_at": stamp,
             "body": policy.agent_model_author_marker(
                 pr=PR, head=pr_head, model="provider-author-model", agent="17")},
            {"user": {"login": "github-actions[bot]"}, "created_at": stamp, "updated_at": stamp,
             "body": policy.reviewer_model_marker(
                 pr=PR, head=pr_head, reviewer_model="provider-alt-model", reviewer_agent="31")},
        ]
        self.pr_comment_limit: int | None = None
        self.row = {"number": ISSUE, "state": "open", "body": body(),
                    "labels": [{"name": n} for n in ("factory", f"factory:{worker}", "factory:building")]}
        self.comments: list[dict] = []
        self.events: list[dict] = []
        self.close_calls = 0
        self.open_dependencies: list[int] = []
        self.dependencies_known = True
        self.trusted_body = True
        self.successor = False
        self.job_conclusion = "success"
        self.close_lost = False

    def api(self, path: str, *args: str, payload=None):
        if path == "git/ref/heads/main":
            return {"object": {"sha": self.head}}
        if path == f"issues/{ISSUE}":
            return copy.deepcopy(self.row)
        if path.startswith("pulls?state=open"):
            return [[{"head": {"ref": "factory/17-5955-existing"}, "body": "Part of #5955."}]] if self.successor else [[]]
        if path == f"pulls/{PR}":
            return {"number": PR, "merged": True, "merge_commit_sha": self.merge, "merged_at": "2026-01-02T00:00:00Z",
                    "head": {"sha": self.pr_head, "ref": self.pr_ref}, "comments": len(self.pr_comments),
                    "base": {"ref": "main", "repo": {"full_name": self.repo}}}
        if path.startswith(f"issues/{PR}/comments"):
            page = int(path.split("&page=")[1])
            visible = self.pr_comments[:self.pr_comment_limit][(page - 1) * 100:page * 100]
            return [{"id": i, **comment} for i, comment in enumerate(visible, (page - 1) * 100 + 1)]
        if path == f"commits/{self.pr_head}":
            return {"sha": self.pr_head, "parents": [{"sha": git("rev-parse", self.pr_head + "^")}],
                    "commit": {"message": git("log", "-1", "--format=%B", self.pr_head)}}
        if path == f"compare/{self.merge}...{self.head}":
            return {"status": "ahead", "merge_base_commit": {"sha": self.merge}}
        if path.startswith("actions/workflows/ci.yml/runs?"):
            return {"total_count": 1, "workflow_runs": [{
                "id": 101, "head_sha": self.head, "head_branch": "main", "event": "push",
                "path": ".github/workflows/ci.yml", "head_repository": {"full_name": self.repo},
                "status": "completed", "run_attempt": 1,
            }]}
        if path == "actions/runs/101/jobs?per_page=100":
            return {"total_count": 1, "jobs": [{"id": 102, "name": "Focused Vitest",
                    "head_sha": self.head, "run_id": 101, "run_attempt": 1,
                    "status": "completed", "conclusion": self.job_conclusion}]}
        if path.startswith(f"issues/{ISSUE}/comments"):
            if payload:
                self.comments.append({"user": {"login": "github-actions[bot]"}, **payload})
            return [self.comments]
        if path.startswith(f"issues/{ISSUE}/events"):
            return [self.events]
        raise AssertionError(path)

    def close(self, number: int) -> None:
        assert number == ISSUE and self.row["state"] == "open"
        self.close_calls += 1
        self.row.update(state="closed", state_reason="completed")
        self.events.append({"event": "closed", "actor": {"login": "github-actions[bot]"},
                            "created_at": "9999-01-01T00:00:00Z"})
        if self.close_lost:
            raise RuntimeError("lost close response")

    def replace_labels(self, number: int, labels: list[str]) -> None:
        assert number == ISSUE
        self.row["labels"] = [{"name": label} for label in labels]

    def labels(self) -> set[str]:
        return {row["name"] for row in self.row["labels"]}


@pytest.fixture(params=support.kinds())
def env(request, tmp_path: Path, monkeypatch):
    with support.bound(request.param, tmp_path / "state.sqlite", monkeypatch) as (db, repo):
        checkout = tmp_path / "checkout"
        checkout.mkdir()
        monkeypatch.chdir(checkout)
        git("init", "-q")
        git("config", "user.email", "test@example.invalid")
        git("config", "user.name", "Verification test")
        git("checkout", "-qb", "main")
        git("commit", "--allow-empty", "-qm", "Initial main")
        git("checkout", "-qb", "topic")
        source = checkout / "frontend/src/service.py"
        source.parent.mkdir(parents=True)
        source.write_text('path = "/v2/bugReports"\n')
        git("add", ".")
        git("commit", "-qm", "Previously merged caller migration\n\nModel: provider-author-model")
        pr_head = git("rev-parse", "HEAD")
        git("checkout", "-q", "main")
        git("merge", "--squash", "topic")
        git("commit", "-qm", "Squashed caller migration")
        merge = git("rev-parse", "HEAD")
        git("commit", "--allow-empty", "-qm", "Later main revision")
        head = git("rev-parse", "HEAD")
        worker = support.uncapped_workers(1)[0]
        claim = ledger.acquire_lease(repo, worker, [ISSUE])
        assert claim
        host = GitHub(repo, head, merge, worker, pr_head)
        monkeypatch.setattr(controller.closure, "_declared_dependency_blockers",
                            lambda *_: (host.open_dependencies, host.dependencies_known))
        monkeypatch.setattr(controller.closure, "_reopened_by_person", lambda *_: False)
        monkeypatch.setattr(controller, "_trusted_body", lambda *_: host.trusted_body)
        monkeypatch.setattr(controller.closure, "_close_issue", host.close)
        monkeypatch.setattr(controller.closure, "_replace_labels", host.replace_labels)
        context = {"kind": "issue", "number": ISSUE, "worker": worker, "claim_id": claim,
                   "head": "", "branch": "", "stage": "factory:building"}
        yield db, repo, host, context


def assign(env):
    _, repo, host, context = env
    return controller.dispatch(repo, context, host.row, host.api)


def execute(env, assignment, run="900"):
    _, repo, host, context = env
    return controller.execute(repo, assignment, context["worker"], run, host.api)


def dependent_blocked(host):
    open_issues = {ISSUE, DEPENDENT} if host.row["state"] == "open" else {DEPENDENT}
    dependent = {"number": DEPENDENT, "title": "Dependent", "state": "OPEN",
                 "body": "Depends on #5955", "labels": [{"name": "factory"}, {"name": "factory:unowned"}]}
    rows = [dependent] + ([host.row] if ISSUE in open_issues else [])
    blocked = body_depends_on_unresolved(dependent["body"], open_issues)
    assert (DEPENDENT not in {c.number for c in build_candidates(rows, [])}) == blocked
    return blocked


def test_verified_child_closes_without_code_or_pr_and_releases_dependent(env):
    db, repo, host, context = env
    assert dependent_blocked(host)
    assignment = assign(env)
    assert assignment["action"] == "verify"
    result = execute(env, assignment)
    assert result["status"] == "verified"
    assert result["prior_delivery"]["merge_revision"] == host.merge
    assert result["prior_delivery"]["reviewed_head"] == host.pr_head
    assert git("merge-base", host.merge, host.head) == host.merge
    assert git("merge-base", host.pr_head, host.head) != host.pr_head
    assert len(result["observations"]) == 2
    comment = host.comments[0]["body"]
    assert host.head in comment and host.merge in comment
    assert "git grep absent" in comment and "no match" in comment
    assert "Actions run 101 job 102" in comment
    assert not dependent_blocked(host) and host.close_calls == 1
    assert host.labels() == {"factory", "ralph-status:done"}
    assert git("status", "--porcelain") == "" and git("rev-parse", "HEAD") == host.head
    assert ledger.target_lease(repo, ISSUE) is None
    assert execute(env, assignment)["status"] == "verified" and host.close_calls == 1
    assert support.count(db, "SELECT count(*) AS n FROM factory_state_events WHERE repo=:r AND event_type='verification_outcome'", r=repo) == 1
    runtime = controller._read(repo, "runtime:900")
    assert runtime["action_kind"] == "verify" and runtime["verification_outcome"] == "verified"
    assert runtime["persisted_work"] is False and runtime["delivery_outcome"] == "none"
    assert result["merge_credit"] is False and result["deployment_credit"] is False
    assert runtime["model"] is None and runtime["source"] is None
    assert ledger.recorded_runtime_runs(repo, ["900"]) == {"900"}
    assert support.count(db, "SELECT count(*) AS n FROM factory_worker_metrics WHERE repo=:r", r=repo) == 0


def test_failing_regression_releases_for_real_implementation(env):
    _, repo, host, context = env
    host.job_conclusion = "failure"
    result = execute(env, assign(env))
    assert result["status"] == "implementation-required"
    assert dependent_blocked(host) and host.close_calls == 0
    assert "factory:unowned" in host.labels()
    new = ledger.acquire_lease(repo, context["worker"], [ISSUE])
    assert new
    host.row["labels"] = [{"name": n} for n in ("factory", f"factory:{context['worker']}", "factory:building")]
    next_assignment = controller.dispatch(repo, context | {"claim_id": new}, host.row, host.api)
    assert next_assignment["action"] == "implement"


def test_missing_or_authenticated_qa_holds_without_completion(env):
    _, _, host, _ = env
    host.row["body"] = body([
        {"criterion": "A1", "kind": "authenticated-qa"},
        {"criterion": "A2", "kind": "authenticated-qa"},
    ], prior=False)
    result = execute(env, assign(env))
    assert result["status"] == "capability-blocked"
    assert host.close_calls == 0 and dependent_blocked(host)
    assert "factory:blocked" in host.labels()


@pytest.mark.parametrize("case", ["missing", "conflicting", "incomplete", "manual", "untrusted", "dependency", "successor", "stale"])
def test_unverified_work_never_releases_dependent(env, case):
    _, _, host, _ = env
    if case == "missing":
        host.row["body"] = "Work type: acceptance-only\n\n## Acceptance criteria\n- Verify behavior."
    elif case == "conflicting":
        host.row["body"] = body([
            {"criterion": "A1", "kind": "contains", "paths": ["frontend/src"], "text": "same"},
            {"criterion": "A2", "kind": "absent", "paths": ["frontend/src"], "text": "same"},
        ])
    elif case == "incomplete":
        host.row["body"] = body([{"criterion": "A1", "kind": "absent", "paths": ["frontend/src"], "text": "missing"}])
    elif case == "manual":
        host.row["body"] += "\n<!-- factory-execution:manual-only -->"
    elif case == "untrusted":
        host.trusted_body = False
    elif case == "dependency":
        host.open_dependencies = [999]
    elif case == "successor":
        host.successor = True
    assignment = assign(env)
    if case == "stale":
        host.head = "b" * 40
    result = execute(env, assignment)
    assert result["status"] != "verified" and host.close_calls == 0
    assert dependent_blocked(host)


def test_forged_assignment_or_expired_claim_cannot_close(env):
    db, repo, host, context = env
    assignment = assign(env)
    with pytest.raises(RuntimeError, match="not attested"):
        execute(env, assignment | {"issue_digest": "0" * 64})
    with pytest.raises(RuntimeError, match="not attested"):
        execute(env, assignment | {"claim_id": "forged"})
    support.expire(db, repo, context["claim_id"])
    with pytest.raises(RuntimeError, match="no longer current"):
        execute(env, assignment)
    assert host.close_calls == 0 and dependent_blocked(host)


def test_lost_close_response_reconciles_without_duplicate_completion(env):
    _, _, host, _ = env
    host.close_lost = True
    assignment = assign(env)
    with pytest.raises(RuntimeError, match="lost close response"):
        execute(env, assignment)
    assert host.close_calls == 1 and host.row["state"] == "closed"
    assert execute(env, assignment)["status"] == "verified"
    assert host.close_calls == 1
    with pytest.raises(RuntimeError, match="replayed"):
        execute(env, assignment, run="901")


def test_contract_cannot_execute_shell_or_accept_duplicate_json_fields():
    invalid = body([{"criterion": "A1", "kind": "shell", "command": "echo pass"}])
    with pytest.raises(checks.ContractError):
        checks.plan(invalid)
    with pytest.raises(checks.ContractError):
        checks.plan(body().replace('"prior_pr": 5939', '"prior_pr": 5939, "prior_pr": 9999'))


@pytest.mark.parametrize("actor_type,login,edited,split,expected", [
    ("User", "owner", False, True, True),
    ("User", "owner", True, True, True),
    ("Bot", "github-actions", False, True, False),
    ("Bot", "github-actions", False, False, True),
    ("Bot", "worker-app", True, False, False),
    ("User", "other", True, True, False),
])
def test_contract_authority_is_live_and_split_model_cannot_authorize_closure(
    monkeypatch, actor_type, login, edited, split, expected,
):
    value = body() if split else body().split("\\n", 1)[-1]
    if not split:
        value = value.replace("<!-- example-factory-split-child-v1:parent-5718:index-3 -->", "")
    actor = {"__typename": actor_type, "login": login}
    node = {"number": ISSUE, "body": value, "author": actor,
            "editor": actor if edited else None, "lastEditedAt": "2026-11-29T00:00:00Z" if edited else None}
    monkeypatch.setattr(controller.closure, "_run_gh", lambda *_: json.dumps(
        {"data": {"repository": {"issue": node}}}
    ))
    assert controller._trusted_body("owner/repo", ISSUE, value) is expected
    assert not controller._trusted_body("owner/repo", ISSUE, value + "changed")


@pytest.mark.parametrize("defect", ["stale-head", "after-merge", "untrusted", "self-review", "repair"])
def test_prior_review_must_authorize_the_exact_squashed_head(env, defect):
    _, _, host, _ = env
    if defect == "stale-head":
        host.review["body"] = host.review["body"].replace(host.pr_head, host.merge)
    elif defect == "after-merge":
        host.review["created_at"] = host.review["updated_at"] = "2026-02-01T00:00:00Z"
    elif defect == "untrusted":
        host.review["user"]["login"] = "untrusted-worker"
    elif defect == "self-review":
        host.review["body"] = host.review["body"].replace("reviewer-31", "reviewer-17")
    else:
        host.review["body"] = host.review["body"].replace("verdict-approve", "verdict-repair")
    result = execute(env, assign(env))
    assert result["status"] == "unverified"
    assert not result["prior_delivery"]["reviewed_head"]
    assert dependent_blocked(host) and host.close_calls == 0

def test_review_that_predates_merge_but_was_edited_afterwards_cannot_authorize(env):
    _, _, host, _ = env
    host.review["updated_at"] = "2026-02-01T00:00:00Z"
    assert execute(env, assign(env))["status"] == "capability-blocked"
    assert dependent_blocked(host) and host.close_calls == 0


@pytest.mark.parametrize(("attestation", "verified"), [
    ("before-repair", False), ("other-approver", False), ("current-approver", True),
])
def test_review_model_attestation_must_survive_repair_and_match_the_approver(env, attestation, verified):
    _, _, host, _ = env

    def semantic(reviewer, verdict):
        return policy.review_marker(pr=PR, head=host.pr_head, reviewer=reviewer,
                                    producer="17", verdict=verdict)

    def runtime(reviewer):
        return policy.reviewer_model_marker(pr=PR, head=host.pr_head,
                                            reviewer_model="provider-alt-model", reviewer_agent=reviewer)

    author = policy.agent_model_author_marker(pr=PR, head=host.pr_head, model="provider-author-model", agent="17")
    bodies = [author, semantic("31", "approve"), runtime("31"), semantic("40", "repair"),
              semantic("32", "approve")]
    if attestation != "before-repair":
        bodies += [runtime("32" if verified else "31")]
    host.pr_comments = [host.review | {"body": body} for body in bodies]
    result = execute(env, assign(env))
    assert result["status"] == ("verified" if verified else "unverified")
    assert host.close_calls == int(verified)


def test_incomplete_prior_review_history_blocks_verification(env):
    _, _, host, _ = env
    host.pr_comments *= 1001
    assert execute(env, assign(env))["status"] == "capability-blocked"
    assert host.close_calls == 0

@pytest.mark.parametrize(("case", "reviewer", "producer", "verified"), [
    ("independent", "31", "17", True),
    ("producer", "17", "17", False),
    ("unknown", "31", None, False),
    ("contradiction", "31", "17", False),
])
def test_checkpoint_uses_historical_producer_not_current_pr_metadata(env, case, reviewer, producer, verified):
    _, _, host, _ = env
    host.pr_ref = "factory/checkpoint-abcdef0"
    host.review["body"] = policy.review_marker(
        pr=PR, head=host.pr_head, reviewer=reviewer, producer=producer, verdict="approve")
    if case == "contradiction":
        other = policy.review_marker(pr=PR, head=host.pr_head, reviewer="32", producer="19", verdict="approve")
        host.pr_comments.append(host.review | {"body": other})
    result = execute(env, assign(env))
    assert result["status"] == ("verified" if verified else "unverified")
    assert host.close_calls == int(verified)


REPLAY_HEAD = "a" * 40
REPLAY_OLD = "b" * 40
REPLAY_STAMP = "2026-01-01T00:00:00Z"
REPLAY_ROW = {"merged_at": "2026-01-02T00:00:00Z"}


def _replay_comment(body: str) -> dict:
    return {"user": {"login": "github-actions[bot]"}, "created_at": REPLAY_STAMP,
            "updated_at": REPLAY_STAMP, "body": body}


class _Replay:
    """Serves the exact-head comment pages and head commit `_authorized_head` reads."""

    def __init__(self, comments: list[dict]) -> None:
        self.comments = comments

    def __call__(self, path: str):
        if path.startswith(f"issues/{PR}/comments"):
            page = int(path.split("&page=")[1])
            visible = self.comments[(page - 1) * 100:page * 100]
            return [{"id": i, **comment} for i, comment in enumerate(visible, (page - 1) * 100 + 1)]
        if path == f"commits/{REPLAY_HEAD}":
            return {"sha": REPLAY_HEAD, "parents": [{"sha": REPLAY_OLD}],
                    "commit": {"message": "work"}}
        return {}


def _replay_bodies(*, reviewer_model: str = "provider-alt-model", approval: bool = True,
                   head_author: bool = False, contributor: bool = False) -> list[dict]:
    bodies = [policy.agent_model_author_marker(
        pr=PR, head=REPLAY_HEAD if head_author else REPLAY_OLD,
        model="provider-author-model", agent="17")]
    if contributor:
        bodies.append(policy.head_contributor_marker(pr=PR, head=REPLAY_HEAD, worker="43", epoch=1))
    if approval:
        bodies.append(policy.review_marker(
            pr=PR, head=REPLAY_HEAD, reviewer="31", producer="17", verdict="approve"))
        bodies.append(policy.reviewer_model_marker(
            pr=PR, head=REPLAY_HEAD, reviewer_model=reviewer_model, reviewer_agent="31"))
    return [_replay_comment(body) for body in bodies]


def _authorized(comments: list[dict]) -> bool:
    return checks._authorized_head(_Replay(comments), REPLAY_ROW | {"comments": len(comments)}, PR, REPLAY_HEAD)


def test_unattributable_head_with_recorded_approval_authorizes_replay() -> None:
    """Unknown head author assumed distinct (owner call 2026-12-24): a distinct
    recorded approval authorizes; the known earlier contributor does not (#890)."""
    assert _authorized(_replay_bodies())
    assert not _authorized(_replay_bodies(reviewer_model="provider-author-model"))


def test_unrecorded_worker_head_with_recorded_approval_authorizes_replay() -> None:
    assert _authorized(_replay_bodies(contributor=True))


def test_resolved_head_self_review_still_fails_replay() -> None:
    assert not _authorized(_replay_bodies(
        reviewer_model="provider-author-model", head_author=True))


def test_unresolved_head_without_approval_still_fails_replay() -> None:
    assert not _authorized(_replay_bodies(approval=False))
    assert not _authorized(_replay_bodies(approval=False, contributor=True))


def test_short_history_must_not_hide_premerge_repair_or_close_child(env):
    _, _, host, _ = env
    host.pr_comments.append(host.review | {"body": policy.review_marker(
        pr=PR, head=host.pr_head, reviewer="31", producer="17", verdict="repair")})
    # The PR resource still declares the full count; the comments response
    # silently ends one entry early, hiding the later repair veto.
    host.pr_comment_limit = len(host.pr_comments) - 1
    result = execute(env, assign(env))
    assert result["status"] == "capability-blocked", result
    assert dependent_blocked(host) and host.close_calls == 0


@pytest.mark.parametrize("defect", ["duplicate-id", "missing-body", "missing-count"])
def test_replay_requires_complete_record_evidence(defect):
    comments = _replay_bodies()
    row = REPLAY_ROW | {"comments": len(comments)}
    if defect == "duplicate-id":
        comments[-1]["id"] = 1
    elif defect == "missing-body":
        del comments[-1]["body"]
    else:
        del row["comments"]
    with pytest.raises(checks.ContractError):
        checks._authorized_head(_Replay(comments), row, PR, REPLAY_HEAD)
