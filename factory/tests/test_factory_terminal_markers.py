"""Terminal markers across balanced and unpaired code fences."""

from __future__ import annotations

import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HELPER = ROOT / ".github/scripts/factory-semantic-verdict.sh"


def run_bash(script: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", "-c", f"source {HELPER!s}; {script}"],
        cwd=ROOT,
        text=True,
        capture_output=True,
        check=False,
    )


def marker(tmp_path: Path, text: str) -> tuple[int, str]:
    log = tmp_path / "review.log"
    log.write_text(text)
    result = run_bash(f"factory_terminal_marker {log}")
    return result.returncode, result.stdout.strip()


def conflict(tmp_path: Path, text: str) -> bool:
    log = tmp_path / "review.log"
    log.write_text(text)
    return run_bash(f"factory_review_has_conflicting_terminal_markers {log}").returncode == 0


def test_unpaired_fence_does_not_hide_a_later_marker(tmp_path: Path) -> None:
    assert marker(tmp_path, "diff\n ```\nFACTORY_GATE_READY\n") == (0, "FACTORY_GATE_READY")


def test_pr6313_shape_keeps_the_final_ready(tmp_path: Path) -> None:
    text = (
        "**What I changed**\n"
        "- `scripts/generate_route_burndown.mjs`: compacted the block\n"
        "```\n"
        "\nThe outcome file is written; no commit or push was made.\n\n"
        "FACTORY_GATE_READY\n"
    )
    assert marker(tmp_path, text) == (0, "FACTORY_GATE_READY")


def test_balanced_fence_still_hides_an_example_marker(tmp_path: Path) -> None:
    code, value = marker(
        tmp_path, "Example:\n```\nFACTORY_GATE_READY\n```\nConclusion omitted.\n"
    )
    assert code != 0
    assert value == ""


def test_balanced_fence_then_a_later_bare_marker_wins(tmp_path: Path) -> None:
    text = "Example:\n```\nFACTORY_GATE_READY\n```\nConclusion.\nFACTORY_GATE_BLOCKED\n"
    assert marker(tmp_path, text) == (0, "FACTORY_GATE_BLOCKED")


def test_conflicting_markers_ignore_a_closed_fence(tmp_path: Path) -> None:
    assert not conflict(tmp_path, "```\nFACTORY_GATE_READY\n```\nstill reviewing\n")
    assert conflict(tmp_path, "FACTORY_GATE_READY\nmore\nFACTORY_GATE_BLOCKED\n")


def test_unpaired_fence_conflict_is_still_detected(tmp_path: Path) -> None:
    assert conflict(
        tmp_path, "diff\n ```\nFACTORY_GATE_READY\nmore\nFACTORY_GATE_BLOCKED\n"
    )
