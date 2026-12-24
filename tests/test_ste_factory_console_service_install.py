"""Part of #700: gate the operator's service installation procedure only."""

import shutil
import subprocess
from pathlib import Path


def test_service_install_procedure_passes_ste(tmp_path: Path) -> None:
    root = Path(__file__).resolve().parents[1]
    vale = shutil.which("vale")
    assert vale, "Install pinned Vale 3.32.0 (tools/vale/NOTICE)."
    text = (root / "docs/factory-console.md").read_text(encoding="utf-8")
    # Keep the full procedure, including its heading and examples.
    # Other sections (including Tier 2 reference and history) are not in this gate.
    heading = "### Keep it current, and keep the board live\n"
    next_heading = "### Is this build made from current main?\n"
    assert text.count(heading) == text.count(next_heading) == 1
    start = text.index(heading)
    end = text.index(next_heading, start)
    section = tmp_path / "service-install.md"
    section.write_text(text[start:end], encoding="utf-8")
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
