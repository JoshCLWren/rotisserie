"""Part of #700: gate the operator's service installation procedure only."""

import shutil
import subprocess
from pathlib import Path

import pytest


def test_service_install_procedure_passes_ste(tmp_path: Path) -> None:
    root = Path(__file__).resolve().parents[1]
    vale = shutil.which("vale")
    assert vale, "Install pinned Vale 3.32.0 (tools/vale/NOTICE)."
    text = (root / "docs/factory-console.md").read_text(encoding="utf-8")
    section_text = _service_install_section(text)
    section = tmp_path / "service-install.md"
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


def _service_install_section(text: str) -> str:
    # Keep the full procedure, including its heading and examples.
    # Other sections (including Tier 2 reference and history) are not in this gate.
    heading = "### Keep it current, and keep the board live\n"
    next_heading = "### Is this build made from current main?\n"
    lines = text.splitlines(keepends=True)
    assert lines.count(heading) == lines.count(next_heading) == 1
    start = lines.index(heading)
    end = lines.index(next_heading)
    assert start < end
    return "".join(lines[start:end])


@pytest.mark.parametrize(
    "heading",
    [
        "### Keep it current, and keep the board live",
        "### Is this build made from current main?",
    ],
)
def test_service_install_rejects_deeper_heading(heading: str) -> None:
    text = (
        "### Keep it current, and keep the board live\n"
        "Install the services.\n"
        "### Is this build made from current main?\n"
    )
    with pytest.raises(AssertionError):
        _service_install_section(text.replace(heading, "#" + heading))
