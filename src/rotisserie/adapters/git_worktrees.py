"""Read local worktree/ref/reflog evidence without modifying repository state."""

from __future__ import annotations

import os
import re
import stat
import subprocess
from dataclasses import dataclass
from pathlib import Path

_OID = re.compile(rb"(?:[0-9a-f]{40}|[0-9a-f]{64})")
_LOG = re.compile(rb"([0-9a-f]+) ([0-9a-f]+) [^\n]+> ([0-9]+) [+-][0-9]{4}(?:\t.*)?")


class IncompleteEvidence(RuntimeError):
    """Local facts could not establish safety."""


@dataclass(frozen=True)
class Worktree:
    path: Path
    head: str
    locked: bool
    prunable: bool
    primary: bool
    common: Path


def git(path: Path, *args: str) -> bytes:
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(GIT_OPTIONAL_LOCKS="0", GIT_NO_REPLACE_OBJECTS="1", GIT_NO_LAZY_FETCH="1")
    try:
        result = subprocess.run(
            ["git", "-C", str(path), "-c", "core.fsmonitor=false", *args],
            env=env,
            capture_output=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise IncompleteEvidence("git-command-unavailable") from exc
    if result.returncode:
        raise IncompleteEvidence("git-command-failed")
    return result.stdout


def detached(repo: Path) -> tuple[Worktree, ...]:
    common = Path(
        os.fsdecode(
            git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir").removesuffix(b"\n")
        )
    )
    entries = []
    records = git(repo, "worktree", "list", "--porcelain", "-z").split(b"\0\0")
    for index, record in enumerate(records):
        fields = dict(field.partition(b" ")[::2] for field in record.split(b"\0") if field)
        if b"detached" not in fields:
            continue
        if b"worktree" not in fields or not _OID.fullmatch(fields.get(b"HEAD", b"")):
            raise IncompleteEvidence("invalid-worktree-record")
        entries.append(
            Worktree(
                Path(os.fsdecode(fields[b"worktree"])),
                fields[b"HEAD"].decode(),
                b"locked" in fields,
                b"prunable" in fields,
                index == 0,
                common,
            )
        )
    return tuple(entries)


def _path(tree: Path, name: str) -> Path:
    return Path(
        os.fsdecode(
            git(tree, "rev-parse", "--path-format=absolute", "--git-path", name).rstrip(b"\n")
        )
    )


def _identity(tree: Worktree) -> Path:
    """Tie facts read via the checkout path back to its owner's registration."""
    admin = Path(os.fsdecode(git(tree.path, "rev-parse", "--absolute-git-dir").removesuffix(b"\n")))
    try:
        if admin.parent != tree.common / "worktrees":
            raise IncompleteEvidence("worktree-identity-mismatch")
        backlink = Path(os.fsdecode((admin / "gitdir").read_bytes().removesuffix(b"\n")))
        # With extensions.relativeWorktrees the backlink is relative to admin.
        if (admin / backlink).resolve(strict=True) != (tree.path / ".git").resolve(strict=True):
            raise IncompleteEvidence("worktree-identity-mismatch")
        if (admin / "HEAD").read_bytes().removesuffix(b"\n") != tree.head.encode():
            raise IncompleteEvidence("head-changed")
    except OSError as exc:
        raise IncompleteEvidence("worktree-identity-unavailable") from exc
    return admin


def _local_state(path: Path, head: str) -> bytes | None:
    """Refuse unknown linked-worktree metadata; return the exact ORIG_HEAD if present.

    In the files ref backend, refs, pseudorefs and unfinished operation state
    can be private to this administrative directory. Its removal would discard
    evidence that never passed through HEAD. Treat unfamiliar entries as
    preservation blockers rather than trying to interpret every Git operation.
    """
    admin = Path(os.fsdecode(git(path, "rev-parse", "--absolute-git-dir").rstrip(b"\n")))
    regular = {"HEAD", "index", "commondir", "gitdir", "ORIG_HEAD", "COMMIT_EDITMSG"}
    try:
        original = None
        for entry in admin.iterdir():
            mode = entry.lstat().st_mode
            if entry.name in regular and stat.S_ISREG(mode):
                if entry.name == "ORIG_HEAD":
                    original = entry.read_bytes()
            elif entry.name == "refs" and stat.S_ISDIR(mode):
                if any(entry.iterdir()):
                    raise IncompleteEvidence("worktree-local-state")
            elif entry.name == "logs" and stat.S_ISDIR(mode):
                for log in entry.iterdir():
                    if log.name != "HEAD" or not stat.S_ISREG(log.lstat().st_mode):
                        raise IncompleteEvidence("worktree-local-state")
            else:
                # Includes MERGE_HEAD, FETCH_HEAD, CHERRY_PICK_HEAD,
                # bisect/rebase/sequencer state, and future Git metadata.
                raise IncompleteEvidence("worktree-local-state")
        if original is not None:
            oid = original.strip()
            if not _OID.fullmatch(oid) or len(oid) != len(head) or not oid.strip(b"0"):
                raise IncompleteEvidence("worktree-local-state")
        return original
    except OSError as exc:
        raise IncompleteEvidence("worktree-state-unavailable") from exc


def inspect(tree: Worktree) -> tuple[int, tuple[str, ...], tuple[str, ...]]:
    path = tree.path
    if tree.primary:
        raise IncompleteEvidence("primary-worktree")
    if tree.locked or tree.prunable:
        raise IncompleteEvidence("locked" if tree.locked else "prunable")
    registration = _identity(tree)
    if git(path, "rev-parse", "--is-shallow-repository").strip() != b"false":
        raise IncompleteEvidence("shallow-history")
    if git(path, "rev-parse", "--show-ref-format").strip() != b"files":
        raise IncompleteEvidence("unsupported-reflog-format")
    if _path(path, "info/grafts").exists():
        raise IncompleteEvidence("grafted-history")
    # Promisor bundles can hide missing history. Never fetch to prove disposition.
    objects = _path(path, "objects")
    if any((objects / "pack").glob("*.promisor")):
        raise IncompleteEvidence("partial-history")
    if git(path, "rev-parse", "HEAD").strip().decode() != tree.head:
        raise IncompleteEvidence("head-changed")
    original = _local_state(path, tree.head)
    reasons: tuple[str, ...] = ()
    status_args = (
        "status",
        "--porcelain=v1",
        "-z",
        "--untracked-files=all",
        "--ignored=matching",
        "--ignore-submodules=none",
    )
    if git(path, *status_args):
        reasons = ("dirty",)
    # Skip-worktree and assume-unchanged flags can hide modified files.
    index = git(path, "ls-files", "-v", "--stage", "-z").split(b"\0")
    if any(entry[:1] == b"S" or entry[:1].islower() for entry in index):
        reasons = (*reasons, "hidden-index-entries")
    # Superproject status can miss ignored files and private history inside a submodule.
    # Match the gitlink mode in the tagged index record, never in the path.
    if any(entry[2:9] == b"160000 " for entry in index):
        reasons = (*reasons, "submodule-history-unverified")
    # Include BOTH old and new endpoints, not merely current HEAD or reflog show.
    log = _path(path, "logs/HEAD")
    try:
        snapshot = log.read_bytes()
        lines = snapshot.splitlines()
    except OSError as exc:
        raise IncompleteEvidence("missing-reflog") from exc
    if not lines or not snapshot.endswith(b"\n"):
        raise IncompleteEvidence("incomplete-reflog")
    commits = {tree.head}
    if original is not None:
        commits.add(original.strip().decode())
    latest = 0
    final_head = ""
    for line in lines:
        match = _LOG.fullmatch(line)
        if match is None:
            raise IncompleteEvidence("invalid-reflog")
        old, new, stamp = match.groups()
        for oid in (old, new):
            if not _OID.fullmatch(oid) or len(oid) != len(tree.head):
                raise IncompleteEvidence("invalid-reflog")
            if oid.strip(b"0"):
                commits.add(oid.decode())
        # Out-of-order timestamps must not shorten the grace period.
        latest = max(latest, int(stamp))
        final_head = new.decode()
    if final_head != tree.head:
        raise IncompleteEvidence("head-changed")
    # Only persistent local branches are proof, not cached remote/PR refs or
    # patch equivalence. A branch can later be deleted: this is advisory.
    unprotected = tuple(
        commit
        for commit in sorted(commits)
        if not git(
            path, "for-each-ref", "--format=%(refname)", "--contains", commit, "refs/heads/"
        ).strip()
    )
    try:
        unchanged = log.read_bytes() == snapshot
    except OSError as exc:
        raise IncompleteEvidence("missing-reflog") from exc
    if not unchanged or git(path, "rev-parse", "HEAD").strip().decode() != tree.head:
        raise IncompleteEvidence("head-changed")
    if _local_state(path, tree.head) != original:
        raise IncompleteEvidence("worktree-local-state-changed")
    if git(path, *status_args) and "dirty" not in reasons:
        reasons = (*reasons, "dirty")
    if _identity(tree) != registration:
        raise IncompleteEvidence("worktree-identity-mismatch")
    return latest, unprotected, reasons
