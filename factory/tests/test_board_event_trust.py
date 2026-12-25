"""The board publisher must run from trusted workflow definitions, never the PR."""

import json
import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
CALLERS = ROOT / "factory/install/callers"
REUSABLE = ROOT / ".github/workflows"
BOARD = "rotisserie-board.yml"
SIGNAL = "rotisserie-board-review-edited.yml"


def test_privileged_board_uses_only_trusted_events() -> None:
    caller = yaml.safe_load((CALLERS / BOARD).read_text())
    events = caller[True]
    assert set(events) == {
        "workflow_run",
        "workflow_dispatch",
        "pull_request_target",
        "issue_comment",
    }
    assert events["pull_request_target"]["types"] == ["converted_to_draft"]
    assert events["issue_comment"]["types"] == ["edited"]
    completions = events["workflow_run"]["workflows"]
    for workflow in (
        "Factory Issue PR State Reconciler",
        "Rotisserie Label Claim Controller",
        "Factory Issue Wakeup",
        "Factory Board Review Edited",
    ):
        assert workflow in completions
    assert caller["name"] not in completions


def test_edited_review_signals_without_secrets_permissions_or_a_runner() -> None:
    caller = yaml.safe_load((CALLERS / SIGNAL).read_text())
    assert set(caller) == {"name", True, "permissions", "jobs"}
    assert caller["name"] == "Factory Board Review Edited"
    assert caller[True] == {"pull_request_review": {"types": ["edited"]}}
    assert caller["permissions"] == {}
    assert caller["jobs"] == {
        "rotisserie": {
            "cache-mode": "read",
            "uses": f"JoshCLWren/rotisserie/.github/workflows/{SIGNAL}@main",
        }
    }
    signal = yaml.safe_load((REUSABLE / SIGNAL).read_text())
    assert set(signal) == {"name", True, "permissions", "jobs"}
    assert signal["name"] == caller["name"]
    assert signal[True] == {"workflow_call": None}
    assert signal["permissions"] == {}
    assert signal["jobs"] == {
        "signal": {
            "if": "${{ false }}",
            "runs-on": "ubuntu-latest",
            "steps": [{"run": "true"}],
        }
    }


def test_publisher_rejects_candidate_events_even_for_old_callers() -> None:
    publish = yaml.safe_load((REUSABLE / BOARD).read_text())["jobs"]["publish"]
    allowed = re.fullmatch(
        r"vars\.FACTORY_BOARD_DISCUSSION != '' && "
        r"contains\(fromJSON\('([^']+)'\), github\.event_name\)",
        publish["if"].strip(),
    )
    assert allowed
    assert set(json.loads(allowed[1])) == {
        "workflow_run",
        "workflow_dispatch",
        "schedule",
        "issues",
        "issue_comment",
        "pull_request_target",
    }


def test_every_covered_issue_and_pr_transition_reaches_the_publisher() -> None:
    caller = yaml.safe_load((CALLERS / BOARD).read_text())
    upstream_names = caller[True]["workflow_run"]["workflows"]
    sources = [caller]
    for path in CALLERS.glob("*.yml"):
        source = yaml.safe_load(path.read_text())
        if source["name"] in upstream_names:
            sources.append(source)
    expected = {
        "issues": {"opened", "closed", "reopened", "edited", "labeled", "unlabeled"},
        "pull_request_target": {
            "opened",
            "reopened",
            "synchronize",
            "closed",
            "edited",
            "labeled",
            "unlabeled",
            "ready_for_review",
            "converted_to_draft",
        },
        "pull_request_review": {"submitted", "edited", "dismissed"},
        "issue_comment": {"created", "edited"},
    }
    for event, types in expected.items():
        covered = {
            t for source in sources for t in (source[True].get(event) or {}).get("types", [])
        }
        assert types <= covered, (event, types - covered)
