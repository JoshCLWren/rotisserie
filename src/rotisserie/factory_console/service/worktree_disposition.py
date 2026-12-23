"""Read-only report data for future operator-controlled worktree listing."""

from pathlib import Path

from rotisserie.adapters.git_worktrees import IncompleteEvidence, detached, inspect
from rotisserie.domain.worktree_disposition import Disposition, classify


def inspect_detached_worktrees(
    repo: Path,
    *,
    now: int,
    grace_seconds: int,
) -> tuple[Disposition, ...]:
    if grace_seconds <= 0:
        raise ValueError("grace period must be positive")
    results = []
    for tree in detached(repo):
        path = str(tree.path)
        try:
            latest, unprotected, reasons = inspect(tree)
        except IncompleteEvidence as exc:
            result = Disposition(path, tree.head, "keep", reasons=(str(exc),))
        else:
            result = classify(
                path=path,
                head=tree.head,
                now=now,
                grace_seconds=grace_seconds,
                last_activity=latest,
                unprotected=unprotected,
                reasons=reasons,
            )
        results.append(result)
    return tuple(results)
