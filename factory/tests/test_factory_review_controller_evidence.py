"""Review evidence excerpt formatting is independent of any repository action."""

from __future__ import annotations

import importlib
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / ".github/scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))
evidence = importlib.import_module("factory_review_line_gate")

MARKER = "# example-factory-authoritative-diff-evidence"


def test_redaction_preserves_actionable_prose_and_removes_assignments() -> None:
    log = (
        "Reject: guard is missing.\nFAKE_API_KEY=dummy-assignment\n"
        "Authorization: Bearer fake-bearer"
    )
    result = evidence.redact_review_text(log)
    assert "Reject: guard is missing." in result
    assert "dummy-assignment" not in result
    assert "fake-bearer" not in result
    assert result.count("[REDACTED]") == 2


@pytest.mark.parametrize("command", ["gh pr diff 7", "gh api repos/acme/widgets/pulls/7/files"])
def test_excerpt_keeps_semantics_and_only_supported_inspection_receipt(command: str) -> None:
    log = (
        "A real finding.\n" + MARKER + "\n" + command + "\ndiff --git a/x b/x\n" + "source\n" * 9000
    )
    result = evidence.semantic_review_excerpt(log, marker_text=MARKER)
    assert result == "A real finding.\n\n" + MARKER + "\n" + command


def test_unsupported_inspection_not_synthesized_as_proof() -> None:
    log = "A real finding.\n" + MARKER + "\nnot an inspection command\n"
    assert evidence.semantic_review_excerpt(log, marker_text=MARKER) == "A real finding.\n"


def test_legacy_diff_body_is_not_semantic_evidence_and_tail_is_bounded() -> None:
    assert (
        evidence.semantic_review_excerpt(
            "finding\ndiff --git a/x b/x\n" + "source\n" * 9000, marker_text=MARKER
        )
        == "finding\n"
    )
    result = evidence.semantic_review_excerpt("x" * 8000, marker_text=MARKER)
    assert result == "x" * 7000
