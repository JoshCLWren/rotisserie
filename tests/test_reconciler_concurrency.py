"""The issue-PR state reconciler serialises issue writers and never cancels.

Its label writes are read-then-PUT, so a cancelled run can leave a transition
unapplied. The linked issue number is only known inside the job, so every
issue-mutating event shares one issue-write lane; review and comment events,
which only touch their own PR, keep a per-PR lane instead of one global group.
"""

from __future__ import annotations

from pathlib import Path

CALLER = (
    Path(__file__).resolve().parents[1]
    / "factory/install/callers/factory-issue-pr-state-reconciler.yml"
)


def _concurrency() -> dict[str, str]:
    """Return the caller's concurrency keys without importing an untyped YAML."""
    entries: dict[str, str] = {}
    in_block = False
    for line in CALLER.read_text(encoding="utf-8").splitlines():
        if line == "concurrency:":
            in_block = True
            continue
        if not in_block:
            continue
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if not line.startswith("  "):
            break
        key, _, value = line.strip().partition(":")
        entries[key] = value.strip()
    return entries


def test_the_reconciler_never_cancels_a_label_write_in_progress() -> None:
    assert _concurrency()["cancel-in-progress"] == "false"


def test_issue_mutating_events_share_one_issue_write_lane() -> None:
    group = _concurrency()["group"]
    assert "'issue-write'" in group
    # The linked issue number is parsed from the head ref inside the job, so the
    # caller cannot key on it; the shared lane is what serialises two PRs for
    # one issue and a sweep racing a PR event.
    assert "github.event_name == 'pull_request_target'" in group
    assert "github.event.action == 'edited'" in group


def test_review_events_stay_per_pr_instead_of_one_global_group() -> None:
    group = _concurrency()["group"]
    assert "github.event.pull_request.number" in group
    assert "github.event.issue.number" in group
    assert group != "factory-issue-pr-state-reconciler"
    assert "${{" in group
