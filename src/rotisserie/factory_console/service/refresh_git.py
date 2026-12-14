"""Bounded local git and build steps for ``baste refresh``.

Only a temporary clone is written: the operator's checkout is never modified,
and nothing is pushed unless the caller explicitly executes a refresh. Every
subprocess runs under a shared deadline; a step that cannot finish in time is
reported as a skip instead of hanging the console.
"""

from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
import tempfile
import time
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from rotisserie.factory_console.service.refresh import parse_merge_tree

REMOTE = re.compile(r"github\.com[:/](?P<slug>[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?/?$")
SHA = re.compile(r"^[0-9a-f]{40}$")
DEFAULT_GIT_TIMEOUT = 120.0


class GitError(RuntimeError):
    """A git or build step failed in a way the command reports as a skip."""


class DeadlineExceeded(TimeoutError):
    """The shared time budget for this refresh ran out."""


@dataclass
class Budget:
    """One deadline shared by every bounded step of a command."""

    seconds: float
    started: float = field(default_factory=time.monotonic)

    def left(self) -> float:
        remaining = self.seconds - (time.monotonic() - self.started)
        if remaining <= 0:
            raise DeadlineExceeded(f"the {self.seconds:.0f}s time budget ran out")
        return remaining

    def step(self) -> float:
        return min(self.left(), DEFAULT_GIT_TIMEOUT)


@dataclass(frozen=True)
class Run:
    """A finished subprocess: exit code and captured text."""

    code: int
    out: str
    err: str

    @property
    def ok(self) -> bool:
        return self.code == 0

    def tail(self, limit: int = 400) -> str:
        text = (self.err or self.out).strip()
        return text if len(text) <= limit else "..." + text[-limit:]


def run(
    argv: Sequence[str],
    *,
    cwd: Path,
    timeout: float,
    env: dict[str, str] | None = None,
) -> Run:
    """Run one bounded command; a timeout or a missing program is a failed Run."""
    try:
        done = subprocess.run(
            list(argv),
            cwd=str(cwd),
            capture_output=True,
            text=True,
            timeout=max(0.1, timeout),
            check=False,
            env=env,
        )
    except subprocess.TimeoutExpired:
        return Run(124, "", f"timed out after {timeout:.0f}s")
    except OSError as exc:
        return Run(127, "", str(exc))
    return Run(done.returncode, done.stdout, done.stderr)


def git(directory: Path, *arguments: str, budget: Budget) -> Run:
    """One bounded git command in ``directory``."""
    return run(("git", *arguments), cwd=directory, timeout=budget.step())


def must_git(directory: Path, *arguments: str, budget: Budget) -> str:
    """Git output, or a GitError carrying the command's own message."""
    result = git(directory, *arguments, budget=budget)
    if not result.ok:
        raise GitError(f"git {arguments[0]} failed: {result.tail(200)}")
    return result.out


def repository_root(start: Path, *, budget: Budget) -> Path | None:
    result = run(("git", "rev-parse", "--show-toplevel"), cwd=start, timeout=budget.step())
    if not result.ok:
        return None
    found = result.out.strip()
    return Path(found) if found else None


def remote_slug(url: str) -> str:
    """``owner/name`` from a GitHub remote URL, or ""."""
    match = REMOTE.search(url.strip())
    return match.group("slug") if match else ""


def origin_url(checkout: Path, *, budget: Budget) -> str:
    result = git(checkout, "remote", "get-url", "origin", budget=budget)
    return result.out.strip() if result.ok else ""


def detect_checkout(start: Path, repo: str, *, budget: Budget) -> Path | None:
    """The checkout at or above ``start`` whose origin is ``repo``, or None."""
    root = repository_root(start, budget=budget)
    if root is None:
        return None
    slug = remote_slug(origin_url(root, budget=budget))
    return root if slug.lower() == repo.lower() else None


@contextmanager
def temp_clone(checkout: Path, *, budget: Budget) -> Iterator[Path]:
    """A throwaway shared clone of ``checkout``; removed when the block ends."""
    directory = Path(tempfile.mkdtemp(prefix="baste-refresh-", dir=_temp_parent()))
    try:
        result = run(
            ("git", "clone", "--quiet", "--shared", "--no-checkout", str(checkout), "."),
            cwd=directory,
            timeout=budget.step(),
        )
        if not result.ok:
            raise GitError(f"could not clone {checkout}: {result.tail()}")
        yield directory
    finally:
        shutil.rmtree(directory, ignore_errors=True)


def _temp_parent() -> str:
    preferred = Path("/tmp/opencode")
    return str(preferred) if preferred.is_dir() else tempfile.gettempdir()


def point_origin(repo: Path, url: str, *, budget: Budget) -> None:
    """Make the temp clone's origin the real one, so fetches and pushes go there."""
    if url:
        must_git(repo, "remote", "set-url", "origin", url, budget=budget)


def object_exists(repo: Path, revision: str, *, budget: Budget) -> bool:
    return git(repo, "cat-file", "-e", f"{revision}^{{commit}}", budget=budget).ok


def main_revision(repo: Path, base: str, *, budget: Budget) -> tuple[str, str]:
    """``(sha, note)`` for the default branch: fetch it, then use what is there."""
    ref = f"refs/heads/{base}"
    fetched = git(
        repo,
        "fetch",
        "--no-tags",
        "origin",
        f"+{ref}:refs/remotes/origin/{base}",
        budget=budget,
    )
    note = "" if fetched.ok else f"could not fetch origin/{base} ({fetched.tail(120)})"
    for revision in (f"refs/remotes/origin/{base}", base, "HEAD"):
        result = git(repo, "rev-parse", "--verify", revision, budget=budget)
        sha = result.out.strip()
        if result.ok and SHA.fullmatch(sha):
            return sha, note
    return "", note or f"{base} could not be read"


