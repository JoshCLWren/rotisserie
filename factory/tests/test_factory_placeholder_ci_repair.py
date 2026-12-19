"""CI repair persistence rejects placeholder rerun commits."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

from tests.shell_split_support import primitives_text

ROOT = Path(__file__).resolve().parents[1]
GUARD = ROOT / ".github/scripts/factory-placeholder-ci-repair.sh"
PRIMITIVES = ROOT / ".github/scripts/free-model-factory-worker-primitives.sh"


def _function(name: str) -> str:
    """Extract a real shell function for a stubbed integration test."""
    source = GUARD.read_text(encoding="utf-8")
    match = re.search(rf"^{re.escape(name)}\(\) \{{\n.*?^\}}\n", source, re.M | re.S)
    assert match is not None, name
    return match.group(0)


def _run(*, stage: str, action: str, make_change: str) -> subprocess.CompletedProcess[str]:
    """Run the real placeholder guard against a controlled git diff."""
    script = r"""
set -Eeuo pipefail
repo="$(mktemp -d)"
cd "$repo"
git init -q
git config user.email t@example.com
git config user.name t
printf 'hello\n' > README.md
printf 'ok\n' > app.txt
git add README.md app.txt
git commit -qm base
base="$(git rev-parse HEAD)"
EXPECTED_HEAD="$base"
MODE=pr
ASSIGNED_PR_STAGE='@STAGE@'
JEV_ACTION='@ACTION@'
JEV_ACTION_HEAD="$base"
FACTORY_PUSH_BLOCKED_REASON=''
log() { printf 'log:%s\n' "$*" >&2; }
@MAKE_CHANGE@
@FUNC_ACTIVE@
@FUNC_REJECT@
status=0
reject_placeholder_ci_repair_diff "$base" || status=$?
printf 'status=%s reason=%s\n' "$status" "$FACTORY_PUSH_BLOCKED_REASON"
"""
    script = (
        script.replace("@STAGE@", stage)
        .replace("@ACTION@", action)
        .replace("@MAKE_CHANGE@", make_change)
        .replace("@FUNC_ACTIVE@", _function("factory_ci_repair_active"))
        .replace("@FUNC_REJECT@", _function("reject_placeholder_ci_repair_diff"))
    )
    return subprocess.run(
        ["bash", "-c", script], cwd=ROOT, text=True, capture_output=True, check=False
    )


def test_ci_repair_rejects_readme_only_placeholder_rerun() -> None:
    """The historical placeholder rerun pattern is refused in CI repair mode."""
    result = _run(
        stage="factory:ci",
        action="ci-repair",
        make_change="printf '# Fix CI\\n' >> README.md",
    )
    assert result.returncode == 0, result.stderr
    assert "status=1" in result.stdout
    assert "reason=placeholder-ci-repair" in result.stdout
    assert "placeholder CI repair" in result.stderr


def test_ci_repair_rejects_plain_text_placeholder_rerun() -> None:
    """A plain-text 'Fix CI' line (no markdown prefix) is refused in CI repair mode."""
    result = _run(
        stage="factory:ci",
        action="ci-repair",
        make_change="printf 'Fix CI\\n' >> README.md",
    )
    assert result.returncode == 0, result.stderr
    assert "status=1" in result.stdout
    assert "reason=placeholder-ci-repair" in result.stdout
    assert "placeholder CI repair" in result.stderr


def test_ci_repair_rejects_new_doc_placeholder_alongside_tracked_edit() -> None:
    """A new-doc placeholder is refused even when a tracked doc edit is substantive."""
    result = _run(
        stage="factory:ci",
        action="ci-repair",
        make_change=(
            "printf 'Evidence: reproduced the failure locally\\n' >> README.md; "
            "printf '# Fix CI\\n' > new-doc.md"
        ),
    )
    assert result.returncode == 0, result.stderr
    assert "status=1" in result.stdout
    assert "reason=placeholder-ci-repair" in result.stdout
    assert "placeholder CI repair" in result.stderr


def test_ci_repair_rejects_doc_only_another_attempt_marker() -> None:
    """Doc-only 'another attempt' rerun markers are refused in CI repair mode."""
    result = _run(
        stage="factory:ci",
        action="ci-repair",
        make_change="printf '# Another fix attempt\\n' >> README.md",
    )
    assert result.returncode == 0, result.stderr
    assert "status=1" in result.stdout
    assert "reason=placeholder-ci-repair" in result.stdout


def test_ci_repair_allows_real_evidence_backed_fix() -> None:
    """A substantive non-doc fix proceeds via the non-doc path in CI repair mode.

    The fixture carries a placeholder marker alongside the substantive line:
    the doc path would reject it, so passing proves the non-doc early return
    was taken. (app.txt is doc-classified by the guard, so it cannot be used
    as the non-doc fixture.)
    """
    result = _run(
        stage="factory:ci",
        action="ci-repair",
        make_change="printf '# Fix CI\\nfixed=true\\n' > app.py",
    )
    assert result.returncode == 0, result.stderr
    assert "status=0" in result.stdout
    assert "reason=" in result.stdout
    assert "placeholder CI repair" not in result.stderr


def test_persistence_stages_the_guard_from_trusted_main() -> None:
    """Primitives sources the split guard before any PR checkout and calls it pre-push."""
    entry = PRIMITIVES.read_text(encoding="utf-8")
    # The guard is sourced with the other trusted siblings, before the module
    # collection loop that defines checkout_target (and every other function).
    assert entry.index("factory-placeholder-ci-repair.sh") < entry.index("_factory_modules_dir=")
    source = primitives_text(PRIMITIVES)
    assert source.index("factory-placeholder-ci-repair.sh") < source.index("checkout_target() {")
    assert "reject_placeholder_ci_repair_diff" in source


def test_doc_only_placeholder_is_not_rejected_outside_ci_repair() -> None:
    """Legitimate non-CI-repair work is not blocked by the CI-repair guard."""
    result = _run(
        stage="factory:review",
        action="",
        make_change="printf '# Fix CI\\n' >> README.md",
    )
    assert result.returncode == 0, result.stderr
    assert "status=0" in result.stdout
    assert "reason=" in result.stdout
