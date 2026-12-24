"""Hard STE gate for the local factory next-task procedure (part of #700)."""

import shutil
import subprocess
from pathlib import Path


def test_local_factory_next_task_skill_passes_ste() -> None:
    root = Path(__file__).resolve().parents[1]
    vale = shutil.which("vale")
    assert vale, "Install pinned Vale 3.32.0 (tools/vale/NOTICE)."
    result = subprocess.run(
        [
            vale,
            f"--config={root / 'tools/vale/.vale.ini'}",
            "--output=JSON",
            str(root / "factory/.agents/skills/local-factory-next-task/SKILL.md"),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
