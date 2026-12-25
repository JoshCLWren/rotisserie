"""Drain auto-merge reconcile: eligible pieces queue for the drain; held disarm."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from tests.test_factory_merge_guard import MODULE
from factory_approval import exact_head_approved
import factory_deploy_dispatch


def test_arm_decision_covers_pending_success_failed_and_stale_base() -> None:
    base = ["factory", "factory:ready", "factory:unowned"]
    eligible = dict(mergeable="MERGEABLE", approved_at_head=True, base_contains=True)
    pending = MODULE.auto_merge_arm_decision(base, None, checks="pending", **eligible)
    assert pending["action"] == "drain"
    green = MODULE.auto_merge_arm_decision(base, None, checks="success", **eligible)
    assert green["action"] == "drain"  # checks-green queues for the drain, never arms
    failed = MODULE.auto_merge_arm_decision(base, True, checks="failed", **eligible)
    assert failed == {"action": "disarm", "reason": "checks failed at this head"}
    stale = MODULE.auto_merge_arm_decision(
        base, True, checks="pending", **{**eligible, "base_contains": False}
    )
    assert stale["action"] == "disarm" and "drain merge preview" in stale["reason"]
    unapproved = MODULE.auto_merge_arm_decision(
        base, True, checks="pending", **{**eligible, "approved_at_head": False}
    )
    assert unapproved["action"] == "disarm"
    owned = MODULE.auto_merge_arm_decision(
        [*base, "factory:57"], True, checks="pending", **eligible
    )
    assert owned["action"] == "disarm" and "factory:57" in owned["reason"]
    cancelled = MODULE.auto_merge_arm_decision(base, None, checks="cancelled", **eligible)
    assert cancelled["action"] == "rerun_drain"


def test_approved_green_pr_cannot_arm_while_main_health_unverified() -> None:
    """Promoted this run: an approved checks-green PR queues for the drain."""
    base = ["factory", "factory:ready", "factory:unowned"]
    eligible = dict(mergeable="MERGEABLE", approved_at_head=True, base_contains=True)
    green = MODULE.auto_merge_arm_decision(base, None, checks="success", **eligible)
    assert green["action"] == "drain"
    assert "serialized drain" in green["reason"]
    attached = MODULE.auto_merge_arm_decision(
        base, True, checks="success", **eligible
    )
    assert attached["action"] == "drain" and "serialized drain" in attached["reason"]


def test_reconcile_routes_approved_green_pr_to_drain_while_main_unverified() -> None:
    """No health proof, no enable: eligible pieces disarm-and-queue for the drain."""
    gh, mutations = _reconcile_fake()
    result = MODULE.reconcile(
        "owner/repo", "squash", gh=gh, authorize=_authorize
    )
    assert result["armed"] == [] and result["rerun_armed"] == []
    assert {row["pr"] for row in result["drain_land"]} == {1, 4, 5}
    assert not any("enablePullRequestAutoMerge" in call for call in mutations)
    assert not any(call.startswith("workflow run") for call in mutations)


def test_carried_over_ready_pr_is_not_armed_on_green_main() -> None:
    """Pre-ready PRs (state-reconciler-promoted or carried over from a prior
    run) queue for the drain too; never armed natively, whatever this run's
    main-health state. Attached requests are disarmed on the way in."""
    gh, mutations = _reconcile_fake()
    result = MODULE.reconcile(
        "owner/repo", "squash", gh=gh, authorize=_authorize
    )
    assert result["armed"] == [] and result["rerun_armed"] == []
    assert {row["pr"] for row in result["drain_land"]} == {1, 4, 5}
    assert not any("enablePullRequestAutoMerge" in call for call in mutations)
    assert any("disablePullRequestAutoMerge" in call and "PR_5" in call for call in mutations)


def test_attached_cancelled_pr_detaches_before_rerun_on_rerun_error() -> None:
    """Detach first: a rerun error must not skip detaching native auto-merge."""
    gh, mutations = _reconcile_fake(attached_extra={4}, fail_rerun=True)
    result = MODULE.reconcile("owner/repo", "squash", gh=gh, authorize=_authorize)
    disable_at = [
        i for i, call in enumerate(mutations)
        if "disablePullRequestAutoMerge" in call and "PR_4" in call
    ]
    rerun_at = [i for i, call in enumerate(mutations) if "run rerun 99" in call]
    assert disable_at and rerun_at and disable_at[0] < rerun_at[0]
    assert {row["pr"] for row in result["drain_land"]} == {1, 5}
    assert any(row["pr"] == 4 and "rerun boom" in str(row["error"]) for row in result["errors"])


def test_failed_detach_aborts_before_rerun() -> None:
    """Detach failure aborts fail-closed: no rerun, no later pieces processed."""
    gh, mutations = _reconcile_fake(attached_extra={4}, fail_disable_for={4})
    result = MODULE.reconcile("owner/repo", "squash", gh=gh, authorize=_authorize)
    assert not any("run rerun" in call for call in mutations)
    assert any(row["pr"] == 4 and "detach boom" in str(row["error"]) for row in result["errors"])
    landed = {row["pr"] for row in result["drain_land"]}
    assert 1 in landed and 4 not in landed and 5 not in landed
    assert {row["pr"] for row in result["disarmed"]} == {2, 3}


def test_interpret_check_runs_folds_conclusions() -> None:
    assert MODULE.interpret_check_runs([]) == "unknown"
    assert MODULE.interpret_check_runs([("completed", "success")]) == "success"
    assert MODULE.interpret_check_runs([("in_progress", "")]) == "pending"
    assert MODULE.interpret_check_runs([("completed", "failure")]) == "failed"
    assert MODULE.interpret_check_runs([("completed", "cancelled")]) == "cancelled"
    assert MODULE.latest_cancelled_run_id([(99, "CI", "completed", "cancelled")]) == 99
    assert MODULE.latest_cancelled_run_id([(99, "CI", "completed", "success")]) is None


def test_exact_head_approval_accepts_a_trusted_marker_and_refuses_an_untrusted_one() -> None:
    head = "a" * 40
    prefix = "<!-- x-factory-semantic-review-v1:pr-7:"
    marker = f"{prefix}head-{head}:reviewer-9:producer-1:verdict-approve -->"

    def fake(login: str, assoc: str, app: str) -> object:
        def gh(args: list[str]) -> str:
            if "/reviews" in " ".join(args):
                return ""  # no GitHub APPROVED review: factory approval is the marker
            row = {"login": login, "assoc": assoc, "app": app, "body": marker}
            return json.dumps(row)

        return gh

    trusted = fake("github-actions[bot]", "NONE", "")
    assert exact_head_approved("owner/repo", 7, head, gh=trusted) is True
    untrusted_app = fake("github-actions[bot]", "NONE", "some-worker-app")
    assert exact_head_approved("owner/repo", 7, head, gh=untrusted_app) is False
    stranger = fake("random-user", "NONE", "")
    assert exact_head_approved("owner/repo", 7, head, gh=stranger) is False


def _semantic_fake(
    bodies: list[str],
    *,
    producer: str = "muse-ember-1.1-free",
    login: str = "owner",
    assoc: str = "OWNER",
    reviews_head: str | None = None,
) -> object:
    def gh(args: list[str]) -> str:
        joined = " ".join(args)
        if "/reviews" in joined:
            return reviews_head or ""
        if "/issues/" in joined and "/comments" in joined:
            return "\n".join(
                json.dumps({"login": login, "assoc": assoc, "app": "", "body": body})
                for body in bodies
            )
        if "/commits/" in joined:
            if producer == "FAIL":
                raise RuntimeError("boom")
            return json.dumps({"message": f"piece\n\nModel: {producer}"})
        raise AssertionError(args)

    return gh


def _semantic_body(
    shown: str, *, model: str = "gpt-6-luna (codex-cli)", verdict: str = "approve"
) -> str:
    model_line = f"Model: {model}\n" if model else ""
    return f"Re-check lane at head `{shown}`.\n\nChecks pass.\n\n{model_line}Verdict: {verdict}"


def test_semantic_approval_is_recognized_at_the_current_head() -> None:
    head = "a" * 40
    valid = _semantic_fake([_semantic_body(head)])
    assert exact_head_approved("owner/repo", 7, head, gh=valid) is True
    short = _semantic_fake([_semantic_body(head[:12])])
    assert exact_head_approved("owner/repo", 7, head, gh=short) is True
    stale = _semantic_fake([_semantic_body("b" * 40)])
    assert exact_head_approved("owner/repo", 7, head, gh=stale) is False
    no_model = _semantic_fake([_semantic_body(head, model="")])
    assert exact_head_approved("owner/repo", 7, head, gh=no_model) is False
    trailing = _semantic_fake([_semantic_body(head) + "; repair needed"])
    assert exact_head_approved("owner/repo", 7, head, gh=trailing) is False
    # Canonical factory naming: a >=7-char token prefixing the head anywhere
    # in a body that mentions 'head' qualifies (e.g. a git-show citation).
    split_lines = _semantic_fake(
        [f"Head notes.\n`{head}` mentioned later.\n\nModel: gpt-6-luna\nVerdict: approve"]
    )
    assert exact_head_approved("owner/repo", 7, head, gh=split_lines) is True
    git_show = _semantic_fake(
        [
            f"Independent exact-head re-check · `{'a' * 10}15`\n\n"
            f"Verified in pushed tree (`git show {'a' * 10}:frontend/x.json`).\n\n"
            "Model: gpt-6-luna (codex-cli)\nVerdict: approve"
        ]
    )
    assert exact_head_approved("owner/repo", 7, head, gh=git_show) is True
    producer_down = _semantic_fake([_semantic_body(head)], producer="FAIL")
    assert exact_head_approved("owner/repo", 7, head, gh=producer_down) is False


def test_semantic_approval_needs_a_distinct_model_and_no_later_repair() -> None:
    head = "a" * 40
    self_model = _semantic_fake(
        [_semantic_body(head, model="opencode-go/subq-savant-1.4-free")],
        producer="subq-savant-1.4-free",
    )
    assert exact_head_approved("owner/repo", 7, head, gh=self_model) is False
    repaired = _semantic_fake([_semantic_body(head), _semantic_body(head, verdict="repair")])
    assert exact_head_approved("owner/repo", 7, head, gh=repaired) is False
    reapproved = _semantic_fake([_semantic_body(head, verdict="repair"), _semantic_body(head)])
    assert exact_head_approved("owner/repo", 7, head, gh=reapproved) is True
    stranger = _semantic_fake([_semantic_body(head)], login="random-user", assoc="NONE")
    assert exact_head_approved("owner/repo", 7, head, gh=stranger) is False


def test_github_approved_review_still_counts_without_comments() -> None:
    head = "a" * 40
    fake = _semantic_fake([], reviews_head=head)
    assert exact_head_approved("owner/repo", 7, head, gh=fake) is True


def _reconcile_fake(
    *,
    attached_extra: set[int] | None = None,
    fail_disable_for: set[int] | None = None,
    fail_rerun: bool = False,
) -> tuple[object, list[str]]:
    """Fake ``gh`` for reconcile: pending=1, failed=2, blocked=3, cancelled=4,
    success=5, numerically owned=6."""
    import re

    heads = {n: str(n) * 40 for n in range(1, 7)}
    labels = {
        1: ["factory", "factory:ready"],
        2: ["factory", "factory:ready"],
        3: ["factory", "factory:blocked", "factory:migration-wait"],
        4: ["factory", "factory:ready"],
        5: ["factory", "factory:ready"],
        6: ["factory", "factory:ready", "factory:57"],
    }
    attached = {2, 3, 5, 6} | set(attached_extra or set())
    checks = {
        1: [("in_progress", "")],
        2: [("completed", "failure")],
        4: [("completed", "cancelled")],
        5: [("completed", "success")],
        6: [("in_progress", "")],
    }
    mutations: list[str] = []

    def gh(args: list[str]) -> str:
        joined = " ".join(args)
        if "pulls?state=open" in joined:
            return "\n".join(
                json.dumps(
                    {
                        "number": n,
                        "node_id": f"PR_{n}",
                        "head_ref": f"factory/{n}-x",
                        "head_sha": heads[n],
                        "labels": labels[n],
                        "mergeable": "MERGEABLE",
                        "auto_merge": n in attached,
                    }
                )
                for n in range(1, 7)
            )
        if "/reviews" in joined:
            pr = int(re.search(r"pulls/(\d+)/reviews", joined).group(1))
            return heads[pr] if pr in {1, 2, 4, 5} else ""
        if "/check-runs" in joined:
            head = re.search(r"commits/([0-9a-f]+)/check-runs", joined).group(1)
            pr = next(n for n, h in heads.items() if h == head)
            return "\n".join(f"CI Summary\t{s}\t{c}" for s, c in checks.get(pr, []))
        if "actions/runs?head_sha=" in joined:
            return "99\tCI\tcompleted\tcancelled"
        if "commits/main" in joined:
            return "a" * 40
        if "/compare/" in joined:
            return '{"status": "ahead"}'
        if args[:2] == ["run", "list"]:
            return "0"  # no manual Deploy Production run already queued
        if len(args) >= 2 and args[0] == "api" and "/issues/" in args[1] and args[1].endswith("/comments?per_page=100"):
            return ""
        if args[:2] == ["pr", "comment"]:
            mutations.append(joined)
            return "{}"
        if args[:2] in (["api", "graphql"], ["run", "rerun"], ["workflow", "run"]):
            mutations.append(joined)
            if args[:2] == ["run", "rerun"] and fail_rerun:
                raise RuntimeError("rerun boom")
            if "disablePullRequestAutoMerge" in joined and any(
                f"PR_{n}" in joined for n in (fail_disable_for or set())
            ):
                raise RuntimeError("detach boom")
            return "{}"
        raise AssertionError(args)

    return gh, mutations


def _authorize(_repo: str, pr: int, _head: str) -> dict[str, object]:
    return {"authorized": pr in {1, 2, 4, 5}, "decision": "pass"}


def test_reconcile_queues_eligible_reruns_cancelled_and_disarms_held(tmp_path: Path) -> None:
    gh, mutations = _reconcile_fake()
    summary = tmp_path / "summary.md"
    result = MODULE.reconcile(
        "owner/repo", "squash", summary_path=str(summary), gh=gh, authorize=_authorize
    )
    assert result["armed"] == [] and result["rerun_armed"] == []
    assert {row["pr"] for row in result["drain_land"]} == {1, 4, 5}
    assert [(row["pr"], row.get("run_id")) for row in result["drain_land"] if row["pr"] == 4] == [(4, 99)]
    assert {row["pr"] for row in result["disarmed"]} == {2, 3, 6}
    assert result["errors"] == []
    assert any("run rerun 99 --repo owner/repo" in call for call in mutations)
    # Nothing is armed natively and no Deploy dispatch fires from reconcile:
    # the serialized drain lands eligible PRs and dispatches deploy itself.
    assert not any("enablePullRequestAutoMerge" in call for call in mutations)
    assert not any(call.startswith("workflow run") for call in mutations)
    reasons = {row["pr"]: row["reason"] for row in result["disarmed"]}
    assert reasons[2] == "checks failed at this head"
    assert "hold labels present" in reasons[3]
    text = summary.read_text(encoding="utf-8")
    assert "#2" in text and "checks failed" in text  # failed pieces reach the drain summary
    assert "#5" in text and "serialized drain" in text  # queued pieces reach it too


def test_reconcile_dry_run_reports_the_plan_without_mutating() -> None:
    gh, mutations = _reconcile_fake()
    result = MODULE.reconcile(
        "owner/repo", "squash", dry_run=True, gh=gh, authorize=_authorize
    )
    assert result["armed"] == [] and result["rerun_armed"] == []
    assert {row["pr"] for row in result["drain_land"]} == {1, 4, 5}
    assert mutations == []


def test_deploy_dispatch_helper_retries_and_stays_nonfatal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FACTORY_DEPLOY_DISPATCH_RETRY_SLEEP", "0")
    calls: list[str] = []

    def flaky(args: list[str]) -> str:
        calls.append(" ".join(args))
        if args[:2] == ["run", "list"]:
            return "0"
        if sum(c.startswith("workflow run") for c in calls) < 3:
            raise RuntimeError("boom")
        return ""

    assert factory_deploy_dispatch.factory_dispatch_production_deploy("owner/repo", "r", gh=flaky) is True
    assert sum(c.startswith("workflow run") for c in calls) == 3

    def always_fails(args: list[str]) -> str:
        if args[:2] == ["run", "list"]:
            return "0"
        raise RuntimeError("boom")

    assert factory_deploy_dispatch.factory_dispatch_production_deploy("o/r", "r", gh=always_fails) is False


def test_deploy_dispatch_helper_skips_when_off_or_manual_queued(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FACTORY_DEPLOY_DISPATCH", "off")
    seen: list[str] = []
    assert (
        factory_deploy_dispatch.factory_dispatch_production_deploy(
            "o/r", "r", gh=lambda args: seen.append("x") or ""
        )
        is False
    )
    assert seen == []
    monkeypatch.setenv("FACTORY_DEPLOY_DISPATCH", "on")

    def manual_queued(args: list[str]) -> str:
        seen.append(" ".join(args))
        return "1" if args[:2] == ["run", "list"] else ""

    assert factory_deploy_dispatch.factory_dispatch_production_deploy("o/r", "r", gh=manual_queued) is False
    assert seen and all(c.startswith("run list") for c in seen)
