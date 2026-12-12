"""``baste approve`` posts the outside-approval comment the merge gate accepts."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_factory_console import FakeGitHub, GitHub, invoke  # type: ignore[import-not-found]

HEAD = "a" * 40
MODEL = "opencode-go/subq-savant-1.4-free"


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> FakeGitHub:
    gh = FakeGitHub()
    monkeypatch.setattr(
        GitHub,
        "_run",
        lambda self, args, stdin=None, allow_exit_one=False: gh(self, args, stdin=stdin),
    )
    gh.routes[r"pulls/41$"] = {"head": {"sha": HEAD}}
    return gh


def test_approve_dry_run_prints_the_exact_comment(fake: FakeGitHub) -> None:
    code, out = invoke(["approve", "pr:41", "--model", MODEL, "--dry-run"])
    assert code == 0
    assert HEAD in out
    assert f"Model: {MODEL}" in out
    assert out.rstrip().endswith("Verdict: approve")
    assert not any(call[:2] == ["pr", "comment"] for call in fake.calls)


def test_approve_posts_one_comment_with_head_model_and_verdict(fake: FakeGitHub) -> None:
    code, out = invoke(["approve", "pr:41", "--model", MODEL, "--note", "Data-only contract met."])
    assert code == 0
    assert "Posted an outside approval on PR #41" in out
    call = next(call for call in fake.calls if call[:2] == ["pr", "comment"])
    body = call[call.index("--body") + 1]
    assert HEAD in body
    assert f"Model: {MODEL}" in body
    assert body.rstrip().endswith("Verdict: approve")
    assert "Data-only contract met." in body
    assert sum(1 for c in fake.calls if c[:2] == ["pr", "comment"]) == 1
