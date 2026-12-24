"""Offline quality measurement using the production structured-review validator.

The caller supplies synthetic fixtures and the executed model identity from a
trusted execution receipt, not a claim made in the review text. This module
does not run a model, authenticate that receipt, change reviewer health, post a
review, or authorize a merge.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

import factory_review_findings as findings

# Fixture patches use the per-file unified hunk format returned by GitHub.
# The production validator deliberately accepts partial GitHub evidence. A
# controlled canary must instead prove all of its fixture's hunk bodies.
_HUNK = re.compile(r"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(?: .*)?")
_NO_NEWLINE = r"\ No newline at end of file"


def _complete_patch(patch: str) -> bool:
    """Require actual additions/deletions and exact old/new hunk body counts."""
    lines = patch.splitlines()
    i = 0
    previous_old = previous_new = 0
    while i < len(lines):
        header = _HUNK.fullmatch(lines[i])
        if header is None:
            return False
        old_start, new_start = int(header[1]), int(header[3])
        old_count, new_count = int(header[2] or "1"), int(header[4] or "1")
        if (
            old_start < previous_old
            or new_start < previous_new
            or (old_count and not old_start)
            or (new_count and not new_start)
        ):
            return False
        previous_old = old_start + old_count
        previous_new = new_start + new_count
        i += 1
        old = new = 0
        changed = False
        follows_body = False
        while i < len(lines) and not lines[i].startswith("@@"):
            line = lines[i]
            i += 1
            if line == _NO_NEWLINE and follows_body:
                follows_body = False
                continue
            if not line or line[0] not in " +-":
                return False
            follows_body = True
            old += line[0] in " -"
            new += line[0] in " +"
            changed |= line[0] in "+-"
            if old > old_count or new > new_count:
                return False
        if not changed or (old, new) != (old_count, new_count):
            return False
    return bool(lines)


def _validate_files(files: tuple[Mapping[str, Any], ...]) -> None:
    seen: set[str] = set()
    for item in files:
        if not isinstance(item, Mapping):
            raise ValueError("synthetic diff file must be a mapping")
        path, patch = item.get("filename"), item.get("patch")
        if (
            not isinstance(path, str)
            or not path.strip()
            or path in seen
            or not isinstance(patch, str)
            or not _complete_patch(patch)
        ):
            raise ValueError("synthetic diff must contain unique file names and complete patches")
        seen.add(path)


@dataclass(frozen=True)
class Seed:
    key: str
    path: str
    line: int
    rationale: str

    def matches(self, item: findings.Finding) -> bool:
        return (
            item.severity == findings.BLOCKING
            and item.path == self.path
            and item.first <= self.line <= item.line
            and re.search(self.rationale, item.body, re.IGNORECASE) is not None
        )


@dataclass(frozen=True)
class Fixture:
    name: str
    head: str
    files: tuple[Mapping[str, Any], ...]
    seeds: tuple[Seed, ...] = ()

    def __post_init__(self) -> None:
        self.validate()

    def validate(self) -> None:
        if not self.name or not findings.HEAD_RE.fullmatch(self.head) or not self.files:
            raise ValueError("fixture must name synthetic head and actual diff files")
        _validate_files(self.files)
        index = findings.diff_index(self.files)
        keys = set()
        for seed in self.seeds:
            if not seed.key or seed.key in keys:
                raise ValueError("seed keys must be nonempty and unique")
            keys.add(seed.key)
            if not seed.rationale or not any(
                seed.line in span for span in index.get(seed.path, ())
            ):
                raise ValueError("seed must describe a defect on the synthetic head diff")
            re.compile(seed.rationale)


@dataclass(frozen=True)
class Score:
    fixture: str
    head: str
    model: str
    status: str  # measured | inconclusive
    verdict: str
    hit_seeds: tuple[str, ...] = ()
    missed_seeds: tuple[str, ...] = ()
    false_rejection: bool = False
    unmatched_blocking: int = 0
    detail: str = ""


def _match_seeds(seeds: tuple[Seed, ...], blocking: tuple[findings.Finding, ...]) -> dict[int, int]:
    """Maximum one-to-one seed matching; a single vague finding cannot count twice."""
    assigned: dict[int, int] = {}

    def augment(seed_index: int, visited: set[int]) -> bool:
        for i, item in enumerate(blocking):
            if i in visited or not seeds[seed_index].matches(item):
                continue
            visited.add(i)
            if i not in assigned or augment(assigned[i], visited):
                assigned[i] = seed_index
                return True
        return False

    for i in range(len(seeds)):
        augment(i, set())
    return assigned


def score(
    fixture: Fixture, review_log: str, *, attested_model: str, execution_succeeded: bool
) -> Score:
    """Measure review quality, separate from availability and review authorization.

    Failed execution or invalid evidence is inconclusive, not a clean-case
    rejection or a defect miss. Preserve the exact attested model spelling;
    no static IDs or speculative model-family grouping.
    """
    identity = attested_model.strip()
    values = (fixture.name, fixture.head, identity)
    if not identity or not execution_succeeded:
        return Score(
            *values,
            "inconclusive",
            findings.FAILED,
            detail="model identity or successfully executed review receipt unavailable",
        )
    try:
        # A frozen fixture can still contain mutable file mappings supplied by
        # its caller. Invalid evidence is never measured as reviewer error.
        fixture.validate()
    except ValueError as exc:
        return Score(*values, "inconclusive", findings.FAILED, detail=str(exc))
    record, error = findings.parse_record(review_log, head=fixture.head)
    review = findings.validate(record, error, fixture.files)
    verdict = findings.decide(review)
    if verdict == findings.FAILED:
        return Score(
            *values,
            "inconclusive",
            verdict,
            detail=review.error or "invalid blocking finding evidence",
        )
    matched = _match_seeds(fixture.seeds, review.blocking)
    seed_indices = set(matched.values())
    return Score(
        *values,
        "measured",
        verdict,
        hit_seeds=tuple(seed.key for i, seed in enumerate(fixture.seeds) if i in seed_indices),
        missed_seeds=tuple(
            seed.key for i, seed in enumerate(fixture.seeds) if i not in seed_indices
        ),
        false_rejection=not fixture.seeds and verdict in (findings.REPAIR, findings.REJECT),
        unmatched_blocking=len(review.blocking) - len(matched) + len(review.blockers),
    )
