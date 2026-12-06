"""Vendor-neutral Entry capacity regression coverage for the dispatcher."""
from __future__ import annotations

import importlib.util
import sys
import types
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
CONTROLLER_PATH = REPO_ROOT / ".github/scripts/factory-work-controller.py"


@pytest.fixture(scope="module")
def controller() -> types.ModuleType:
    """Load the factory work controller once for this regression module."""
    spec = importlib.util.spec_from_file_location(
        "factory_work_controller_entry_capacity", CONTROLLER_PATH
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _idle(controller: types.ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        controller,
        "active_fixed_workers",
        lambda: controller.ActiveWorkerResult(set(), set()),
    )
    monkeypatch.setattr(controller, "owned_targets", lambda: [])


def test_operator_entry_cap_drives_flag_off_capacity(
    controller: types.ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With OmniRoute off, the operator setting is the dispatch capacity gate."""
    monkeypatch.delenv("FACTORY_OMNIROUTE_ENABLED", raising=False)
    monkeypatch.delenv("FACTORY_REPO_VARS", raising=False)
    monkeypatch.setenv("FACTORY_ENTRY_CAP", "7")
    _idle(controller, monkeypatch)

    assert controller.entry_capacity() == {
        "enabled": 0,
        "in_flight": 0,
        "cap": 7,
        "remaining": 7,
    }
    assert controller.entry_has_capacity() is True


def test_dispatch_log_reports_vendor_neutral_entry_capacity() -> None:
    """The dispatch log shows the effective cap without an OmniRoute label."""
    workflow = (
        REPO_ROOT.parent / ".github/workflows/fixed-model-factory-dispatch.yml"
    ).read_text(encoding="utf-8")
    assert 'echo "Entry capacity: ${capacity}"' in workflow
    assert "OmniRoute free-entry capacity" not in workflow


def test_enabled_omniroute_keeps_its_own_free_pool_cap(
    controller: types.ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Explicitly enabled OmniRoute behavior stays unchanged."""
    monkeypatch.setenv("FACTORY_OMNIROUTE_ENABLED", "on")
    monkeypatch.delenv("FACTORY_OMNIROUTE_FREE_ENTRY_CAP", raising=False)
    monkeypatch.delenv("FACTORY_REPO_VARS", raising=False)
    monkeypatch.setenv("FACTORY_ENTRY_CAP", "99")
    _idle(controller, monkeypatch)

    assert controller.entry_capacity() == {
        "enabled": 1,
        "in_flight": 0,
        "cap": 3,
        "remaining": 3,
    }
