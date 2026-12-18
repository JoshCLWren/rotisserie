"""No rewrite for an equivalent reviewed tree; never infer independence from paths."""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / ".github" / "scripts"))
import factory_serialized_integration as gate

MAIN, HEAD, PREVIEW, TREE, DIFFERENT = [c * 40 for c in "abcde"]
REPO = "org/repo"


@pytest.fixture
def plan(monkeypatch):
    pull = {"state": "open", "draft": False, "mergeable": True, "mergeable_state": "clean",
            "base": {"sha": MAIN, "ref": "main"}, "head": {"sha": HEAD},
            "merge_commit_sha": PREVIEW}
    data = {
        "rules/branches/main?per_page=100": [],
        "branches/main/protection/required_status_checks": {"strict": False},
        "pulls/3": pull,
        f"git/commits/{PREVIEW}": {"parents": [{"sha": MAIN}, {"sha": HEAD}],
                                  "tree": {"sha": TREE}},
        f"git/commits/{HEAD}": {"tree": {"sha": TREE}},
    }
    monkeypatch.setenv("GITHUB_RUN_ID", "17")
    monkeypatch.setattr(gate.health, "read_claim", lambda *_: {"message": "factory merge claim: pr=3 run=17"})
    monkeypatch.setattr(gate.health, "main_sha", lambda *_: MAIN)
    monkeypatch.setattr(gate.health, "renew_claim", lambda *_: True)
    monkeypatch.setattr(gate.health, "_api", lambda path: data[path.removeprefix(f"repos/{REPO}/")])
    return data


def test_metadata_only_base_drift_reuses_identical_tree(plan, monkeypatch):
    monkeypatch.setattr(gate, "tested_preview", lambda *_: pytest.fail("unexpected additional CI"))
    assert gate.validated(REPO, MAIN, HEAD)


def test_semantic_dependency_across_files_needs_the_exact_combination(plan, monkeypatch):
    plan[f"git/commits/{HEAD}"]["tree"]["sha"] = DIFFERENT
    proofs = []
    monkeypatch.setattr(gate, "tested_preview", lambda _, sha: proofs.append(sha) or False)
    assert not gate.validated(REPO, MAIN, HEAD)
    assert proofs == [PREVIEW]
    monkeypatch.setattr(gate, "tested_preview", lambda _, sha: sha == PREVIEW)
    assert gate.validated(REPO, MAIN, HEAD)


@pytest.mark.parametrize("rules", [
    [{"type": "merge_queue"}], [{"type": "required_status_checks", "parameters": {}}],
    [{"type": "required_status_checks", "parameters": {"strict_required_status_checks_policy": True}}],
    None, [None],
])
def test_unknown_strict_or_queue_rules_do_not_substitute_proof(plan, rules):
    plan["rules/branches/main?per_page=100"] = rules
    assert not gate.validated(REPO, MAIN, HEAD)


def test_moved_base_lost_claim_or_strict_classic_protection(plan, monkeypatch):
    classic = plan["branches/main/protection/required_status_checks"]
    classic["strict"] = True
    assert not gate.validated(REPO, MAIN, HEAD)
    classic["strict"] = False
    monkeypatch.setattr(gate.health, "renew_claim", lambda *_: False)
    assert not gate.validated(REPO, MAIN, HEAD)
    monkeypatch.setattr(gate.health, "renew_claim", lambda *_: True)
    plan[f"git/commits/{PREVIEW}"]["parents"][0]["sha"] = DIFFERENT
    assert not gate.validated(REPO, MAIN, HEAD)


@pytest.mark.parametrize("override,expected", [
    ({}, True), ({"head_sha": HEAD}, False), ({"conclusion": "skipped"}, False),
    ({"head_repository": {"full_name": "fork/repo"}}, False), ({"event": "pull_request"}, False),
])
def test_only_strict_success_on_exact_projection_counts(monkeypatch, override, expected):
    row = {"id": 42, "head_sha": PREVIEW, "event": "workflow_dispatch",
           "repository": {"full_name": REPO}, "head_repository": {"full_name": REPO},
           "path": ".github/workflows/ci.yml", "status": "completed", "conclusion": "success"}
    page = {"total_count": 1, "workflow_runs": [{**row, **override}]}
    monkeypatch.setattr(gate.health, "configured_workflows", lambda: ("ci.yml",))
    monkeypatch.setattr(gate.health, "fetch_runs", lambda *_: [page])
    assert gate.tested_preview(REPO, PREVIEW) is expected
