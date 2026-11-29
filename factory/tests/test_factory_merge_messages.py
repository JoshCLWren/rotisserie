"""Commit messages describe the delivered product change, not factory plumbing."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
ROUTE = ROOT / ".github/scripts/factory-canonical-merge-route.sh"
DRAIN = ROOT.parent / ".github/workflows/factory-ready-merge-drain.yml"
HEAD = "a" * 40


def prepare(title: str, body: str, *, head: str = HEAD) -> subprocess.CompletedProcess[str]:
    payload = json.dumps({"title": title, "body": body, "head": {"sha": head}})
    return subprocess.run(
        [
            "bash",
            "-c",
            """
set -Eeuo pipefail
gh() { printf '%s\\n' "$PR_METADATA"; }
source "$1"
factory_prepare_merge_message 6100 "$2"
printf '%s\\n---\\n%s\\n' "$FACTORY_MERGE_SUBJECT" "$FACTORY_MERGE_BODY"
""",
            "test",
            str(ROUTE),
            HEAD,
        ],
        env={**os.environ, "GITHUB_REPOSITORY": "owner/repo", "PR_METADATA": payload},
        text=True,
        capture_output=True,
        check=False,
    )


def test_descriptive_message_preserves_product_summary_and_traceability() -> None:
    result = prepare(
        "Group owned comics by story arc",
        "Closes #5960.\n\n## Summary\nGroup owned issues by stable arc identity.\n\n## Tests\nPassed.",
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == (
        "Group owned comics by story arc (#6100)\n---\n"
        "Group owned issues by stable arc identity.\n\nPull request: #6100\nRelated issue: #5960\n"
    )


def test_checkpoint_assignment_is_not_a_delivery_summary() -> None:
    title = "Replenish snoozed dice faces"
    body = (
        "Closes #6029.\n\n<!-- factory-checkpoint-handoff:v1 run=123 -->\n\n"
        "Model: model-name\nWorker: worker-name\n\nOwner objective: implement everything."
    )
    result = prepare(title, body)
    assert result.returncode == 0, result.stderr
    assert result.stdout == (
        f"{title} (#6100)\n---\n{title}\n\nPull request: #6100\nRelated issue: #6029\n"
    )
    final = prepare(title, body + "\n\n## Final implementation\nRetain die progression.\n\n## Tests\nPassed.")
    assert final.returncode == 0, final.stderr
    assert "Retain die progression." in final.stdout
    assert "Owner objective" not in final.stdout


@pytest.mark.parametrize("title", ["", "   ", "Merge pull request #3", "WIP", "factory/work-checkpoints/123"])
def test_placeholder_titles_do_not_merge(title: str) -> None:
    assert prepare(title, "").returncode != 0


def test_message_is_bound_to_exact_head_and_title_is_data() -> None:
    assert prepare("Fix Roll", "", head="b" * 40).returncode != 0
    title = 'Fix "$(exit 99)" and preserve spaces (#6100)'
    result = prepare(title, "")
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines()[0] == title


def test_every_drain_fallback_uses_explicit_squash_message() -> None:
    drain = DRAIN.read_text()
    assert '--squash --match-head-commit "$expected_head" --subject "$FACTORY_MERGE_SUBJECT" --body "$FACTORY_MERGE_BODY"' in drain
    assert drain.count('-f merge_method=squash -f commit_title="$FACTORY_MERGE_SUBJECT" -f commit_message="$FACTORY_MERGE_BODY"') == 2
    assert "-f merge_method=merge" not in drain
