"""The overlapping-PR file listing is paged history: never fail open.

A malformed, empty or possibly truncated page series must make the overlap check
report "cannot prove no overlap" (non-zero), not "no overlap" (``{}``).
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess

SCRIPTS = Path(__file__).resolve().parents[1] / ".github/scripts"


def _function(name: str) -> str:
    text = (SCRIPTS / "free-model-factory-worker-primitives.sh").read_text()
    match = re.search(rf"(?ms)^{re.escape(name)}\(\) \{{\n.*?^\}}$", text)
    assert match is not None
    return match.group(0)


def _run(tmp_path: Path, files: object) -> subprocess.CompletedProcess[str]:
    payload = tmp_path / "files.json"
    payload.write_text(json.dumps(files))
    script = tmp_path / "run.sh"
    script.write_text(
        f"""set -Eeuo pipefail
GITHUB_REPOSITORY=acme/widgets
git() {{ if [[ "$1" == diff ]]; then printf 'src/a.py\\0'; else command git "$@"; fi; }}
gh() {{
  case "$1 $2" in
    "pr list") printf '%s' '[{{"number":1,"headRefName":"other"}}]' ;;
    "api --paginate") cat {payload} ;;
    *) exit 1 ;;
  esac
}}
linked_issue_from_pr() {{ printf 7; }}
{_function("find_overlapping_factory_pr")}
find_overlapping_factory_pr 7 branch
"""
    )
    return subprocess.run(
        ["bash", str(script)],
        text=True,
        capture_output=True,
        check=False,
        cwd=tmp_path,
        env=dict(os.environ),
    )


def test_a_complete_history_with_no_overlap_is_an_empty_result(tmp_path: Path) -> None:
    result = _run(tmp_path, [[]])
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "{}"


def test_a_real_overlap_is_reported(tmp_path: Path) -> None:
    result = _run(tmp_path, [[{"filename": "src/a.py", "previous_filename": "src/old.py"}]])
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["number"] == 1


def test_an_unreadable_page_is_never_no_overlap(tmp_path: Path) -> None:
    result = _run(tmp_path, {"message": "rate limited"})
    assert result.returncode == 2
    assert result.stdout.strip() == ""


def test_a_malformed_middle_page_is_never_no_overlap(tmp_path: Path) -> None:
    result = _run(tmp_path, [[{"filename": "other.py"}], 42])
    assert result.returncode == 2
    assert result.stdout.strip() == ""


def test_a_full_final_page_is_not_proven_complete(tmp_path: Path) -> None:
    result = _run(tmp_path, [[{"filename": f"f{number}.py"} for number in range(100)]])
    assert result.returncode == 2
    assert result.stdout.strip() == ""
