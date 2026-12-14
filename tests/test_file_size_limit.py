"""File-size lint: caps are derived from the base ref, never a baseline file.

A file that exists on the base ref may not grow past its base-ref size (the
absolute LIMIT still applies as a floor for under-limit files); a shrink
needs no record edit because the next check derives the lower cap; a file
new on the branch keeps the absolute LIMIT.
"""

from __future__ import annotations

import importlib.util
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "check_file_size.py"
REPO_ROOT = SCRIPT.parents[1]
spec = importlib.util.spec_from_file_location("check_file_size", SCRIPT)
assert spec is not None and spec.loader is not None
check = importlib.util.module_from_spec(spec)
spec.loader.exec_module(check)


def test_a_new_file_over_the_limit_fails() -> None:
    assert check.problems({"a.py": 501}, {}) == [
        "a.py: 501 lines, over the 500-line limit; split it into smaller files"
    ]
    assert check.problems({"a.py": 500}, {}) == []


def test_an_existing_file_may_not_grow_past_its_base_ref_size() -> None:
    assert check.problems({"big.py": 900}, {"big.py": 900}) == []
    assert check.problems({"big.py": 901}, {"big.py": 900}) == [
        "big.py: 901 lines, grew past its cap of 900 lines "
        "(size on base ref: 900); split it into smaller files"
    ]


def test_a_shrink_is_banked_without_any_record_edit() -> None:
    # No "lower/remove its entry" instruction: the next check derives the
    # lower cap from the base tree, so shrinking is simply allowed.
    assert check.problems({"big.py": 800}, {"big.py": 900}) == []
    assert check.problems({"big.py": 300}, {"big.py": 900}) == []
    assert check.problems({}, {"big.py": 900}) == []  # deleted file


def test_an_under_limit_file_keeps_the_absolute_limit_as_its_cap() -> None:
    assert check.problems({"a.py": 500}, {"a.py": 400}) == []
    assert check.problems({"a.py": 501}, {"a.py": 400}) == [
        "a.py: 501 lines, grew past its cap of 500 lines "
        "(size on base ref: 400); split it into smaller files"
    ]


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, capture_output=True, text=True, check=True
    ).stdout.strip()


def _write_lines(path: Path, lines: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("x\n" * lines)


def _make_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main", "--quiet")
    _git(repo, "config", "user.email", "test@example.invalid")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "commit.gpgsign", "false")
    _write_lines(repo / "big.py", 900)
    _write_lines(repo / "other.py", 700)
    _write_lines(repo / "small.py", 10)
    _write_lines(repo / "prototype" / "huge.py", 900)
    _git(repo, "add", "-A")
    _git(repo, "commit", "--quiet", "-m", "base")
    _git(repo, "checkout", "--quiet", "-b", "feature")
    return repo


def test_base_sizes_are_derived_from_git_blobs_on_the_base_ref(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    assert check.base_sizes(repo) == {"big.py": 900, "other.py": 700, "small.py": 10}
    _write_lines(repo / "big.py", 901)
    assert check.problems(check.sizes(repo), check.base_sizes(repo)) == [
        "big.py: 901 lines, grew past its cap of 900 lines "
        "(size on base ref: 900); split it into smaller files"
    ]
    _write_lines(repo / "big.py", 800)
    assert check.problems(check.sizes(repo), check.base_sizes(repo)) == []


def test_a_committed_shrink_lowers_the_next_cap_automatically(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    _write_lines(repo / "big.py", 800)
    _git(repo, "add", "-A")
    _git(repo, "commit", "--quiet", "-m", "shrink big.py")
    _git(repo, "branch", "next-main", "HEAD")
    _write_lines(repo / "big.py", 850)
    bases = check.base_sizes(repo, "next-main")
    assert bases["big.py"] == 800
    assert check.problems(check.sizes(repo), bases) == [
        "big.py: 850 lines, grew past its cap of 800 lines "
        "(size on base ref: 800); split it into smaller files"
    ]
    assert not (repo / "tests" / "file_size_baseline.json").exists()


def test_a_branch_is_compared_to_its_branch_point_not_a_moved_main(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    _git(repo, "checkout", "--quiet", "main")
    _write_lines(repo / "big.py", 800)
    _git(repo, "add", "-A")
    _git(repo, "commit", "--quiet", "-m", "main shrinks big.py")
    _git(repo, "checkout", "--quiet", "feature")
    # The branch never touched big.py; the moved main tip must not fail it.
    assert check.base_sizes(repo)["big.py"] == 900
    assert check.problems(check.sizes(repo), check.base_sizes(repo)) == []


def test_parallel_branches_share_no_cap_record_to_collide_on(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    _write_lines(repo / "big.py", 800)
    _git(repo, "add", "-A")
    _git(repo, "commit", "--quiet", "-m", "pr-a shrinks big.py")
    assert check.problems(check.sizes(repo), check.base_sizes(repo)) == []
    _git(repo, "checkout", "--quiet", "-b", "pr-b", "main")
    _write_lines(repo / "other.py", 600)
    _git(repo, "add", "-A")
    _git(repo, "commit", "--quiet", "-m", "pr-b shrinks other.py")
    assert check.problems(check.sizes(repo), check.base_sizes(repo)) == []
    changed = _git(repo, "diff", "--name-only", "main...HEAD").splitlines()
    assert changed == ["other.py"]  # no shared baseline/record file edited


def test_a_new_file_in_git_keeps_the_absolute_limit(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    _write_lines(repo / "new.py", 501)
    _git(repo, "add", "new.py")
    assert check.problems(check.sizes(repo), check.base_sizes(repo)) == [
        "new.py: 501 lines, over the 500-line limit; split it into smaller files"
    ]
    _write_lines(repo / "new.py", 500)
    assert check.problems(check.sizes(repo), check.base_sizes(repo)) == []


def test_the_only_exception_is_the_narrow_prototype_prefix(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    assert check.EXCLUDED == ("prototype/",)
    _write_lines(repo / "prototype" / "huge.py", 1200)
    assert "prototype/huge.py" not in check.sizes(repo)
    assert check.problems(check.sizes(repo), check.base_sizes(repo)) == []


def test_a_missing_base_ref_fails_closed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(check.BASE_REF_ENV, raising=False)
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "trunk", "--quiet")
    _git(repo, "config", "user.email", "test@example.invalid")
    _git(repo, "config", "user.name", "Test")
    _write_lines(repo / "a.py", 600)
    _git(repo, "add", "-A")
    _git(repo, "commit", "--quiet", "-m", "base")
    with pytest.raises(RuntimeError, match="FILE_SIZE_BASE_REF"):
        check.base_sizes(repo)
    assert check.main([], root=repo) == 1


def test_the_repository_has_no_committed_baseline_registry() -> None:
    assert not (REPO_ROOT / "tests" / "file_size_baseline.json").exists()
    assert "file_size_baseline.json" not in SCRIPT.read_text()


def test_the_repository_passes_the_lint() -> None:
    assert check.main() == 0
