"""Checkpoint ref pagination is proven before any publication."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "checkpoint_handoff_pagination", ROOT / ".github/scripts/factory_checkpoint_handoff.py",
)
assert SPEC and SPEC.loader
handoff = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(handoff)
REPO = "acme/widgets"


@pytest.mark.parametrize(
    "connection",
    [
        {"nodes": []},  # missing pageInfo
        {"nodes": [], "pageInfo": {"hasNextPage": "yes"}},  # non-boolean marker
        {"nodes": [], "pageInfo": {"hasNextPage": True}},  # true without cursor
        {"nodes": [42], "pageInfo": {"hasNextPage": False}},  # non-object node
    ],
)
def test_checkpoint_unproven_page_never_reads_as_complete(
    monkeypatch: pytest.MonkeyPatch, connection: dict
) -> None:
    monkeypatch.setattr(
        handoff, "api", lambda *_args, **_kwargs: {"data": {"repository": {"refs": connection}}}
    )
    with pytest.raises(RuntimeError, match="checkpoint refs"):
        handoff.checkpoint_refs(REPO)
