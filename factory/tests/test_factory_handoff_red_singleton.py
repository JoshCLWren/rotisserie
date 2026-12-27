"""Route genuine integration-red singletons without a duplicate CI run."""

import subprocess
from pathlib import Path

import pytest

from tests.workflow_files import adopter_view

SCRIPT = Path(__file__).resolve().parents[1] / ".github/scripts/factory-handoff-red-singleton.sh"
BASE, HEAD, PREVIEW = "a" * 40, "b" * 40, "c" * 40


@pytest.mark.parametrize(
    ("state", "length", "mode", "should_push"),
    [
        ("red", 1, "normal", True),
        ("red", 2, "normal", False),
        ("error", 1, "normal", False),
        ("timeout", 1, "normal", False),
        ("green", 1, "normal", False),
        ("red", 1, "wrong-parents", False),
        ("red", 1, "held", False),
        ("red", 1, "owned", False),
        ("red", 1, "fork", False),
        ("red", 1, "moved-head", False),
        ("red", 1, "moved-ref", False),
        ("red", 1, "moved-main", False),
        ("red", 1, "red-main", False),
        ("red", 1, "native-merge-attached", False),
    ],
)
def test_singleton_handoff(
    state: str, length: int, mode: str, should_push: bool, tmp_path: Path
) -> None:
    results = tmp_path / "results.json"
    results.write_text(f'[{{"prefix_len":{length},"state":"{state}","sha":"{PREVIEW}"}}]')
    script = r'''
set -eu
source "$1"
BASE="$2"; HEAD="$3"; PREVIEW="$4"; MODE="$5"; RESULTS="$6"
GITHUB_REPOSITORY=owner/repo
MAIN_STATE=green; if [[ "$MODE" == red-main ]]; then MAIN_STATE=red; fi
batch_script=factory_merge_batch.py
check_ready_candidate() { [[ "$MODE" != owned ]]; }
recheck_holds_before_merge() { [[ "$MODE" != held ]]; }
factory_reconcile_auto_merge() { [[ "$MODE" != native-merge-attached ]]; }
gh() {
  local repo=owner/repo actual="$HEAD"
  [[ "$MODE" != fork ]] || repo=other/fork
  [[ "$MODE" != moved-head ]] || actual=wrong
  printf '{"state":"open","draft":false,"head":{"sha":"%s","repo":{"full_name":"%s"},"ref":"feature"},"base":{"repo":{"full_name":"owner/repo"},"ref":"main"}}' "$actual" "$repo"
}
git() {
  case "$1" in
    show)
      if [[ "$MODE" == wrong-parents ]]; then echo "wrong $HEAD"; else echo "$BASE $HEAD"; fi ;;
    check-ref-format) [[ "$2" == refs/heads/feature ]] ;;
    ls-remote)
      if [[ "$MODE" == moved-ref ]]; then printf 'wrong\trefs/heads/feature\n'; else printf '%s\trefs/heads/feature\n' "$HEAD"; fi ;;
    push) printf 'PUSH %s\n' "$*" ;;
    *) return 1 ;;
  esac
}
python3() {
  if [[ "$MODE" == moved-main ]]; then echo '{"allow":false}'; else echo '{"allow":true}'; fi
}
factory_handoff_red_singleton 42 "$HEAD" "$BASE" "$RESULTS"
'''
    result = subprocess.run(
        ["bash", "-c", script, "test", str(SCRIPT), BASE, HEAD, PREVIEW, mode, str(results)],
        capture_output=True,
        text=True,
        check=False,
    )
    if should_push:
        assert result.returncode == 0, result.stderr
        assert f"PUSH push origin {PREVIEW}:refs/heads/feature" in result.stdout
    else:
        assert result.returncode != 0
        assert "PUSH" not in result.stdout


def test_both_merge_paths_hand_off_before_releasing_main() -> None:
    workflow = adopter_view("factory-ready-merge-drain.yml")
    assert (
        'factory_handoff_red_singleton "$pr" "$expected_head" "$main_before" "$single_results"'
        in workflow
    )
    assert (
        'factory_handoff_red_singleton "$pr" "$expected_head" "$claim_sha" "$results_file"'
        in workflow
    )
