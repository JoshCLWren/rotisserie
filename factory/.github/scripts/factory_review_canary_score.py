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
        if not self.name or not findings.HEAD_RE.fullmatch(self.head) or not self.files:
            raise ValueError("fixture must name synthetic head and actual diff files")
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
