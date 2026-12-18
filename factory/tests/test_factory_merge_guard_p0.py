"""P0 merge-guard regressions: arm-on-protected-unknown-checks, blocker comments, races."""

from __future__ import annotations

import importlib.util
import json
import sys

import pytest
from pathlib import Path
from types import ModuleType

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / ".github" / "scripts" / "factory_merge_guard.py"
sys.path.insert(0, str(SCRIPT.parent))


def load_module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("factory_merge_guard_p0", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


M = load_module()
HEAD = "a" * 40
MAIN = "b" * 40


def _row(**kw):
    row = {"number": 7, "node_id": "PR_7", "head_ref": "factory/7-1-x", "head_sha": HEAD,
           "base_ref": "main", "labels": ["factory", "factory:ready"], "mergeable": "MERGEABLE",
           "auto_merge": False}
    row.update(kw)
    return row


def _gh_base(*, rows, check_rows=None, approved=True, compare_status="ahead", protection=None,
             rules=None, comments=None, run_rows=None, mergeable="MERGEABLE"):
    calls: list[list[str]] = []
    comments = list(comments or [])
    posted: list[str] = []

    def gh(args):
        calls.append(list(args))
        if args[:2] == ["api", "--paginate"] and "pulls?state=open" in args[2]:
            return "\n".join(json.dumps(r) for r in rows)
        if args[:3] == ["pr", "view", "7"] and "--jq" in args:
            return mergeable
        if "/check-runs" in args[1]:
            if check_rows is None:
                return ""
            return "\n".join("\t".join(r) for r in check_rows)
        if "/compare/" in args[1]:
            return json.dumps({"status": compare_status})
        if args[1].startswith("repos/") and args[1].endswith("/commits/main"):
            return MAIN
        if "/reviews" in args[1]:
            if approved:
                return json.dumps({"id": 1, "state": "APPROVED", "commit_id": HEAD, "user": {"login": "github-actions[bot]"}, "author_association": "NONE"}) + "\n"
            return ""
        if "/comments?per_page=100" in args[1] and "--jq" in args:
            return "\n".join(comments)
        if args[:2] == ["pr", "comment"] and "--body" in args:
            posted.append(args[args.index("--body") + 1])
            return ""
        if "/protection/required_status_checks" in args[1]:
            if isinstance(protection, Exception):
                raise protection
            if protection is None:
                raise RuntimeError("Branch not protected (404)")
            return json.dumps(protection)
        if "/rules/branches/" in args[1]:
            if isinstance(rules, Exception):
                raise rules
            return json.dumps(rules or [])
        if "/actions/runs" in args[1]:
            return "\n".join("\t".join(str(x) for x in r) for r in (run_rows or []))
        if args[:2] == ["api", "graphql"]:
            return "{}"
        if args[:2] == ["run", "rerun"]:
            return ""
        if args[:2] == ["run", "list"]:
            return "0"
        if args[:2] == ["workflow", "run"]:
            return ""
        if args[1].endswith("/commits/" + HEAD):
            return json.dumps({"message": "x\n"})
        raise AssertionError(args)
    return gh, calls, posted


def test_unknown_checks_arms_when_required_checks_enforced() -> None:
    M._exact_head_approved = lambda *a, **k: True
    gh, calls, _ = _gh_base(rows=[_row()], check_rows=[], approved=True,
                            protection={"contexts": ["ci"], "checks": []})
    result = M.reconcile("o/r", gh=gh)
    assert result["armed"] == [{"pr": 7, "reason": "no checks reported yet; required checks enforced; auto waits", "was_armed": False}]
    assert any(c[:2] == ["api", "graphql"] and "enable" in c[3].lower() for c in calls)


def test_unknown_checks_disarms_when_required_checks_not_enforced() -> None:
    M._exact_head_approved = lambda *a, **k: True
    # not protected and no rules => not enforced
    gh, calls, _ = _gh_base(rows=[_row()], check_rows=[], approved=True,
                            protection=None, rules=[])
    result = M.reconcile("o/r", gh=gh)
    assert result["armed"] == []
    assert result["disarmed"] == []
    # not attached => skipped (with blocker comment path) but no arm
    assert any("required checks not enforced" in r["reason"] for r in result["skipped"])


def test_unknown_checks_leaves_when_protection_unknown() -> None:
    M._exact_head_approved = lambda *a, **k: True
    gh, _, _ = _gh_base(rows=[_row()], check_rows=[], approved=True,
                        protection=RuntimeError("500"), rules=RuntimeError("500"))
    result = M.reconcile("o/r", gh=gh)
    assert result["armed"] == []
    assert not result["disarmed"]
    assert any("no checks reported at this head; not arming" in r["reason"] for r in result["skipped"])


def test_stale_base_posts_durable_blocker_comment() -> None:
    M._exact_head_approved = lambda *a, **k: True
    gh, calls, posted = _gh_base(rows=[_row()], check_rows=[("completed", "success")],
                                 approved=True, compare_status="behind")
    result = M.reconcile("o/r", gh=gh)
    assert result["armed"] == []
    assert any(r["reason"] == "head lacks main; drain merge preview required" for r in result["skipped"])
    assert len(posted) == 1
    assert "Factory merge guard: merge not armed" in posted[0]
    assert f"Head: `{HEAD}`" in posted[0]
    assert "head lacks main" in posted[0].lower()
    assert "Next action:" in posted[0]
    assert f"<!-- factory-merge-guard:{HEAD}:" in posted[0]


def test_blocker_comment_is_idempotent() -> None:
    M._exact_head_approved = lambda *a, **k: True
    marker = f"<!-- factory-merge-guard:{HEAD}:head-lacks-main-drain-merge-preview-required -->"
    gh, calls, posted = _gh_base(rows=[_row()], check_rows=[("completed", "success")],
                                 approved=True, compare_status="behind",
                                 comments=[marker + "\nold body"])
    result = M.reconcile("o/r", gh=gh)
    assert posted == []
    assert result["comments"] == []


def test_already_armed_race_tolerated_no_double_deploy() -> None:
    M._exact_head_approved = lambda *a, **k: True
    calls: list[list[str]] = []

    def gh(args):
        calls.append(list(args))
        if args[:2] == ["api", "--paginate"] and "pulls?state=open" in args[2]:
            return json.dumps(_row(auto_merge=False))
        if args[:3] == ["pr", "view", "7"]:
            return "MERGEABLE"
        if "/check-runs" in args[1]:
            return "completed\tsuccess"
        if "/compare/" in args[1]:
            return json.dumps({"status": "ahead"})
        if args[1].endswith("/commits/main"):
            return MAIN
        if "/reviews" in args[1]:
            return json.dumps({"id": 1, "state": "APPROVED", "commit_id": HEAD, "user": {"login": "github-actions[bot]"}, "author_association": "NONE"}) + "\n"
        if "/protection/required_status_checks" in args[1]:
            return json.dumps({"contexts": ["ci"], "checks": []})
        if "/rules/branches/" in args[1]:
            return "[]"
        if "/comments?per_page=100" in args[1]:
            return ""
        if args[:2] == ["api", "graphql"] and "enablePullRequestAutoMerge" in args[3]:
            raise RuntimeError("Pull request is already in auto-merge")
        if args[:2] == ["api", "graphql"]:
            return "{}"
        raise AssertionError(args)

    result = M.reconcile("o/r", gh=gh)
    # tolerated race: armed recorded but no deploy dispatch because armed_now not appended? 
    # our code catches enable RuntimeError in reconcile's try/except and records error
    # but we want tolerant enable. after our fix, enable swallows "already" and returns.
    assert not any("production" in str(c).lower() for c in calls)
    # no error from the already-armed race
    assert not any("already" in str(e.get("error", "")).lower() for e in result["errors"])


def test_contradictory_ready_and_duplicate_disarms() -> None:
    M._exact_head_approved = lambda *a, **k: True
    gh, calls, posted = _gh_base(rows=[_row(labels=["factory", "factory:ready", "factory:duplicate"], auto_merge=True)],
                                 check_rows=[("completed", "success")], approved=True)
    result = M.reconcile("o/r", gh=gh)
    assert result["armed"] == []
    assert any("contradictory labels" in r["reason"] for r in result["disarmed"])
    assert any(c[:2] == ["api", "graphql"] and "disable" in c[3].lower() for c in calls)


def test_explicit_override_does_not_block() -> None:
    M._exact_head_approved = lambda *a, **k: True
    gh, calls, _ = _gh_base(rows=[_row(labels=["factory", "factory:ready", "factory:override"])],
                            check_rows=[("completed", "success")], approved=True,
                            protection={"contexts": ["ci"], "checks": []})
    result = M.reconcile("o/r", gh=gh)
    # override is not a hold and not contradictory; normal eligible path proceeds
    assert result["armed"] and result["armed"][0]["pr"] == 7


def test_no_unauthorized_arm_without_approval() -> None:
    M._exact_head_approved = lambda *a, **k: False
    gh, calls, _ = _gh_base(rows=[_row()], check_rows=[], approved=False,
                            protection={"contexts": ["ci"], "checks": []})
    result = M.reconcile("o/r", gh=gh)
    assert result["armed"] == []
    assert not any(c[:2] == ["api", "graphql"] and "enable" in c[3].lower() for c in calls)

@pytest.mark.parametrize("parameters", [
    None, {}, {"required_status_checks": None}, {"required_status_checks": "ci"},
    {"required_status_checks": [{}]}, {"required_status_checks": [{"context": " "}]},
    {"required_status_checks": [{"context": "CI"}, {"context": None}]},
])
def test_unproven_ruleset_check_configuration_does_not_arm(monkeypatch, parameters) -> None:
    monkeypatch.setattr(M, "_exact_head_approved", lambda *a, **k: True)
    gh, calls, _ = _gh_base(rows=[_row()], rules=[{"type": "required_status_checks", "parameters": parameters}])
    assert M._required_checks_enforced("o/r", "main", gh) is None
    assert not M.reconcile("o/r", gh=gh)["armed"]
    assert not any(c[:2] == ["api", "graphql"] for c in calls)


@pytest.mark.parametrize(("checks", "expected"), [([], False), ([{"context": "CI"}], True)])
def test_ruleset_needs_a_real_required_context(checks, expected) -> None:
    gh, _, _ = _gh_base(rows=[], rules=[{"type": "required_status_checks", "parameters": {"required_status_checks": checks}}])
    assert M._required_checks_enforced("o/r", "main", gh) is expected


@pytest.mark.parametrize(("message", "absent"), [
    ("gh: GraphQL: Auto-merge is not enabled for this pull request (disablePullRequestAutoMerge)", True),
    ("Resource not accessible by integration: cannot disable auto merge", False),
    ("Auto merge is not enabled for this token", False),
])
def test_disarm_records_only_actual_success_or_already_disabled(message, absent) -> None:
    row = _row(labels=["factory", "factory:blocked"], auto_merge=True)
    base, _, _ = _gh_base(rows=[row])

    def gh(args):
        if args[:2] == ["api", "graphql"]:
            raise RuntimeError(message)
        return base(args)

    result = M.disarm("o/r", gh)
    assert bool(result["disarmed"]) is absent
    assert result["errors"] == ([] if absent else [{"pr": 7, "error": message}])


def test_enable_does_not_swallow_unrelated_already_error() -> None:
    def denied(args):
        raise RuntimeError("already rate limited")

    with pytest.raises(RuntimeError, match="rate limited"):
        M._enable_auto_merge("PR_7", "squash", gh=denied)
