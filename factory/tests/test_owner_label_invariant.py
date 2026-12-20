"""One-owner invariant across owner-label writers and the contradiction repair.

``factory:claimed`` is a request rather than a durable lease, so ``OWNER_RE``
does not match it. Writers must still treat it as an owner: leaving
``factory:claimed`` beside ``factory:unowned`` makes one item look both held and
takeable. The dispatch controller's contradiction sweep did exactly that for a
live outside claim (run 50680919459, 2026-12-20T22:01:43Z/44Z).
"""

from __future__ import annotations

import importlib.util
import itertools
import sys
from pathlib import Path
from types import ModuleType

SCRIPTS = Path(__file__).resolve().parents[1] / ".github" / "scripts"

# Every owner assertion, including the outside label claim. Stage labels are
# never owners, so each combination must still project to exactly one of these.
OWNER_LABELS = ("factory:claimed", "factory:local", "factory:unowned", "factory:7", "factory:42")
PROJECTED_OWNERS = ("factory:unowned", "factory:claimed", "factory:7")
STAGES = (None, "factory:review", "factory:changes-requested")


def _load(name: str, filename: str) -> ModuleType:
    """Load a factory script by path after making its sibling imports resolve."""
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    existing = sys.modules.get(name)
    if existing is not None:
        return existing
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / filename)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _policy() -> ModuleType:
    return _load("factory_work_policy", "factory_work_policy.py")


def _writer() -> ModuleType:
    _policy()
    return _load("factory_claim_label_write", "factory_claim_label_write.py")


def _controller() -> ModuleType:
    return _load("factory_work_controller_owner_invariant", "factory-work-controller.py")


def _labels(*names: str) -> list[dict[str, str]]:
    return [{"name": name} for name in names]


def test_external_claim_owner_requires_a_non_local_via() -> None:
    """Only an outside route marks factory:claimed as an external owner."""
    policy = _policy()

    assert policy.external_claim_owner(["factory:claimed", "via:duet/claude"]) == "factory:claimed"
    assert policy.external_claim_owner(["factory:claimed", "via:local/llama"]) is None
    assert policy.external_claim_owner(["factory:unowned", "via:duet/claude"]) is None
    assert policy.external_claim_owner(["factory", "factory:7"]) is None


def test_owner_projection_always_leaves_exactly_one_owner() -> None:
    """Every owner-label subset x via x stage projects to the one requested owner."""
    module = _writer()
    owner_re = _policy().OWNER_LABEL_RE

    for size in range(len(OWNER_LABELS) + 1):
        for combo in itertools.combinations(OWNER_LABELS, size):
            for via in ([], ["via:duet/claude"], ["via:local/llama"]):
                for owner in PROJECTED_OWNERS:
                    for stage in STAGES:
                        labels = module.project_owner_stage(
                            ["factory", "bug", *combo, *via], owner, stage
                        )
                        owners = [label for label in labels if owner_re.fullmatch(label)]
                        assert owners == [owner], (combo, via, owner, stage, labels)
                        assert set(via) <= set(labels), (combo, via, owner, stage, labels)
                        assert "bug" in labels


def test_external_claim_with_redundant_unowned_projects_to_one_claim() -> None:
    """The observed both-owner pair is not reproducible after the projection fix."""
    module = _writer()

    labels = module.project_owner_stage(
        ["factory", "factory:claimed", "factory:unowned", "factory:review", "via:duet/claude"],
        "factory:claimed",
        "factory:review",
    )

    assert "factory:claimed" in labels
    assert "factory:unowned" not in labels
    assert "via:duet/claude" in labels
    assert "factory:review" in labels


def test_live_external_claim_is_not_repaired_to_unowned(monkeypatch) -> None:
    """A fresh outside claim is an owner, so the sweep writes nothing."""
    controller = _controller()
    item = {
        "number": 7519,
        "body": "",
        "labels": _labels("factory", "factory:claimed", "via:duet/claude"),
    }
    writes: list[tuple[object, ...]] = []
    monkeypatch.setattr(controller, "replace_factory_labels", lambda *args: writes.append(args))

    assert controller.reconcile_contradictory_labels([item], []) == []
    assert writes == []


def test_external_claim_with_redundant_unowned_repairs_to_the_claim(monkeypatch) -> None:
    """The repair drops the released marker and keeps the live claim."""
    controller = _controller()
    item = {
        "number": 7621,
        "body": "",
        "labels": _labels(
            "factory",
            "factory:claimed",
            "factory:unowned",
            "factory:review",
            "via:duet/claude",
        ),
    }
    writes: list[tuple[object, ...]] = []
    monkeypatch.setattr(controller, "replace_factory_labels", lambda *args: writes.append(args))

    assert controller.reconcile_contradictory_labels([item], []) == [7621]
    assert writes == [(7621, "factory:claimed", "factory:review")]
