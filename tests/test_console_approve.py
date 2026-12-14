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


DIFF = (
    "diff --git a/app.py b/app.py\n--- a/app.py\n+++ b/app.py\n@@ -1,2 +1,2 @@\n"
    " keep = 1\n-old = 2\n+new = 3\n"
)


def _body(fake: FakeGitHub) -> str:
    call = next(call for call in fake.calls if call[:2] == ["pr", "comment"])
    return str(call[call.index("--body") + 1])


def test_approve_binds_the_patch_so_a_rebase_can_carry_it(
    fake: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    from rotisserie.factory_console import runtime

    gate = runtime.module("factory_outside_approval")
    monkeypatch.setattr(GitHub, "diff", lambda self, number: DIFF)
    code, _ = invoke(["approve", "pr:41", "--model", MODEL])
    assert code == 0
    body = _body(fake)
    assert gate.patch_of(body) == gate.patch_identity(DIFF)
    assert body.rstrip().endswith("Verdict: approve")


def test_approve_binds_no_patch_when_the_diff_is_unreadable(fake: FakeGitHub) -> None:
    from rotisserie.factory_console import runtime

    code, _ = invoke(["approve", "pr:41", "--model", MODEL])
    assert code == 0
    assert runtime.module("factory_outside_approval").patch_of(_body(fake)) is None


def test_approve_binds_no_patch_when_the_head_moved_during_the_read(
    fake: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    from rotisserie.factory_console import runtime

    heads = iter([HEAD, "b" * 40])
    fake.routes[r"pulls/41$"] = lambda: {"head": {"sha": next(heads)}}
    monkeypatch.setattr(GitHub, "diff", lambda self, number: DIFF)
    code, _ = invoke(["approve", "pr:41", "--model", MODEL])
    assert code == 0
    assert runtime.module("factory_outside_approval").patch_of(_body(fake)) is None
