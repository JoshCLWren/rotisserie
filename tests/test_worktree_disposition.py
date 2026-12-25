"""Real local git histories, without touching operator worktrees."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from rotisserie.domain.worktree_disposition import Disposition
from rotisserie.factory_console.service.worktree_disposition import inspect_detached_worktrees


def git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


@pytest.fixture
def repos(tmp_path: Path) -> tuple[Path, Path]:
    repo, worktree = tmp_path / "repo", tmp_path / "worker"
    repo.mkdir()
    git(repo, "init", "-b", "main")
    git(repo, "config", "user.name", "Fixture")
    git(repo, "config", "user.email", "fixture@example.invalid")
    (repo / "readme").write_text("initial\n")
    git(repo, "add", "readme")
    git(repo, "commit", "-m", "initial")
    git(repo, "worktree", "add", "--detach", str(worktree))
    return repo, worktree


def inspect(repo: Path, *, now: int = 4_000_000_000) -> Disposition:
    results = inspect_detached_worktrees(repo, now=now, grace_seconds=3600)
    assert len(results) == 1
    return results[0]


def commit(path: Path, value: str) -> str:
    (path / "readme").write_text(value + "\n")
    git(path, "commit", "-am", value)
    return git(path, "rev-parse", "HEAD")


def test_reachable_clean_and_old(repos: tuple[Path, Path]) -> None:
    repo, worktree = repos
    result = inspect(repo)
    assert result.state == "candidate"
    assert result.head == git(worktree, "rev-parse", "HEAD")
    assert result.preserve == ()
    assert result.reasons == ()
    assert worktree.exists()


def test_old_reflog_commit_is_not_lost_after_reset(repos: tuple[Path, Path]) -> None:
    repo, worktree = repos
    orphan = commit(worktree, "unique")
    git(worktree, "reset", "--hard", "main")
    finding = inspect(repo)
    assert finding.state == "preserve"
    assert finding.preserve == (orphan,)
    assert worktree.exists()
    git(repo, "branch", "recovery", orphan)
    assert inspect(repo).state == "candidate"


def test_squash_equivalent_is_not_reachability(repos: tuple[Path, Path]) -> None:
    repo, worktree = repos
    orphan = commit(worktree, "changes")
    git(repo, "cherry-pick", orphan)
    # Make commit identity distinct even if the fixture runs within one second.
    git(repo, "commit", "--amend", "-m", "squashed changes")
    assert inspect(repo).preserve == (orphan,)


@pytest.mark.parametrize("dirty", ["tracked", "untracked", "ignored", "staged"])
def test_dirty_worktree_is_kept(repos: tuple[Path, Path], dirty: str) -> None:
    repo, worktree = repos
    if dirty == "tracked":
        (worktree / "readme").write_text("dirty")
    elif dirty == "staged":
        (worktree / "readme").write_text("dirty")
        git(worktree, "add", "readme")
    else:
        if dirty == "ignored":
            info = Path(
                git(repo, "rev-parse", "--path-format=absolute", "--git-path", "info/exclude")
            )
            info.write_text("ignored\n")
        (worktree / dirty).write_text("important")
    result = inspect(repo)
    assert result.state == "keep"
    assert "dirty" in result.reasons
    assert worktree.exists()


def test_recent_or_locked_worktree_is_kept(repos: tuple[Path, Path]) -> None:
    repo, worktree = repos
    assert "grace-period" in inspect(repo, now=1).reasons
    git(repo, "worktree", "lock", str(worktree))
    assert "locked" in inspect(repo).reasons


def test_missing_reflog_keeps_worktree(repos: tuple[Path, Path]) -> None:
    repo, worktree = repos
    path = Path(git(worktree, "rev-parse", "--path-format=absolute", "--git-path", "logs/HEAD"))
    path.unlink()
    assert inspect(repo).state == "keep"


def test_remote_tracking_ref_alone_is_not_proof(repos: tuple[Path, Path]) -> None:
    repo, worktree = repos
    orphan = commit(worktree, "unique")
    git(repo, "update-ref", "refs/remotes/origin/worker", orphan)
    assert inspect(repo).preserve == (orphan,)


def test_shallow_history_keeps_worktree(repos: tuple[Path, Path]) -> None:
    repo, _ = repos
    path = Path(git(repo, "rev-parse", "--path-format=absolute", "--git-path", "shallow"))
    path.write_text(git(repo, "rev-parse", "HEAD") + "\n")
    assert inspect(repo).state == "keep"


def test_hidden_index_entries_keep_worktree(repos: tuple[Path, Path]) -> None:
    repo, worktree = repos
    git(worktree, "update-index", "--assume-unchanged", "readme")
    (worktree / "readme").write_text("hidden")
    assert "hidden-index-entries" in inspect(repo).reasons


def test_primary_detached_is_not_removal_candidate(repos: tuple[Path, Path]) -> None:
    repo, _ = repos
    git(repo, "checkout", "--detach")
    findings = inspect_detached_worktrees(repo, now=4_000_000_000, grace_seconds=3600)
    assert findings[0].state == "keep"
    assert findings[0].reasons == ("primary-worktree",)


def unvisited_commit(repo: Path) -> str:
    tree = git(repo, "rev-parse", "HEAD^{tree}")
    return git(repo, "commit-tree", tree, "-p", "HEAD", "-m", "unvisited local work")


@pytest.mark.parametrize(
    "ref", ["refs/worktree/recovery", "refs/bisect/hidden", "refs/rewritten/hidden"]
)
def test_unique_worktree_ref_is_not_removal_candidate(repos: tuple[Path, Path], ref: str) -> None:
    repo, worktree = repos
    orphan = unvisited_commit(repo)
    git(worktree, "update-ref", ref, orphan)
    assert git(worktree, "rev-parse", ref) == orphan
    assert not git(repo, "branch", "--contains", orphan)
    assert orphan not in git(worktree, "reflog", "show", "--format=%H", "HEAD")
    result = inspect(repo)
    assert result.state == "keep"
    assert "worktree-local-state" in result.reasons


def test_unfinished_operation_without_dirty_index_keeps_worktree(repos: tuple[Path, Path]) -> None:
    repo, worktree = repos
    orphan = unvisited_commit(repo)
    pseudoref = Path(
        git(worktree, "rev-parse", "--path-format=absolute", "--git-path", "MERGE_HEAD")
    )
    pseudoref.write_text(orphan + "\n")
    assert not git(worktree, "status", "--porcelain")
    assert inspect(repo).state == "keep"


def test_orig_head_is_preservation_evidence(repos: tuple[Path, Path]) -> None:
    repo, worktree = repos
    orphan = unvisited_commit(repo)
    git(worktree, "update-ref", "ORIG_HEAD", orphan)
    result = inspect(repo)
    assert result.state == "preserve"
    assert result.preserve == (orphan,)


def test_retained_worktree_ref_reflog_without_ref_keeps_worktree(repos: tuple[Path, Path]) -> None:
    repo, worktree = repos
    orphan = unvisited_commit(repo)
    ref = "refs/worktree/recovery"
    git(worktree, "update-ref", "--create-reflog", ref, orphan)
    path = Path(git(worktree, "rev-parse", "--path-format=absolute", "--git-path", ref))
    log = Path(git(worktree, "rev-parse", "--path-format=absolute", "--git-path", "logs/" + ref))
    assert orphan in log.read_text()
    # A stale private reflog can retain evidence after the ref file is gone.
    path.unlink()
    path.parent.rmdir()
    assert inspect(repo).state == "keep"


def test_replaced_path_cannot_prove_original_history_safe(repos: tuple[Path, Path]) -> None:
    repo, worktree = repos
    orphan = commit(worktree, "unique to original worktree")
    git(worktree, "reset", "--hard", "main")
    assert inspect(repo).preserve == (orphan,)
    worktree.rename(worktree.with_name("displaced"))
    other = worktree.with_name("other")
    git(repo, "clone", "--no-local", str(repo), str(other))
    git(other, "worktree", "add", "--detach", str(worktree))
    assert git(worktree, "rev-parse", "HEAD") == git(repo, "rev-parse", "HEAD")
    finding = inspect(repo)
    assert finding.state == "keep"
    assert finding.reasons == ("worktree-identity-mismatch",)


def test_submodule_ignored_files_keep_detached_worktree(repos: tuple[Path, Path]) -> None:
    repo, worktree = repos
    child = repo.with_name("child")
    git(repo, "clone", "--no-local", str(repo), str(child))
    git(repo, "-c", "protocol.file.allow=always", "submodule", "add", str(child), "nested")
    git(repo, "commit", "-m", "add nested repository")
    git(worktree, "reset", "--hard", "main")
    nested = worktree / "nested"
    # Old-form submodules keep their Git directory inside the nested checkout.
    git(worktree, "clone", "--no-local", str(child), str(nested))
    exclude = Path(git(nested, "rev-parse", "--path-format=absolute", "--git-path", "info/exclude"))
    exclude.write_text("private.txt\n")
    private = nested / "private.txt"
    private.write_text("local work\n")
    assert git(nested, "status", "--porcelain", "--ignored=matching") == "!! private.txt"
    assert not git(
        worktree, "status", "--porcelain", "--ignored=matching", "--ignore-submodules=none"
    )

    result = inspect(repo)
    assert result.state == "keep"
    assert "submodule-history-unverified" in result.reasons
    assert private.read_text() == "local work\n"
