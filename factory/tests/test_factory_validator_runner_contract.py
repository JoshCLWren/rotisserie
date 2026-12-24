"""Regression tests for the free-model factory validator's runner contract."""

from __future__ import annotations

import runpy
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

VALIDATOR = Path(".github/scripts/validate-free-model-factories.py")
REMOVED_RUNNER_TEXT = "starves restored free-code lanes"


def test_validator_no_longer_requires_removed_runner_text() -> None:
    """Guard #4483: the workflow dropped this wording, so the validator must not assert it."""
    assert REMOVED_RUNNER_TEXT not in VALIDATOR.read_text(encoding="utf-8")


def test_validator_accepts_the_current_runner_and_factory_sources() -> None:
    """Run the real validator so stale runner text fails PR CI, not only the schedule."""
    completed = subprocess.run(
        [sys.executable, str(VALIDATOR)],
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr


@pytest.mark.parametrize(
    "forbidden",
    ["[0-9]{0,2}", "Require Vercel model to remain zero-price"],
)
def test_validator_catches_forbidden_text_only_in_selector_script(
    tmp_path: Path, forbidden: str
) -> None:
    """Negative runner asserts scan the extracted selector script, not just YAML."""
    factory = Path(__file__).resolve().parents[1]
    root = tmp_path / "repo"
    shutil.copytree(factory / ".github", root / "factory" / ".github")
    shutil.copytree(factory.parent / ".github" / "workflows", root / ".github" / "workflows")
    script = root / "factory" / ".github" / "scripts" / "free-model-factory-select-candidate.sh"
    script.write_text(script.read_text(encoding="utf-8") + f"\n# {forbidden}\n", encoding="utf-8")
    completed = subprocess.run(
        [sys.executable, str(root / "factory" / ".github" / "scripts" / VALIDATOR.name)],
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
    assert completed.returncode != 0, completed.stdout + completed.stderr
    assert "AssertionError" in completed.stderr


@pytest.mark.parametrize(
    ("filename", "marker", "replacement", "failure"),
    [
        (
            "fixed-model-factory-dispatch.yml",
            "run: bash .github/scripts/factory-dispatch-roster-pass.sh",
            "run: true",
            "dispatcher does not invoke roster script",
        ),
        (
            "fixed-model-factory-dispatch.yml",
            "run: bash .github/scripts/factory-dispatch-roster-pass.sh",
            "# run: bash .github/scripts/factory-dispatch-roster-pass.sh",
            "dispatcher does not invoke roster script",
        ),
        (
            "fixed-model-factory-dispatch.yml",
            "run: bash .github/scripts/factory-dispatch-roster-pass.sh",
            "run: true\n      - name: Wrong step\n"
            "        run: bash .github/scripts/factory-dispatch-roster-pass.sh",
            "dispatcher does not invoke roster script",
        ),
        (
            "factory-dispatch-roster-pass.sh",
            "slots='.github/scripts/factory_worker_slots.py'",
            "",
            "dispatcher lacks slot registry declaration",
        ),
    ],
)
def test_validator_checks_actual_roster_invocation_and_body(
    monkeypatch: pytest.MonkeyPatch, filename: str, marker: str, replacement: str, failure: str
) -> None:
    """The validator rejects a disconnected or changed roster script."""
    read_text = Path.read_text

    def without_marker(path: Path, *args, **kwargs) -> str:
        text = read_text(path, *args, **kwargs)
        if path.name == filename:
            assert marker in text
            return text.replace(marker, replacement)
        return text

    monkeypatch.setattr(Path, "read_text", without_marker)
    with pytest.raises(AssertionError, match=failure):
        runpy.run_path(str(VALIDATOR), run_name="__main__")


@pytest.mark.parametrize("missing", ["invoke", "resolve"])
def test_validator_requires_actual_prepare_resolution(tmp_path: Path, missing: str) -> None:
    """The counted third resolution must remain in the script the workflow invokes."""
    factory = Path(__file__).resolve().parents[1]
    root = tmp_path / "repo"
    shutil.copytree(factory / ".github", root / "factory" / ".github")
    shutil.copytree(factory.parent / ".github" / "workflows", root / ".github" / "workflows")
    if missing == "invoke":
        path = root / ".github/workflows/free-model-factory-run.yml"
        text = path.read_text(encoding="utf-8")
        old = "run: bash .github/scripts/free-model-factory-validate-assignment.sh"
        assert old in text
        path.write_text(text.replace(old, "run: true"), encoding="utf-8")
    else:
        path = root / "factory/.github/scripts/free-model-factory-validate-assignment.sh"
        text = path.read_text(encoding="utf-8")
        old = 'factory_worker_slots.py resolve --worker "$FACTORY_WORKER"'
        assert old in text
        path.write_text(text.replace(old, "removed-fixture"), encoding="utf-8")
    completed = subprocess.run(
        [sys.executable, str(root / "factory" / VALIDATOR)], capture_output=True,
        text=True, check=False, timeout=120,
    )
    assert completed.returncode != 0, completed.stdout
    assert "AssertionError" in completed.stderr
