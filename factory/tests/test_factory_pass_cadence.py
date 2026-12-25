"""Expensive dispatcher passes are spaced by a store cursor."""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / ".github/scripts"))

import factory_turso_cursors as cursors

WORKFLOW = (
    Path(__file__).resolve().parents[2] / ".github/workflows/fixed-model-factory-dispatch.yml"
)


def test_due_follows_the_cursor(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cursors, "claim_interval", lambda *_: False)
    assert cursors.due("o/r", "name", 60) is False


def test_due_skips_the_pass_when_the_store_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(*_: object) -> bool:
        raise RuntimeError("store down")

    monkeypatch.setattr(cursors, "claim_interval", broken)
    assert cursors.due("o/r", "name", 60) is False


@pytest.mark.parametrize("ident", ["review_due", "self_heal_due"])
def test_each_gate_is_checked_before_the_step_that_reads_it(ident: str) -> None:
    text = WORKFLOW.read_text()
    assert text.index(f"id: {ident}\n") < text.index(f"steps.{ident}.outputs.run == 'true'")
