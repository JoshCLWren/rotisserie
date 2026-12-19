"""``baste refresh``: classify a trial merge and never push on a dry run."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from test_factory_console import FakeGitHub, fake, invoke  # type: ignore[import-not-found]

from rotisserie.factory_console.service import refresh

__all__ = ["fake"]

SNAPSHOT = "frontend/src/generated/openapi.json"
BASE = "Merge base\n"


def git(directory: Path, *arguments: str, bare: bool = False) -> str:
    command = ["git", f"--git-dir={directory}"] if bare else ["git", "-C", str(directory)]
    return subprocess.run(
        [*command, *arguments], check=True, capture_output=True, text=True
    ).stdout.strip()


def make_repo(tmp_path: Path, *, conflict: str = "") -> tuple[Path, Path, str]:
    """A checkout, its bare origin, and the feature head; main moves past it."""
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "--bare", "-q", str(origin)], check=True)
    work = tmp_path / "work"
    subprocess.run(["git", "init", "-q", "-b", "main", str(work)], check=True)
    git(work, "config", "user.email", "test@example.com")
    git(work, "config", "user.name", "Test")
    (work / "README.md").write_text("base\n")
    if conflict:
        (work / conflict).parent.mkdir(parents=True, exist_ok=True)
        (work / conflict).write_text(BASE)
    git(work, "add", ".")
    git(work, "commit", "-qm", "base")
    git(work, "remote", "add", "origin", str(origin))
    git(work, "push", "-q", "origin", "main")
    git(work, "checkout", "-qb", "feature")
    (work / "feature.txt").write_text("feature\n")
    if conflict:
        (work / conflict).write_text("feature side\n")
    git(work, "add", ".")
    git(work, "commit", "-qm", "feature")
    head = git(work, "rev-parse", "HEAD")
    git(work, "push", "-q", "origin", "feature")
    git(work, "checkout", "-q", "main")
    (work / "main.txt").write_text("main\n")
    if conflict:
        (work / conflict).write_text("main side\n")
    git(work, "add", ".")
    git(work, "commit", "-qm", "main moves")
    git(work, "push", "-q", "origin", "main")
    return work, origin, head


def pr_row(
    number: int,
    head: str,
    *,
    labels: tuple[str, ...] = ("factory", "factory:review"),
    approved: bool = True,
    draft: bool = False,
) -> dict[str, object]:
    return {
        "number": number,
        "title": f"Pull request {number}",
        "labels": [{"name": label} for label in labels],
        "headRefName": "feature",
        "headRefOid": head,
        "isDraft": draft,
        "isCrossRepository": False,
        "baseRefName": "main",
        "reviewDecision": "APPROVED" if approved else "REVIEW_REQUIRED",
        "mergeable": "MERGEABLE",
        "mergeStateStatus": "BEHIND",
    }


def review(head: str, state: str = "APPROVED", author: str = "alice") -> dict[str, object]:
    return {"state": state, "commit_id": head, "user": {"login": author}}


def identity(monkeypatch: pytest.MonkeyPatch) -> None:
    for name, value in (
        ("GIT_AUTHOR_NAME", "Test"),
        ("GIT_AUTHOR_EMAIL", "test@example.com"),
        ("GIT_COMMITTER_NAME", "Test"),
        ("GIT_COMMITTER_EMAIL", "test@example.com"),
    ):
        monkeypatch.setenv(name, value)


# Parsing and classification ------------------------------------------------


def test_parse_merge_tree_reads_the_name_only_section() -> None:
    output = (
        "d8cf6db03e07656ea234b86c9435f8120311dd05\n"
        f"{SNAPSHOT}\n"
        "src/native.rs\n"
        "\n"
        "Auto-merging src/native.rs\n"
        f"CONFLICT (content): Merge conflict in {SNAPSHOT}\n"
    )
    assert refresh.parse_merge_tree(output) == (SNAPSHOT, "src/native.rs")


def test_parse_merge_tree_understands_a_stage_listing_and_empty_output() -> None:
    staged = (
        "1234567890abcdef1234567890abcdef12345678\n"
        "100644 abcdef1 1\tsrc/one.rs\n"
        "100644 abcdef2 2\tsrc/one.rs\n"
    )
    assert refresh.parse_merge_tree(staged) == ("src/one.rs",)
    assert refresh.parse_merge_tree("") == ()


def test_classify_clean_snapshot_only_mixed_and_directory_prefix() -> None:
    assert refresh.classify((), (SNAPSHOT,)) == refresh.REFRESHABLE_CLEAN
    assert refresh.classify((SNAPSHOT,), (SNAPSHOT,)) == refresh.CONFLICT_SNAPSHOT_ONLY
    assert refresh.classify((SNAPSHOT, "src/native.rs"), (SNAPSHOT,)) == refresh.CONFLICT_OTHER
    generated = "frontend/src/generated/"
    assert (
        refresh.classify(("frontend/src/generated/openapi.json",), (generated,))
        == refresh.CONFLICT_SNAPSHOT_ONLY
    )
    assert refresh.classify(("README.md",), (generated,)) == refresh.CONFLICT_OTHER


# Candidate rules -----------------------------------------------------------


def pull(**overrides: object) -> refresh.Pull:
    values: dict[str, object] = {
        "number": 5,
        "title": "Pull request 5",
        "head": "a" * 40,
        "branch": "feature",
        "approved": True,
    }
    values.update(overrides)
    return refresh.Pull(**values)  # type: ignore[arg-type]


def test_precheck_skips_each_held_state_and_accepts_a_plain_approved_pr() -> None:
    assert refresh.precheck(pull()) == ""
    # The ready label alone is not approval: it is not tied to a head SHA.
    assert refresh.precheck(pull(approved=False, ready=True)) == "not-approved"
    assert refresh.precheck(pull(draft=True)) == "draft"
    assert refresh.precheck(pull(approved=False)) == "not-approved"
    assert refresh.precheck(pull(labels=("factory:1234",))) == "numeric-owner"
    assert refresh.precheck(pull(labels=("factory:blocked",))) == "blocked"
    assert refresh.precheck(pull(labels=("factory:local",))) == "claimed"
    assert refresh.precheck(pull(fork=True)) == "fork"


def test_plan_skips_behind_zero_and_unknown_reads() -> None:
    assert refresh.plan(pull(), behind=0, conflicts=()).verdict == "SKIP-behind-0"
    assert refresh.plan(pull(), behind=None, conflicts=()).verdict == "SKIP-unknown"
    assert refresh.plan(pull(), behind=3, conflicts=None).verdict == "SKIP-unknown"


def test_plan_carries_only_snapshot_conflicts_for_the_snapshot_verdict() -> None:
    clean = refresh.plan(pull(), behind=4, conflicts=())
    assert (clean.verdict, clean.behind, clean.conflicts) == (refresh.REFRESHABLE_CLEAN, 4, ())
    snap = refresh.plan(pull(), behind=4, conflicts=(SNAPSHOT,), snapshot_paths=(SNAPSHOT,))
    assert snap.verdict == refresh.CONFLICT_SNAPSHOT_ONLY
    assert snap.snapshot == (SNAPSHOT,)
    other = refresh.plan(pull(), behind=2, conflicts=("src/native.rs",))
    assert other.verdict == refresh.CONFLICT_OTHER
    assert other.snapshot == ()


def test_plan_reports_the_skip_reason_before_any_merge() -> None:
    held = refresh.plan(pull(labels=("factory:99",)), behind=3, conflicts=())
    assert held.verdict == "SKIP-numeric-owner"
    assert refresh.counts([held, refresh.plan(pull(), behind=0, conflicts=())]) == {
        "SKIP-behind-0": 1,
        "SKIP-numeric-owner": 1,
    }


# Approval on the current commit -------------------------------------------------------


def test_approved_at_head_requires_an_approval_of_this_head() -> None:
    head = "a" * 40
    old = "b" * 40
    assert refresh.approved_at_head((refresh.Review("APPROVED", head, "alice"),), head)
    assert not refresh.approved_at_head((refresh.Review("APPROVED", old, "alice"),), head)
    assert not refresh.approved_at_head((), head)


def test_approved_at_head_honours_the_latest_review_per_author() -> None:
    head = "a" * 40
    reviews = (
        refresh.Review("APPROVED", head, "alice"),
        refresh.Review("CHANGES_REQUESTED", head, "bob"),
        refresh.Review("APPROVED", head, "bob"),
    )
    assert refresh.approved_at_head(reviews, head)
    blocked = (
        refresh.Review("APPROVED", head, "alice"),
        refresh.Review("CHANGES_REQUESTED", head, "alice"),
    )
    assert not refresh.approved_at_head(blocked, head)
    dismissed = (
        refresh.Review("APPROVED", head, "alice"),
        refresh.Review("DISMISSED", head, "alice"),
    )
    assert not refresh.approved_at_head(dismissed, head)


# CLI: dry run is read-only ------------------------------------------------


def test_cli_dry_run_reports_a_clean_merge_and_never_pushes(
    tmp_path: Path, fake: FakeGitHub
) -> None:
    work, origin, head = make_repo(tmp_path)
    before = git(origin, "rev-parse", "feature", bare=True)
    fake.routes["pr-list"] = [pr_row(5, head)]
    fake.routes["pulls/5/reviews"] = [review(head)]
    code, out = invoke(["refresh", "--checkout", str(work), "--snapshot-path", SNAPSHOT])
    assert code == 0, out
    assert "REFRESHABLE-CLEAN" in out
    assert "Dry run" in out
    assert git(origin, "rev-parse", "feature", bare=True) == before


def test_cli_dry_run_names_other_conflicts_as_a_human_lane(
    tmp_path: Path, fake: FakeGitHub
) -> None:
    work, _origin, head = make_repo(tmp_path, conflict="src/native.rs")
    fake.routes["pr-list"] = [pr_row(6, head)]
    fake.routes["pulls/6/reviews"] = [review(head)]
    code, out = invoke(["refresh", "--checkout", str(work), "--snapshot-path", SNAPSHOT])
    assert code == 0, out
    assert refresh.CONFLICT_OTHER in out
    assert "src/native.rs" in out


# CLI: execute -------------------------------------------------------------


def test_cli_execute_pushes_the_clean_merge_without_force(
    tmp_path: Path, fake: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    identity(monkeypatch)
    work, origin, head = make_repo(tmp_path)
    fake.routes["pr-list"] = [pr_row(7, head)]
    fake.routes["pulls/7/reviews"] = [review(head)]
    code, out = invoke(["refresh", "--checkout", str(work), "--execute"])
    assert code == 0, out
    assert "pushed" in out
    pushed = git(origin, "rev-parse", "feature", bare=True)
    assert pushed != head
    parents = git(origin, "rev-list", "--parents", "-n", "1", pushed, bare=True).split()
    assert len(parents) == 3  # the merge commit, the old head and main


def test_cli_execute_regenerates_a_snapshot_only_conflict(
    tmp_path: Path, fake: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    identity(monkeypatch)
    work, origin, head = make_repo(tmp_path, conflict=SNAPSHOT)
    script = tmp_path / "regenerate.sh"
    script.write_text(f"#!/bin/sh\nprintf 'regenerated\\n' > {SNAPSHOT}\n")
    script.chmod(0o755)
    fake.routes["pr-list"] = [pr_row(8, head)]
    fake.routes["pulls/8/reviews"] = [review(head)]
    code, out = invoke(
        [
            "refresh",
            "--checkout",
            str(work),
            "--execute",
            "--snapshot-path",
            SNAPSHOT,
            "--regenerate-command",
            str(script),
            "--check-command",
            "true",
        ]
    )
    assert code == 0, out
    assert "pushed" in out
    pushed = git(origin, "rev-parse", "feature", bare=True)
    blob = git(origin, "show", f"{pushed}:{SNAPSHOT}", bare=True)
    assert blob == "regenerated"


def test_cli_ready_label_without_head_approval_is_not_a_candidate(
    tmp_path: Path, fake: FakeGitHub
) -> None:
    work, origin, head = make_repo(tmp_path)
    before = git(origin, "rev-parse", "feature", bare=True)
    fake.routes["pr-list"] = [pr_row(9, head, labels=("factory", "factory:ready"), approved=True)]
    fake.routes["pulls/9/reviews"] = [review("b" * 40)]  # approval of an older head
    code, out = invoke(["refresh", "--checkout", str(work)])
    assert code == 0, out
    assert "SKIP-not-approved" in out
    assert git(origin, "rev-parse", "feature", bare=True) == before


def test_cli_execute_refuses_a_regeneration_that_stages_other_files(
    tmp_path: Path, fake: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    identity(monkeypatch)
    work, origin, head = make_repo(tmp_path, conflict=SNAPSHOT)
    script = tmp_path / "regenerate.sh"
    script.write_text(
        f"#!/bin/sh\nprintf 'regenerated\\n' > {SNAPSHOT}\n"
        "printf 'evil\\n' > README.md\ngit add README.md\n"
    )
    script.chmod(0o755)
    fake.routes["pr-list"] = [pr_row(10, head)]
    fake.routes["pulls/10/reviews"] = [review(head)]
    code, out = invoke(
        [
            "refresh",
            "--checkout",
            str(work),
            "--execute",
            "--snapshot-path",
            SNAPSHOT,
            "--regenerate-command",
            str(script),
            "--check-command",
            "true",
        ]
    )
    assert code == 0, out
    assert "skipped" in out and "README.md" in out
    assert git(origin, "rev-parse", "feature", bare=True) == head


def test_cli_execute_push_lease_refuses_a_branch_that_already_moved(
    tmp_path: Path, fake: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    identity(monkeypatch)
    work, origin, head = make_repo(tmp_path)
    # The branch moves after PR #11's planned head: PR #12 sits on the moved
    # head, so #11's leased push must refuse while #12's lands.
    git(work, "checkout", "-q", "feature")
    (work / "more.txt").write_text("more\n")
    git(work, "add", ".")
    git(work, "commit", "-qm", "feature moves")
    moved = git(work, "rev-parse", "HEAD")
    git(work, "push", "-q", "origin", "feature")
    git(work, "checkout", "-q", "main")
    fake.routes["pr-list"] = [pr_row(11, head), pr_row(12, moved)]
    fake.routes["pulls/11/reviews"] = [review(head)]
    fake.routes["pulls/12/reviews"] = [review(moved)]
    code, out = invoke(["refresh", "--checkout", str(work), "--execute"])
    assert code == 0, out
    assert "PR #11: skipped" in out and "push refused" in out
    assert "PR #12: pushed" in out
    pushed = git(origin, "rev-parse", "feature", bare=True)
    parents = git(origin, "rev-list", "--parents", "-n", "1", pushed, bare=True).split()
    assert len(parents) == 3 and parents[1] == moved


def test_cli_execute_fails_closed_when_main_cannot_be_fetched(
    tmp_path: Path, fake: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    identity(monkeypatch)
    work, origin, head = make_repo(tmp_path)
    git(work, "remote", "set-url", "origin", str(tmp_path / "nonexistent.git"))
    fake.routes["pr-list"] = [pr_row(13, head)]
    fake.routes["pulls/13/reviews"] = [review(head)]
    code, out = invoke(["refresh", "--checkout", str(work), "--execute"])
    assert code != 0, out
    assert "refusing to execute" in out
    assert git(origin, "rev-parse", "feature", bare=True) == head
