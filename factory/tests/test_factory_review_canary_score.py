"""Synthetic patches only. The fixtures never enter a live review authorization path."""

from __future__ import annotations

import importlib
import json
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / ".github/scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))
canary = importlib.import_module("factory_review_canary_score")

DEFECTIVE = canary.Fixture(
    "divide-zero",
    "a" * 40,
    (
        {
            "filename": "src/average.py",
            "patch": "@@ -1,3 +1,2 @@\n def average(values):\n-    if not values: return 0\n"
            "     return sum(values) / len(values)\n",
        },
    ),
    (canary.Seed("empty-input", "src/average.py", 2, r"empty|zero"),),
)
CLEAN = canary.Fixture(
    "guarded-average",
    "b" * 40,
    (
        {
            "filename": "src/average.py",
            "patch": "@@ -1,2 +1,3 @@\n def average(values):\n+    if not values: return 0\n"
            "     return sum(values) / len(values)\n",
        },
    ),
)


def log(head: str, *items: dict[str, object]) -> str:
    return "FACTORY_REVIEW_FINDINGS_V1=" + json.dumps({"head": head, "findings": items})


def finding(body: str, *, line: int = 2, severity: str = "blocking") -> dict[str, object]:
    return {"path": "src/average.py", "line": line, "severity": severity, "body": body}


def measure(fixture: object, text: str, *, model: str = "provider/model-a", ok: bool = True):
    return canary.score(fixture, text, attested_model=model, execution_succeeded=ok)


def test_real_findings_validator_measures_seed_miss_and_hit() -> None:
    missed = measure(DEFECTIVE, log(DEFECTIVE.head))
    assert missed.status == "measured"
    assert missed.verdict == "approve" and missed.missed_seeds == ("empty-input",)
    detected = measure(
        DEFECTIVE, log(DEFECTIVE.head, finding("Empty input divides by zero; guard it."))
    )
    assert detected.verdict == "repair"
    assert detected.hit_seeds == ("empty-input",) and not detected.missed_seeds
    advisory = measure(
        DEFECTIVE,
        log(DEFECTIVE.head, finding("Empty input divides by zero.", severity="non-blocking")),
    )
    assert advisory.missed_seeds == ("empty-input",)
    off_target = measure(
        DEFECTIVE, log(DEFECTIVE.head, finding("Empty input divides by zero.", line=90))
    )
    assert not off_target.hit_seeds


def test_clean_fixture_false_rejection_not_conflated_with_availability() -> None:
    clean = measure(CLEAN, log(CLEAN.head), model="model-b")
    assert clean.status == "measured" and not clean.false_rejection
    false = measure(CLEAN, log(CLEAN.head, finding("Invented issue.")), model="model-b")
    assert false.false_rejection and false.unmatched_blocking == 1
    assert false.model == "model-b"
    for result in (
        measure(CLEAN, "", ok=False),
        measure(CLEAN, "not a finding record"),
        measure(CLEAN, log(DEFECTIVE.head)),
        measure(CLEAN, log(CLEAN.head), model=""),
    ):
        assert result.status == "inconclusive" and not result.false_rejection
        assert not result.missed_seeds


def test_matching_requires_one_review_finding_per_seed() -> None:
    first = DEFECTIVE.seeds[0]
    overlap = canary.Fixture(
        "two-seeds",
        DEFECTIVE.head,
        DEFECTIVE.files,
        (
            first,
            canary.Seed("other", first.path, first.line, "zero"),
        ),
    )
    result = measure(overlap, log(overlap.head, finding("Empty input divides by zero.")))
    assert len(result.hit_seeds) == len(result.missed_seeds) == 1


def test_invalid_fixture_is_refused() -> None:
    with pytest.raises(ValueError, match="synthetic head diff"):
        canary.Fixture(
            "invalid",
            DEFECTIVE.head,
            DEFECTIVE.files,
            (canary.Seed("wrong-line", "src/average.py", 900, "zero"),),
        )


@pytest.mark.parametrize(
    "file",
    [
        {"filename": "src/average.py"},
        {"filename": "src/average.py", "patch": ""},
        {"filename": "src/average.py", "patch": "not a diff"},
        {"filename": "src/average.py", "patch": "@@ -1,2 +1,2 @@\n-old\n+new\n"},
        {"filename": "src/average.py", "patch": "@@ -1 +1 @@\n context\n"},
        {"filename": "src/average.py", "patch": "@@ -1 +0,0 @@\n+wrong\n"},
        {"filename": "", "patch": "@@ -1 +1 @@\n-old\n+new\n"},
    ],
)
def test_clean_malformed_fixture_cannot_measure_reviewer_quality(file: dict[str, object]) -> None:
    with pytest.raises(ValueError, match="synthetic diff"):
        canary.Fixture("bad-clean", CLEAN.head, (file,))


def test_duplicate_file_inventory_cannot_shadow_valid_patch() -> None:
    with pytest.raises(ValueError, match="synthetic diff"):
        canary.Fixture("duplicate", CLEAN.head, CLEAN.files + CLEAN.files)


def test_valid_deletion_only_fixture_is_not_a_missing_patch() -> None:
    deleted = canary.Fixture(
        "deleted",
        CLEAN.head,
        ({"filename": "src/old.py", "patch": "@@ -1 +0,0 @@\n-old code\n"},),
    )
    result = measure(deleted, log(deleted.head))
    assert result.status == "measured" and result.verdict == "approve"
    assert not result.false_rejection


def test_mutated_clean_fixture_evidence_is_inconclusive_not_reviewer_fault() -> None:
    file = dict(CLEAN.files[0])
    fixture = canary.Fixture("clean-mutable", CLEAN.head, (file,))
    del file["patch"]
    result = measure(fixture, log(fixture.head, finding("Invented issue.")))
    assert result.status == "inconclusive" and result.verdict == "failed"
    assert not result.false_rejection and result.unmatched_blocking == 0
    assert "synthetic diff" in result.detail


def test_multi_hunk_patch_with_no_newline_marker_uses_canonical_anchors() -> None:
    patch = (
        "@@ -1 +1 @@ first\n-old\n+new\n"
        "@@ -10 +10 @@ last\n-old tail\n\\ No newline at end of file\n"
        "+new tail\n\\ No newline at end of file\n"
    )
    fixture = canary.Fixture(
        "two-complete-hunks",
        CLEAN.head,
        ({"filename": "src/average.py", "patch": patch},),
    )
    result = measure(fixture, log(fixture.head, finding("Invented issue.", line=10)))
    assert result.status == "measured" and result.verdict == "repair"
    assert result.false_rejection and result.unmatched_blocking == 1
