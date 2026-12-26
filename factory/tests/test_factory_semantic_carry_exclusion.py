"""The carry grant and its contributor exclusion come from one strict read (#520)."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import factory_semantic_carry as carry
import pytest
from pytest import MonkeyPatch

pytestmark = pytest.mark.usefixtures("passthrough_line_review")

_SPEC = importlib.util.spec_from_file_location(
    "semantic_carry_exclusion_fixtures",
    Path(__file__).with_name("test_factory_semantic_carry.py"),
)
assert _SPEC is not None and _SPEC.loader is not None
base = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(base)

SCRIPTS = Path(__file__).resolve().parents[1] / ".github" / "scripts"
sys.path.insert(0, str(SCRIPTS))

@pytest.fixture(autouse=True)
def _readable_review_history(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fake GitHub here serves no review history; read it as complete and undecided."""
    import factory_review_history

    monkeypatch.setattr(factory_review_history, "review_state_snapshot", lambda *_a: (True, None))


def load_controller() -> ModuleType:
    path = SCRIPTS / "factory-review-controller.py"
    spec = importlib.util.spec_from_file_location("factory_review_controller_exclusion", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run(
    monkeypatch: MonkeyPatch, *, strict_rows: list[dict[str, Any]]
) -> tuple[dict[str, Any], list[tuple[object, ...]]]:
    controller = load_controller()
    api = base.FakeAPI()
    approval_marker = base.marker(base.OLD, reviewer="82", producer="10")
    monkeypatch.setattr(
        controller,
        "pr_json",
        lambda _pr: {
            "state": "OPEN",
            "headRefOid": base.NEW,
            "headRefName": "factory/10-123-fix",
            "body": "Worker: opencode-free-model-factory-10",
            "labels": [
                {"name": "factory"},
                {"name": "factory:unowned"},
                {"name": "factory:ci"},
            ],
        },
    )
    monkeypatch.setattr(
        controller, "required_checks_gate", lambda _pr: {"decision": "pass", "reason": "green"}
    )
    # The lenient controller read lost the page that carries the exclusion.
    monkeypatch.setattr(controller, "review_comment_bodies", lambda _pr: [approval_marker])
    monkeypatch.setattr(controller, "model_comment_bodies", lambda _pr: [])
    monkeypatch.setattr(controller, "head_has_cross_model_review", lambda *_a, **_kw: True)
    monkeypatch.setattr(controller, "formal_head_approval", lambda *_a: True)
    monkeypatch.setattr(
        controller,
        "mechanical_merge_gate",
        lambda _pr, _head: {"decision": "pass", "reason": "green"},
    )

    def fetch(path: str) -> object:
        if path.startswith("pulls/"):
            return {
                "state": "open",
                "draft": False,
                "head": {"sha": base.NEW},
                "base": {"ref": "main"},
            }
        if path.startswith("issues/"):
            return strict_rows
        return api.fetch(path)

    monkeypatch.setattr(carry, "_gh_fetch", lambda _repo: fetch)
    monkeypatch.setattr(carry, "_gh_diff_fetch", lambda _repo: api.diff_fetch)
    writes: list[tuple[object, ...]] = []
    monkeypatch.setattr(controller, "set_review_approval_visibility", lambda *_a: None)
    monkeypatch.setattr(controller, "replace_factory_labels", lambda *args: writes.append(args))
    return controller.reconcile_ci_pr(base.PR), writes


def _trusted(body: str) -> dict[str, Any]:
    return {"user": {"login": "github-actions[bot]"}, "author_association": "NONE", "body": body}


def test_exclusion_uses_the_strict_history_that_granted_the_carry(
    monkeypatch: MonkeyPatch,
) -> None:
    controller = load_controller()
    contributor = controller.head_contributor_marker(
        pr=base.PR, head=base.NEW, worker="82", epoch=1
    )
    rows = [_trusted(contributor), _trusted(base.marker(base.OLD, reviewer="82", producer="10"))]
    result, writes = _run(monkeypatch, strict_rows=rows)
    assert result["status"] == "review"
    assert writes == [(base.PR, "factory:unowned", "factory:review")]


def test_a_strict_history_without_the_contributor_still_promotes(
    monkeypatch: MonkeyPatch,
) -> None:
    rows = [_trusted(base.marker(base.OLD, reviewer="82", producer="10"))]
    result, writes = _run(monkeypatch, strict_rows=rows)
    assert result["status"] == "ready"
    assert writes == [(base.PR, "factory:unowned", "factory:ready")]
