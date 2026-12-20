"""The incident promote transition replaces only owner/stage, never via: provenance."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import factory_claim_label_write as write
from tests.workflow_files import adopter_view

START = [
    "factory",
    "factory:unowned",
    "factory:review",
    "factory:available",
    "via:chatgpt/gpt-6.2-astra",
    "bug",
    "ralph-priority:high",
]


def test_owner_stage_projection_preserves_author_via() -> None:
    labels = write.project_owner_stage(START, "factory:66", "factory:review")
    assert "via:chatgpt/gpt-6.2-astra" in labels
    assert {"bug", "ralph-priority:high"} <= set(labels)
    assert {"factory:66", "factory:review"} <= set(labels)
    assert "factory:unowned" not in labels
    assert "factory:available" not in labels


def test_owner_stage_projection_keeps_author_and_actor_via_together() -> None:
    labels = write.project_owner_stage(
        [*START, "via:synap/team-planner"], "factory:66", "factory:review"
    )
    assert {"via:chatgpt/gpt-6.2-astra", "via:synap/team-planner"} <= set(labels)


def test_replacement_uses_the_shared_projection() -> None:
    labels = write.replacement(START, "factory:66", "factory:review")
    assert "via:chatgpt/gpt-6.2-astra" in labels
    assert {"factory:66", "factory:review"} <= set(labels)


def test_cli_projects_the_live_label_set() -> None:
    result = subprocess.run(
        [
            sys.executable,
            str(Path(write.__file__)),
            "--labels-json",
            json.dumps(START),
            "--owner",
            "factory:66",
            "--stage",
            "factory:review",
        ],
        text=True,
        capture_output=True,
        check=True,
    )
    labels = json.loads(result.stdout)["labels"]
    assert "via:chatgpt/gpt-6.2-astra" in labels
    assert "factory:66" in labels


def test_incident_promote_reads_live_labels_and_uses_the_shared_projection() -> None:
    workflow = adopter_view("factory-incident-bot-promote.yml")
    assert "issues/${pr}/labels?per_page=100" in workflow
    assert "factory_claim_label_write.py" in workflow
    assert '["factory","factory:review"' not in workflow.replace(" ", "")