def behind_count(repo: Path, head: str, main: str, *, budget: Budget) -> int | None:
    """Commits in main that head lacks, or None when git cannot count them."""
    result = git(repo, "rev-list", "--count", f"{head}..{main}", budget=budget)
    text = result.out.strip()
    return int(text) if result.ok and text.isdigit() else None


def fetch_head(
    repo: Path, pull: int, branch: str, head: str, *, budget: Budget
) -> tuple[bool, str]:
    """Fetch one pull request head into a private ref; ``(found, detail)``."""
    refs = [f"+refs/pull/{pull}/head:refs/refresh/{pull}"]
    if branch:
        refs.append(f"+refs/heads/{branch}:refs/refresh/{pull}")
    for ref in refs:
        result = git(repo, "fetch", "--no-tags", "origin", ref, budget=budget)
        if result.ok and object_exists(repo, head, budget=budget):
            return True, ""
    return False, "the pull request head could not be fetched"


def merge_tree(repo: Path, main: str, head: str, *, budget: Budget) -> tuple[str, ...] | None:
    """Conflicted paths from a trial merge, () when clean, None when it failed."""
    result = git(repo, "merge-tree", "--write-tree", "--name-only", main, head, budget=budget)
    if result.code == 0:
        return ()
    if result.code == 1:
        return parse_merge_tree(result.out)
    return None


@dataclass(frozen=True)
class Merged:
    """The trial merge left in the working tree."""

    clean: bool
    conflicts: tuple[str, ...]
    detail: str = ""


def merge_main(repo: Path, head: str, main: str, *, budget: Budget) -> Merged:
    """Check out ``head`` and merge ``main`` without committing."""
    # A previous candidate may have stopped mid-merge; the temp clone is ours,
    # so discard that state before switching.
    git(repo, "merge", "--abort", budget=budget)
    must_git(repo, "checkout", "--quiet", "--force", "-B", "refresh", head, budget=budget)
    result = git(repo, "merge", "--no-ff", "--no-commit", main, budget=budget)
    if result.ok:
        return Merged(True, ())
    conflicted = git(repo, "diff", "--name-only", "--diff-filter=U", budget=budget)
    conflicts = tuple(sorted(line for line in conflicted.out.splitlines() if line))
    if result.code == 1 and conflicted.ok:
        return Merged(False, conflicts, result.tail(200))
    raise GitError(f"merge failed: {result.tail(200)}")


def abort_merge(repo: Path, *, budget: Budget) -> None:
    git(repo, "merge", "--abort", budget=budget)


def pending_paths(repo: Path, *, budget: Budget) -> tuple[str, ...]:
    """Paths the working tree still has to settle: unmerged or unstaged changes.

    Staged changes are the merge itself (main's side), not something a
    regeneration produced; untracked build outputs are excluded.
    """
    found: set[str] = set()
    for arguments in (
        ("diff", "--name-only", "--diff-filter=U"),
        ("diff", "--name-only"),
    ):
        result = git(repo, *arguments, budget=budget)
        if not result.ok:
            raise GitError(f"could not read status: {result.tail(200)}")
        found.update(line for line in result.out.splitlines() if line)
    return tuple(sorted(found))


def add(repo: Path, paths: Sequence[str], *, budget: Budget) -> None:
    if paths:
        must_git(repo, "add", "--", *paths, budget=budget)


def commit(repo: Path, message: str, *, budget: Budget) -> str:
    must_git(repo, "commit", "--quiet", "-m", message, budget=budget)
    return must_git(repo, "rev-parse", "HEAD", budget=budget).strip()


def staged_index(repo: Path, *, budget: Budget) -> dict[str, str]:
    """Map each indexed path to its staged blob sha(s), for change detection."""
    result = git(repo, "ls-files", "-s", budget=budget)
    if not result.ok:
        raise GitError(f"could not read the index: {result.tail(200)}")
    entries: dict[str, set[str]] = {}
    for line in result.out.splitlines():
        if "\t" not in line:
            continue
        meta, path = line.split("\t", 1)
        parts = meta.split()
        if len(parts) >= 2:
            entries.setdefault(path, set()).add(parts[1])
    return {path: ",".join(sorted(shas)) for path, shas in entries.items()}


def push(repo: Path, branch: str, expected_head: str, *, budget: Budget) -> Run:
    """Push the checked-out commit to ``branch``, leased to the planned head.

    The lease makes the push itself a compare-and-swap: it succeeds only
    while the remote branch still points at ``expected_head`` (the head the
    plan was made from), so a branch that moved in either direction —
    including rewound to an ancestor — refuses the push.
    """
    lease = f"--force-with-lease=refs/heads/{branch}:{expected_head}"
    return git(
        repo, "push", "--porcelain", lease, "origin", f"HEAD:refs/heads/{branch}", budget=budget
    )


def command_argv(command: str) -> tuple[str, ...]:
    """Split a configured command into argv; no shell is ever involved."""
    return tuple(shlex.split(command))


def run_command(
    repo: Path,
    command: str,
    *,
    budget: Budget,
    extra_env: dict[str, str] | None = None,
) -> Run:
    """Run a repo-prescribed build command in the temp clone, bounded."""
    argv = command_argv(command)
    if not argv:
        return Run(2, "", "the command is empty")
    env = dict(os.environ)
    env.update(extra_env or {})
    return run(argv, cwd=repo, timeout=budget.left(), env=env)
