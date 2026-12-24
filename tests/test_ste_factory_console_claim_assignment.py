"""Part of #700: gate the operator's claim and assignment procedures only."""

import shutil
import subprocess
from pathlib import Path

import pytest


def test_claim_assignment_procedure_passes_ste(tmp_path: Path) -> None:
    root = Path(__file__).resolve().parents[1]
    vale = shutil.which("vale")
    assert vale, "Install pinned Vale 3.32.0 (tools/vale/NOTICE)."
    text = (root / "docs/factory-console.md").read_text(encoding="utf-8")
    section_text = _claim_assignment_section(text)
    section = tmp_path / "claim-assignment.md"
    section.write_text(section_text, encoding="utf-8")
    result = subprocess.run(
        [
            vale,
            f"--config={root / 'tools/vale/.vale.ini'}",
            "--output=JSON",
            str(section),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def _claim_assignment_section(text: str) -> str:
    # Keep the full procedure, including its heading and examples.
    # Other sections (including Tier 2 reference and history) are not in this gate.
    heading = "### Label claims from the console\n"
    next_heading = "### Resetting one model's health\n"
    lines = text.splitlines(keepends=True)
    assert lines.count(heading) == lines.count(next_heading) == 1
    start = lines.index(heading)
    end = lines.index(next_heading)
    assert start < end
    return "".join(lines[start:end])


@pytest.mark.parametrize(
    "heading",
    [
        "### Label claims from the console",
        "### Resetting one model's health",
    ],
)
def test_claim_assignment_rejects_deeper_heading(heading: str) -> None:
    text = "### Label claims from the console\nClaim the item.\n### Resetting one model's health\n"
    with pytest.raises(AssertionError):
        _claim_assignment_section(text.replace(heading, "#" + heading))
