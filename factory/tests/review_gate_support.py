"""Shared fixed-model review-gate fixtures and trusted-controller bindings."""
from __future__ import annotations

import importlib.util
import importlib
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from types import ModuleType
from typing import Any

from pytest import MonkeyPatch




SCRIPTS = Path(__file__).resolve().parents[1] / ".github" / "scripts"


WORKFLOWS = Path(__file__).resolve().parents[2] / ".github" / "workflows"


sys.path.insert(0, str(SCRIPTS))


_review_policy = importlib.import_module("factory_review_policy")


approval_can_promote = _review_policy.approval_can_promote


current_head_approvers = _review_policy.current_head_approvers


current_head_contributors = _review_policy.current_head_contributors


head_contributor_marker = _review_policy.head_contributor_marker


head_contributor_provenance = _review_policy.head_contributor_provenance


head_has_authorized_approval = _review_policy.head_has_authorized_approval


head_has_cross_model_review = _review_policy.head_has_cross_model_review


agent_model_author_marker = _review_policy.agent_model_author_marker


agent_model_review_marker = _review_policy.agent_model_review_marker


controller_comment_bodies = _review_policy.controller_comment_bodies


cursor_agent_ids_from_text = _review_policy.cursor_agent_ids_from_text


normalize_model_family = _review_policy.normalize_model_family


parse_head_contributor_marker = _review_policy.parse_head_contributor_marker


recorded_pr_contributors = _review_policy.recorded_pr_contributors


producer_worker_from_pr = _review_policy.producer_worker_from_pr


review_marker = _review_policy.review_marker


REVIEWED_HEAD = "a" * 40


MOVED_HEAD = "b" * 40


