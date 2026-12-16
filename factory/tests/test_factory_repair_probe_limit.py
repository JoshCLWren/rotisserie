"""Per-run bound on red-main repair-preview probes in the merge drain."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = REPO_ROOT / ".github" / "scripts"
SCRIPT = SCRIPTS / "factory_merge_batch.py"


def load_module() -> ModuleType:
    sys.path.insert(0, str(SCRIPTS))
    spec = importlib.util.spec_from_file_location("factory_merge_batch_probe_limit", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


MODULE = load_module()


def test_repair_probe_limit_parsing_defaults_and_clamps() -> None:
    assert MODULE.parse_repair_probe_limit(None) == MODULE.DEFAULT_REPAIR_PROBE_LIMIT
    assert MODULE.parse_repair_probe_limit("") == MODULE.DEFAULT_REPAIR_PROBE_LIMIT
    assert MODULE.parse_repair_probe_limit("bogus") == MODULE.DEFAULT_REPAIR_PROBE_LIMIT
    assert MODULE.parse_repair_probe_limit("2") == 2
    assert MODULE.parse_repair_probe_limit("0") == 1
    assert MODULE.parse_repair_probe_limit("999") == MODULE.MAX_REPAIR_PROBE_LIMIT


def test_cli_parses_repair_probe_limit(capsys: pytest.CaptureFixture[str]) -> None:
    assert MODULE.main(["repair-probe-limit", "--value", "4"]) == 0
    assert json.loads(capsys.readouterr().out) == {"limit": 4}
