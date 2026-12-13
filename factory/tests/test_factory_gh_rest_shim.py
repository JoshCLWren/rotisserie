"""Regression coverage for the factory GitHub REST compatibility shim."""

from __future__ import annotations

import json
import os
import shlex
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SHIM = REPO_ROOT / ".github/scripts/factory-gh-rest-shim.sh"


def _fake_gh(tmp_path: Path) -> Path:
    fake = tmp_path / "gh-real"
    fake.write_text(
        """#!/usr/bin/env bash
set -Eeuo pipefail
[[ "$1" == api ]] || { echo "unexpected command: $*" >&2; exit 9; }
shift
[[ "${1:-}" == --paginate ]] && shift || true
[[ "${1:-}" == --slurp ]] && shift || true
[[ "${1:-}" == -i ]] && shift || true
endpoint="$1"
if [[ -n "${FACTORY_ENDPOINT_LOG:-}" ]]; then
  printf '%s\\n' "$endpoint" >> "$FACTORY_ENDPOINT_LOG"
fi
case "$endpoint" in
  *'/issues?'*)
    printf '%s\\n' '[{"number":10,"title":"Issue","body":"body","state":"open","created_at":"2026-08-16T00:00:00Z","updated_at":"2026-08-16T01:00:00Z","labels":[{"name":"factory:13"},{"name":"bug"}]},{"number":11,"title":"PR row","body":"body","state":"open","pull_request":{},"created_at":"2026-08-16T00:00:00Z","updated_at":"2026-08-16T01:00:00Z","labels":[{"name":"factory:13"}]}]'
    ;;
  *'/pulls?'*)
    printf '%s\\n' '[{"number":20,"title":"PR","body":"pbody","state":"open","draft":false,"created_at":"2026-08-16T00:00:00Z","updated_at":"2026-08-16T01:00:00Z","labels":[{"name":"factory:13"}],"mergeable":true,"mergeable_state":"clean","user":{"login":"JoshCLWren"},"head":{"ref":"factory/13-10-x","sha":"abc"}}]'
    ;;
  *'/pulls/20')
    printf '%s\\n' '{"number":20,"title":"PR","body":"pbody","state":"open","merged_at":null,"mergeable":true,"draft":false,"labels":[{"name":"factory:13"}],"head":{"ref":"factory/13-10-x","sha":"abc"}}'
    ;;
  *'/issues/10')
    printf '%s\\n' '{"number":10,"title":"Issue","body":"body","state":"open","labels":[{"name":"factory:13"}]}'
    ;;
  *) echo "unknown endpoint: $endpoint" >&2; exit 8 ;;
esac
""",
        encoding="utf-8",
    )
    fake.chmod(0o755)
    return fake