def load_review_controller() -> ModuleType:
    """Load the hyphenated controller script as a testable module."""
    path = SCRIPTS / "factory-review-controller.py"
    spec = importlib.util.spec_from_file_location("factory_review_controller", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def pr_payload(
    *,
    worker: str = "43",
    head: str = REVIEWED_HEAD,
    branch_worker: str = "43",
) -> dict[str, Any]:
    """Build a minimal leased factory review PR."""
    return {
        "state": "OPEN",
        "isDraft": False,
        "mergeable": "MERGEABLE",
        "headRefOid": head,
        "headRefName": f"factory/{branch_worker}-1386-opencode-free",
        "body": (
            "Closes #1386.\n\n"
            f"Worker: opencode-free-model-factory-{branch_worker}\n"
        ),
        "labels": [
            {"name": "factory"},
            {"name": f"factory:{worker}"},
            {"name": "factory:review"},
        ],
    }


def review_gate_fixture(status: str = "eligible") -> object:
    """A typed review-eligibility verdict for controller tests."""
    return _review_policy.ReviewEligibility(
        eligible=status == "eligible",
        status=status,
        author_models=("opencode-go-hy4-flash-free",),
        qualifying=("glm-4.6",) if status == "eligible" else (),
        self_reviews=("opencode-go-hy4-flash-free",) if status == "self-review" else (),
        cleared_agents=(),
        reason=f"fixture {status}",
    )


def wire_controller(
    monkeypatch: MonkeyPatch,
    module: ModuleType,
    payloads: list[dict[str, Any]],
    *,
    comments: Sequence[str] = (),
    mechanical: bool | str = True,
    include_diff_inspection: bool = True,
) -> tuple[list[dict[str, object]], list[dict[str, object]], list[list[str]]]:
    """Replace GitHub I/O with deterministic state capture."""
    payload_iter = iter(payloads)
    transitions: list[dict[str, object]] = []
    posted: list[dict[str, object]] = []
    commands: list[list[str]] = []

    monkeypatch.setattr(module, "pr_json", lambda _pr: next(payload_iter))
    monkeypatch.setattr(module, "target_owned_by_worker", lambda _number, _worker: True)
    monkeypatch.setattr(module, "target_json", lambda _number: {"state": "open", "body": "## Scope\n- sample"})
    monkeypatch.setattr(module.issue_acceptance, "validate", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(
        module, "implementation_delivery_gate",
        lambda *_args: {"decision": "pass", "reason": "fixture"},
    )
    excerpt_text = "git diff HEAD~1\nsemantic findings" if include_diff_inspection else "semantic findings"
    monkeypatch.setattr(
        module,
        "review_excerpt",
        lambda _path, **_kwargs: excerpt_text,
    )
    monkeypatch.setattr(module, "review_comment_bodies", lambda _pr: list(comments))
    monkeypatch.setattr(module, "model_comment_bodies", lambda _pr: list(comments))
    # Most tests exercise existing semantic/mechanical behavior; independently
    # test the fail-closed cross-model gate with an explicit override below.
    monkeypatch.setattr(module, "review_eligibility", lambda *_a, **_kw: review_gate_fixture())
    monkeypatch.setattr(
        module,
        "roster_model_for_worker",
        lambda worker: f"roster-model-{worker}",
    )
    if mechanical == "retry":
        gate_result = {"decision": "retry", "reason": "required checks are pending"}
    else:
        gate_result = {
            "decision": "pass" if mechanical else "deny",
            "reason": "green" if mechanical else "exact-head checks failed",
        }
    monkeypatch.setattr(
        module,
        "mechanical_merge_gate",
        lambda _pr, _head: gate_result,
    )
    monkeypatch.setattr(
        module,
        "transition_pr_and_linked_issue",
        lambda **kwargs: transitions.append(kwargs),
    )
    monkeypatch.setattr(
        module,
        "post_review_comment",
        lambda **kwargs: posted.append(kwargs),
    )
    # Ready-path review fixtures inspect controller decisions, not label I/O.
    # Dedicated tests below exercise the informational approval projection.
    monkeypatch.setattr(
        module, "set_review_approval_visibility", lambda _pr, _head: None,
    )
    # Fixtures represent a head that already carries the formal approval;
    # dedicated tests flip this to False for the awaiting-formal park.
    monkeypatch.setattr(module, "formal_head_approval", lambda *_a: True)

    class Result:
        returncode = 0
        stdout = ""
        stderr = ""

    monkeypatch.setattr(
        module,
        "run_gh",
        lambda args, **_kwargs: commands.append(list(args)) or Result(),
    )
    return transitions, posted, commands


def _gate_comments(*, author_model: str, reviewer_model: str, reviewer_agent: str = "17") -> list[str]:
    comments = producer_contribution()
    comments.append(
        agent_model_author_marker(pr=1390, head=REVIEWED_HEAD, model=author_model, agent="43")
    )
    comments.append(
        _review_policy.reviewer_model_marker(
            pr=1390, head=REVIEWED_HEAD, reviewer_model=reviewer_model, reviewer_agent=reviewer_agent
        )
    )
    return comments


def producer_contribution(*, worker: str = "43", model: str = "grok-4.6") -> list[str]:
    """Return the controller-written producer record a real factory PR carries."""
    return [
        contributor_comment(pr=1390, head=REVIEWED_HEAD, worker=worker, epoch=1),
        agent_model_author_marker(
            pr=1390,
            head=REVIEWED_HEAD,
            model=model,
            agent=worker,
        ),
    ]


def contributor_comment(*, pr: int = 123, head: str, worker: str, epoch: int) -> str:
    """Build the exact single-line comment the controller writes at push time."""
    return head_contributor_marker(pr=pr, head=head, worker=worker, epoch=epoch)


FACTORY_GIT_IDENTITY = (
    "opencode-free-model-factory[bot] "
    "<41898282+github-actions[bot]@users.noreply.github.com>"
)


def shared_factory_git_identity(repo: Path) -> str:
    """Return the one Git identity two different factory pushes share.

    Commits are made in a disposable repository owned by the repository owner's
    bot identity, which is what every fixed-model worker push uses. Worker
    identity is a local ``git config`` value, so two workers can produce
    byte-identical author and committer identities.
    """
    name, email = FACTORY_GIT_IDENTITY.split(" <")
    email = email.rstrip(">")
    repo.mkdir(parents=True, exist_ok=True)
    identity = (
        "-c",
        f"user.name={name}",
        "-c",
        f"user.email={email}",
        "-c",
        "commit.gpgsign=false",
        "-c",
        "core.hooksPath=/dev/null",
    )
    subprocess.run(
        ["git", "-C", str(repo), "-c", "init.defaultBranch=main", "init", "--quiet"],
        check=True,
        capture_output=True,
    )
    identities: list[str] = []
    for index in (1, 2):
        (repo / f"change-{index}.txt").write_text(f"{index}\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True, capture_output=True)
        subprocess.run(
            [
                "git",
                "-C",
                str(repo),
                *identity,
                "commit",
                "--quiet",
                "-m",
                f"factory: advance PR #3073 {index}",
            ],
            check=True,
            capture_output=True,
        )
        completed = subprocess.run(
            [
                "git",
                "-C",
                str(repo),
                "log",
                "-1",
                "--format=%an <%ae>%n%cn <%ce>",
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        author, committer = completed.stdout.strip().splitlines()[:2]
        assert author == committer == FACTORY_GIT_IDENTITY
        identities.append(author)
    assert identities[0] == identities[1]
    return identities[0]


def shell_function_body(source: str, name: str) -> str:
    """Return the body of one top-level shell function definition."""
    start = source.index(f"\n{name}() {{")
    end = source.index("\n}\n", start)
    return source[start:end]


def _cross_model_comments(
    *,
    pr: int = 1390,
    head: str = REVIEWED_HEAD,
    author_model: str = "grok-4.6",
    reviewer_model: str = "claude-opus-5-5",
    author_agent: str = "43",
    reviewer_agent: str = "17",
    include_author: bool = True,
) -> list[str]:
    """Build trusted provenance for one exact-head cross-model review.

    Args:
        pr: Pull request number.
        head: Commit SHA recorded on the markers.
        author_model: Model that authored the head.
        reviewer_model: Cursor cloud-agent model that reviewed the head.
        author_agent: Distinct author identity bound to the author marker.
        reviewer_agent: Distinct reviewer identity bound to the review marker.
        include_author: Whether to include the whole-body author marker.

    Returns:
        Comment bodies the merge gate reads.

    """
    comments = [
        contributor_comment(pr=pr, head=head, worker="43", epoch=1),
        review_marker(
            pr=pr,
            head=head,
            reviewer="17",
            producer="43",
            verdict="approve",
        ),
        agent_model_review_marker(
            pr=pr,
            head=head,
            author_model=author_model,
            reviewer_model=reviewer_model,
            author_agent=author_agent,
            reviewer_agent=reviewer_agent,
        ),
    ]
    if include_author:
        comments.append(
            agent_model_author_marker(
                pr=pr,
                head=head,
                model=author_model,
                agent=author_agent,
            )
        )
    return comments


def _reconcile_pr(*, author: str = "acme", branch: str = "factory/54-3437-z-ai") -> dict[str, Any]:
    return {
        "state": "OPEN",
        "headRefOid": REVIEWED_HEAD,
        "headRefName": branch,
        "body": "Closes #3437",
        "author": {"login": author},
        "labels": [
            {"name": "factory"},
            {"name": "factory:blocked"},
            {"name": "factory:unowned"},
        ],
    }


def reconcile_harness(
    monkeypatch: MonkeyPatch,
    module: ModuleType,
    *,
    pr: dict[str, Any],
    commit: dict[str, Any],
    comments: Sequence[str] = (),
    contributor_comments: Sequence[str] = (),
) -> tuple[list[list[str]], list[tuple[int, str, str]]]:
    """Wire the explicit reconciliation command against recorded evidence."""
    sent: list[list[str]] = []
    transitions: list[tuple[int, str, str]] = []
    monkeypatch.setattr(module, "pr_json", lambda _pr: pr)
    monkeypatch.setattr(module, "model_comment_bodies", lambda _pr: list(comments))
    monkeypatch.setattr(
        module, "review_comment_bodies", lambda _pr: list(contributor_comments)
    )
    monkeypatch.setattr(module, "gh_json", lambda _args: commit)
    monkeypatch.setattr(module, "run_gh", lambda args: sent.append(args))
    monkeypatch.setattr(
        module,
        "replace_factory_labels",
        lambda number, owner, stage: transitions.append((number, owner, stage)),
    )
    return sent, transitions


def _wire_dependency_gate(
    monkeypatch: MonkeyPatch,
    module: ModuleType,
    *,
    branch: str,
    body: str,
    issue_bodies: dict[int, str],
    issue_states: dict[int, str] | None = None,
    issue_labels: dict[int, list[str]] | None = None,
    native_open: list[int] | None = None,
    native_error: bool = False,
    issue_fetch_error: bool = False,
    comments: list[str] | None = None,
    posted: list[str] | None = None,
) -> tuple[list[int], list[str]]:
    """Replace controller GitHub I/O with deterministic dependency fixtures.

    Returns the list of issue numbers fetched through ``target_json`` and the
    set of gh API paths hit for native blocked-by reads.
    """
    fetched: list[int] = []
    native_paths: list[str] = []

    monkeypatch.setattr(
        module,
        "pr_json",
        lambda _pr: {
            "state": "OPEN",
            "isDraft": False,
            "mergeable": "MERGEABLE",
            "headRefOid": REVIEWED_HEAD,
            "headRefName": branch,
            "body": body,
            "labels": [],
        },
    )

    states = issue_states or {}

    def fake_target_json(number: int) -> dict[str, Any]:
        if issue_fetch_error:
            raise RuntimeError("gh failed")
        fetched.append(number)
        return {
            "state": states.get(number, "open"),
            "body": issue_bodies.get(number, ""),
            "labels": [
                {"name": label}
                for label in (issue_labels or {}).get(number, [])
            ],
        }

    monkeypatch.setattr(module, "target_json", fake_target_json)

    def fake_gh_json(args: list[str], **_kwargs: object) -> object:
        del _kwargs
        if args and args[0] == "api" and "dependencies/blocked_by" in args[1]:
            native_paths.append(args[1])
            if native_error:
                raise RuntimeError("gh: blocked-by lookup failed")
            return [
                {"number": number, "state": "open"} for number in (native_open or [])
            ]
        if args and args[0] == "api" and "comments" in args[-1]:
            bodies = comments or []
            return [
                [
                    {
                        "body": text,
                        "user": {"login": "github-actions[bot]"},
                        "author_association": "NONE",
                    }
                    for text in bodies
                ]
            ]
        raise AssertionError(f"unexpected gh call: {args}")

    monkeypatch.setattr(module, "gh_json", fake_gh_json)

    def fake_run_gh(args: list[str], **_kwargs: object) -> object:
        del _kwargs
        if args[:2] == ["issue", "comment"]:
            body = args[args.index("--body") + 1]
            if posted is not None:
                posted.append(body)
            if comments is not None:
                comments.append(body)
            return None
        raise AssertionError(f"unexpected gh write: {args}")

    monkeypatch.setattr(module, "run_gh", fake_run_gh)
    return fetched, native_paths


MERGE_HEAD = "1" * 40


OURS = "2" * 40


THEIRS = "3" * 40


def _merge_world(
    module: Any,
    monkeypatch: MonkeyPatch,
    *,
    brought_in: list[str],
    beyond_base: list[str],
    parents: list[str] | None = None,
    on_base: str = "ahead",
) -> list[str]:
    """Fake the three reads the clean-merge proof needs; returns the paths read."""
    payloads: dict[str, object] = {
        f"repos/{module.REPO}/commits/{MERGE_HEAD}": {
            "sha": MERGE_HEAD,
            "parents": [{"sha": sha} for sha in (parents or [OURS, THEIRS])],
        },
        f"repos/{module.REPO}/compare/{THEIRS}...main": {"status": on_base},
        f"repos/{module.REPO}/compare/{OURS}...{MERGE_HEAD}": {
            "files": [{"filename": name} for name in brought_in]
        },
        f"repos/{module.REPO}/compare/{THEIRS}...{MERGE_HEAD}": {
            "files": [{"filename": name} for name in beyond_base]
        },
    }
    reads: list[str] = []

    def gh_json(args: list[str], **_kw: object) -> object:
        reads.append(args[1])
        return payloads.get(args[1])

    monkeypatch.setattr(module, "gh_json", gh_json)
    return reads
