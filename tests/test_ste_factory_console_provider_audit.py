"""Part of #700: gate the operator's provider audit procedure only."""

import shutil
import subprocess
from pathlib import Path

import pytest


def test_provider_audit_procedure_passes_ste(tmp_path: Path) -> None:
    root = Path(__file__).resolve().parents[1]
    vale = shutil.which("vale")
    assert vale, "Install pinned Vale 3.32.0 (tools/vale/NOTICE)."
    text = (root / "docs/factory-console.md").read_text(encoding="utf-8")
    section_text = _provider_audit_section(text)
    section = tmp_path / "provider-audit.md"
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


def _provider_audit_section(text: str) -> str:
    # Keep the full procedure, including its heading and examples.
    # Other sections (including Tier 2 reference and history) are not in this gate.
    heading = "### Auditing providers that never deliver\n"
    next_heading = "### Adding a provider\n"
    lines = text.splitlines(keepends=True)
    assert lines.count(heading) == lines.count(next_heading) == 1
    start = lines.index(heading)
    end = lines.index(next_heading)
    assert start < end
    return "".join(lines[start:end])


@pytest.mark.parametrize(
    "heading",
    [
        "### Auditing providers that never deliver",
        "### Adding a provider",
    ],
)
def test_provider_audit_rejects_deeper_heading(heading: str) -> None:
    text = (
        "### Auditing providers that never deliver\nAudit the providers.\n### Adding a provider\n"
    )
    with pytest.raises(AssertionError):
        _provider_audit_section(text.replace(heading, "#" + heading))