def _run(tmp_path: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env.update(
        {
            "FACTORY_REAL_GH": str(_fake_gh(tmp_path)),
            "GITHUB_REPOSITORY": "acme/widgets",
            "FACTORY_ENDPOINT_LOG": str(tmp_path / "factory-requests.txt"),
        }
    )
    return subprocess.run(
        ["bash", str(SHIM), *args],
        text=True,
        capture_output=True,
        check=True,
        env=env,
    )


def _fake_checks_gh(
    tmp_path: Path,
    *,
    checks_message: str,
    checks_status: int,
    protected: bool,
) -> Path:
    """Create a gh stand-in for required-check normalization tests."""
    fake = tmp_path / "gh-checks-real"
    protected_json = "true" if protected else "false"
    checks_shell = shlex.quote(checks_message)
    fake.write_text(
        f"""#!/usr/bin/env bash
set -Eeuo pipefail
if [[ "$1" == pr && "$2" == checks ]]; then
  printf '%s\\n' {checks_shell} >&2
  exit {checks_status}
fi
if [[ "$1" == api && "$2" == repos/acme/widgets/pulls/1390 ]]; then
  printf '%s\\n' '{{"base":{{"ref":"main"}}}}'
  exit 0
fi
if [[ "$1" == api && "$2" == repos/acme/widgets/branches/main ]]; then
  printf '%s\\n' '{{"protected":{protected_json}}}'
  exit 0
fi
printf 'unexpected command: %s\\n' "$*" >&2
exit 97
""",
        encoding="utf-8",
    )
    fake.chmod(0o755)
    return fake


def _run_checks(fake_gh: Path) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env.update(
        {
            "FACTORY_REAL_GH": str(fake_gh),
            "GITHUB_REPOSITORY": "acme/widgets",
        }
    )
    return subprocess.run(
        [
            "bash",
            str(SHIM),
            "pr",
            "checks",
            "1390",
            "--repo",
            "acme/widgets",
            "--required",
        ],
        text=True,
        capture_output=True,
        check=False,
        env=env,
    )


def test_rest_shim_lists_only_matching_issues(tmp_path: Path) -> None:
    """Issue enumeration avoids GraphQL and excludes pull-request rows."""
    result = _run(
        tmp_path,
        "issue",
        "list",
        "--state",
        "open",
        "--limit",
        "300",
        "--label",
        "factory:13",
        "--json",
        "number",
    )
    assert [item["number"] for item in json.loads(result.stdout)] == [10]


def test_issue_label_queries_use_server_side_rest_filtering(tmp_path: Path) -> None:
    """Worker lease lookups must not page across the entire issue backlog."""
    _run(
        tmp_path,
        "issue",
        "list",
        "--state",
        "open",
        "--label",
        "factory:13",
        "--label",
        "bug",
        "--json",
        "number",
    )
    requested = (tmp_path / "factory-requests.txt").read_text()
    assert "issues?state=open&per_page=100&labels=factory%3A13%2Cbug" in requested

    (tmp_path / "factory-requests.txt").unlink()
    _run(tmp_path, "issue", "list", "--state", "open", "--json", "number")
    requested = (tmp_path / "factory-requests.txt").read_text()
    assert "issues?state=open&per_page=100" in requested
    assert "&labels=" not in requested


def test_rest_shim_normalizes_pr_list_and_view(tmp_path: Path) -> None:
    """PR enumeration and view expose the fields used by factory wrappers."""
    listed = _run(
        tmp_path,
        "pr",
        "list",
        "--state",
        "open",
        "--limit",
        "200",
        "--label",
        "factory:13",
        "--json",
        "number,labels",
    )
    assert [item["number"] for item in json.loads(listed.stdout)] == [20]
    assert json.loads(listed.stdout)[0]["mergeable"] == "MERGEABLE"
    assert json.loads(listed.stdout)[0]["mergeStateStatus"] == "CLEAN"
    assert json.loads(listed.stdout)[0]["author"] == {"login": "JoshCLWren"}

    viewed = _run(
        tmp_path,
        "pr",
        "view",
        "20",
        "--json",
        "headRefName",
        "--jq",
        ".headRefName",
    )
    assert viewed.stdout.strip() == "factory/13-10-x"


def test_rest_shim_normalizes_issue_view_state(tmp_path: Path) -> None:
    """Issue view preserves the uppercase state contract expected by workers."""
    viewed = _run(
        tmp_path,
        "issue",
        "view",
        "10",
        "--json",
        "state",
        "--jq",
        ".state",
    )
    assert viewed.stdout.strip() == "OPEN"


def test_no_checks_are_satisfied_on_explicitly_unprotected_base(tmp_path: Path) -> None:
    """GitHub CLI's no-check error is not a failed gate when the base is unprotected."""
    fake = _fake_checks_gh(
        tmp_path,
        checks_message="no checks reported on the 'factory/43-1386-opencode-free' branch",
        checks_status=1,
        protected=False,
    )
    result = _run_checks(fake)
    assert result.returncode == 0
    assert "no required checks configured on unprotected base main" in result.stderr


def test_no_required_checks_are_satisfied_on_unprotected_base(tmp_path: Path) -> None:
    """The CLI's alternate no-required-checks message receives the same narrow exception."""
    fake = _fake_checks_gh(
        tmp_path,
        checks_message=(
            "no required checks reported on the 'factory/43-1386-opencode-free' branch"
        ),
        checks_status=1,
        protected=False,
    )
    result = _run_checks(fake)
    assert result.returncode == 0


def test_no_required_checks_still_fail_on_protected_base(tmp_path: Path) -> None:
    """Protected branches remain fail-closed even when GitHub reports no checks."""
    message = "no required checks reported on the 'factory/43-1386-opencode-free' branch"
    fake = _fake_checks_gh(
        tmp_path,
        checks_message=message,
        checks_status=1,
        protected=True,
    )
    result = _run_checks(fake)
    assert result.returncode == 1
    assert message in result.stderr


def test_real_required_check_failure_is_never_normalized(tmp_path: Path) -> None:
    """Only the CLI's specific no-check result may receive the exception."""
    message = "Unit Tests\tfail\t42s"
    fake = _fake_checks_gh(
        tmp_path,
        checks_message=message,
        checks_status=1,
        protected=False,
    )
    result = _run_checks(fake)
    assert result.returncode == 1
    assert message in result.stderr


def test_successful_required_checks_pass_through(tmp_path: Path) -> None:
    """Normal successful check execution remains untouched."""
    message = "Unit Tests\tpass\t38s"
    fake = _fake_checks_gh(
        tmp_path,
        checks_message=message,
        checks_status=0,
        protected=True,
    )
    result = _run_checks(fake)
    assert result.returncode == 0
    assert message in result.stdout


def test_dispatcher_and_worker_install_rest_shim() -> None:
    """Both control-plane assignment and lease consumption use the REST shim."""
    dispatcher = (
        REPO_ROOT.parent / ".github/workflows/fixed-model-factory-dispatch.yml"
    ).read_text(encoding="utf-8")
    worker = (
        REPO_ROOT / ".github/scripts/free-model-factory-worker.sh"
    ).read_text(encoding="utf-8")

    assert "Install REST-backed factory GitHub reads" in dispatcher
    assert "factory-gh-rest-shim.sh" in dispatcher
    assert "gh pr merge" not in dispatcher  # merges are serialized in the drain
    assert "install_factory_rest_gh" in worker
    assert "factory-gh-rest-shim.sh" in worker


def _paged_gh(tmp_path: Path, rows_per_page: int) -> Path:
    """A gh stand-in whose issue listing is always a full page, so paging would continue."""
    fake = tmp_path / "gh-paged-real"
    fake.write_text(
        f"""#!/usr/bin/env bash
set -Eeuo pipefail
[[ "$1" == api ]] || {{ echo "unexpected command: $*" >&2; exit 9; }}
shift
[[ "${{1:-}}" == --paginate ]] && shift || true
[[ "${{1:-}}" == --slurp ]] && shift || true
headers=0
[[ "${{1:-}}" == -i ]] && {{ headers=1; shift; }}
if [[ -n "${{FACTORY_ENDPOINT_LOG:-}}" ]]; then
  printf '%s\\n' "$1" >> "$FACTORY_ENDPOINT_LOG"
fi
if (( headers )); then
  printf 'HTTP/2.0 200 OK\\r\\nLink: <https://api.github.com/issues?page=2>; rel="next"\\r\\n\\r\\n'
fi
python3 - "$1" {rows_per_page} <<'PAGE'
import json, sys
count = int(sys.argv[2])
rows = [
    {{
        "number": n,
        "title": "Issue " + str(n),
        "body": "b" * 64,
        "state": "open",
        "created_at": "2026-01-01T00:00:00Z",
        "updated_at": "2026-01-01T00:00:00Z",
        "labels": [{{"name": "factory:13"}}],
    }}
    for n in range(1, count + 1)
]
print(json.dumps(rows))
PAGE
""",
        encoding="utf-8",
    )
    fake.chmod(0o755)
    return fake


def _run_paged(tmp_path: Path, fake: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env.update(
        {
            "FACTORY_REAL_GH": str(fake),
            "GITHUB_REPOSITORY": "acme/widgets",
            "FACTORY_ENDPOINT_LOG": str(tmp_path / "paged-requests.txt"),
        }
    )
    return subprocess.run(
        ["bash", str(SHIM), *args], text=True, capture_output=True, check=True, env=env
    )


def test_body_is_projected_only_when_the_caller_asked_for_it(tmp_path: Path) -> None:
    """A caller that asks for numbers never receives the backlog's bodies."""
    without = _run(tmp_path, "issue", "list", "--state", "open", "--limit", "100", "--json", "number")
    assert "body" not in json.loads(without.stdout)[0]

    with_body = _run(
        tmp_path, "issue", "list", "--state", "open", "--limit", "100", "--json", "number,body"
    )
    assert json.loads(with_body.stdout)[0]["body"] == "body"

    spaced = _run(
        tmp_path, "issue", "list", "--state", "open", "--limit", "100", "--json", "number, body"
    )
    assert json.loads(spaced.stdout)[0]["body"] == "body"

    pr_without = _run(tmp_path, "pr", "list", "--state", "open", "--limit", "100", "--json", "number")
    assert "body" not in json.loads(pr_without.stdout)[0]


def test_listing_stops_at_the_requested_limit(tmp_path: Path) -> None:
    """A full page no longer makes the shim download the whole backlog."""
    fake = _paged_gh(tmp_path, rows_per_page=100)
    result = _run_paged(
        tmp_path, fake, "issue", "list", "--state", "open", "--limit", "100", "--json", "number"
    )
    assert len(json.loads(result.stdout)) == 100
    assert len((tmp_path / "paged-requests.txt").read_text().splitlines()) == 1

    (tmp_path / "paged-requests.txt").unlink()
    result = _run_paged(
        tmp_path, fake, "issue", "list", "--state", "open", "--limit", "250", "--json", "number"
    )
    assert len(json.loads(result.stdout)) == 250
    assert len((tmp_path / "paged-requests.txt").read_text().splitlines()) == 3
