"""The issue-PR state reconciler serialises per target and never cancels.

Its label writes are read-then-PUT, so a cancelled run can leave a transition
unapplied. Per-target keys keep independent PRs and issues parallel instead of
queueing them behind one global group.
"""

from __future__ import annotations

from pathlib import Path

import yaml

CALLER = (
    Path(__file__).resolve().parents[1]
    / "factory/install/callers/factory-issue-pr-state-reconciler.yml"
)


def _concurrency() -> dict:
    return yaml.safe_load(CALLER.read_text())["concurrency"]


def test_the_reconciler_never_cancels_a_label_write_in_progress() -> None:
    assert _concurrency()["cancel-in-progress"] is False


def test_the_group_is_per_target_not_one_global_group() -> None:
    group = _concurrency()["group"]
    assert "github.event.pull_request.number" in group
    assert "github.event.issue.number" in group
    assert "'sweep'" in group
