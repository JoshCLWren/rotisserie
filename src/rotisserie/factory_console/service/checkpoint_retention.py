"""Plan retirement only for checkpoints in the factory writer's namespace."""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass

PREFIX = "factory/work-checkpoints/"
CHECKPOINT = re.compile(
    re.escape(PREFIX) + r"issue-(?P<pr>unknown-pr-)?(?P<job>[1-9][0-9]*)/"
    r"[a-z0-9][a-z0-9-]{0,79}/(?P<run>[1-9][0-9]*)"
)
SHA = re.compile(r"[a-f0-9]{40}")


@dataclass(frozen=True)
class Candidate:
    name: str
    sha: str


@dataclass(frozen=True)
class Plan:
    reasons: dict[str, int]
    candidates: tuple[Candidate, ...]


def plan(
    branches: Mapping[str, str],
    open_heads: Collection[str],
    job_state: Callable[[str, int], str],
    run_state: Callable[[int], str],
) -> Plan:
    """Every read completes before callers are allowed to act on any result."""
    reasons: Counter[str] = Counter()
    candidates = []
    for name, sha in sorted(branches.items()):
        if not name.startswith(PREFIX):
            continue
        match = CHECKPOINT.fullmatch(name)
        if not SHA.fullmatch(sha):
            raise ValueError("Incomplete GitHub branch object")
        if match is None:
            reason = "unmatched"
        elif name in open_heads:
            reason = "open-pr-head"
        else:
            state = job_state("pulls" if match["pr"] else "issues", int(match["job"]))
            if state == "open":
                reason = "open-job"
            elif state != "closed":
                raise ValueError("Incomplete GitHub job state")
            else:
                run = run_state(int(match["run"]))
                if run == "completed":
                    reason = "closed-job"
                    candidates.append(Candidate(name, sha))
                elif run == "not-a-trusted-worker-run":
                    reason = "untrusted-run"
                else:
                    reason = "run-not-completed"
        reasons[reason] += 1
    return Plan(dict(reasons), tuple(candidates))
