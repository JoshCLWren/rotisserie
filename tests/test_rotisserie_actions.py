"""Safety boundary for GitHub Actions enabled in Rotisserie."""

import re
from pathlib import Path

from rotisserie.adapters.github.canary import CanaryScope

WORKFLOWS = Path(".github/workflows")
ALLOWED_WORKFLOWS = {"ci.yml", "canary-merge.yml"}
# The label claim controller answers its adopter's claim events. The external
# frontier can also be dispatched directly, but never on claim events.
SELF_TRIGGERED_WORKFLOWS = {"rotisserie-label-claim.yml"}
SELF_TRIGGERED_TRIGGERS = {
    "workflow_call",
    "workflow_dispatch",
    "issues",
    "pull_request_target",
    "issue_comment",
}
FORBIDDEN_TEXT: tuple[str, ...] = (
    "comic-pile",
    "comic_pile",
    "acme/widgets",
    "schedule:",
    "contents: write",
    "issues: write",
    "pull-requests: write",
    "actions: write",
    "pages: write",
    "id-token: write",
)


def _triggers(source: str) -> set[str]:
    block = re.search(r"(?m)^on:\n((?:(?:  .*)?\n)+)", source)
    assert block is not None
    return set(re.findall(r"(?m)^  ([a-z_]+):", block.group(1)))


def _reusable() -> list[Path]:
    return [
        path
        for path in sorted(WORKFLOWS.iterdir())
        if path.is_file() and path.name not in ALLOWED_WORKFLOWS
    ]


READABLE_DIRECT_DISPATCH = {
    # Authoritative ready/work frontier (baste ready --via github).
    "rotisserie-external-frontier.yml": {"workflow_call", "workflow_dispatch"},
    # Read-only operator surface, same payload shape as the adopter caller.
    "rotisserie-operator-read.yml": {"workflow_call", "workflow_dispatch"},
}


def test_only_approved_rotisserie_workflows_are_active() -> None:
    """Only the approved workflows are active; every other reusable one stays call-only."""
    for path in WORKFLOWS.iterdir():
        assert path.suffix == ".yml", path
    reusable = _reusable()
    assert len(reusable) > 30
    for path in reusable:
        triggers = _triggers(path.read_text(encoding="utf-8"))
        if path.name in SELF_TRIGGERED_WORKFLOWS:
            assert triggers == SELF_TRIGGERED_TRIGGERS, path.name
        elif path.name in READABLE_DIRECT_DISPATCH:
            assert triggers == READABLE_DIRECT_DISPATCH[path.name], path.name
        else:
            assert triggers == {"workflow_call"}, path.name


def test_label_claim_self_hosting_answers_the_caller_events() -> None:
    """Rotisserie's own repository starts the controller on its caller's events."""
    source = (WORKFLOWS / "rotisserie-label-claim.yml").read_text(encoding="utf-8")
    caller = (Path("factory/install/callers") / "rotisserie-label-claim.yml").read_text(
        encoding="utf-8"
    )
    for event in ("issues", "pull_request_target", "issue_comment"):
        assert f"\n  {event}:\n" in source, event
        assert f"\n  {event}:\n" in caller, event
    for types in (
        "types: [labeled, unlabeled, closed]",
        "types: [labeled, unlabeled, opened, ready_for_review, edited, synchronize]",
        "types: [created]",
    ):
        assert types in source, types
        assert types in caller, types
    assert "\n  schedule:\n" not in source
    assert "\n  workflow_call:\n" in source and "\n  workflow_dispatch:\n" in source
    job_group = re.search(r"(?m)^      group: (.+)$", source)
    caller_group = re.search(r"(?m)^  group: (.+)$", caller)
    assert job_group and caller_group
    assert job_group.group(1) == (
        "rotisserie-label-claim-job-${{ github.event.issue.number || "
        "github.event.pull_request.number || 'doctor' }}"
    )
    # A job group equal to the caller's workflow group deadlocks the called job.
    assert job_group.group(1) != caller_group.group(1)
    assert "      cancel-in-progress: false\n" in source


def test_label_claim_failure_still_publishes_an_unavailable_report() -> None:
    """A startup failure is evidence, not silence (#709: #704/#685 had no report)."""
    source = (WORKFLOWS / "rotisserie-label-claim.yml").read_text(encoding="utf-8")
    assert "- name: Record an unavailable report after a failure" in source
    assert "if: always() && failure()" in source
    assert "status: \"unavailable\"" in source
    assert "run_url: $url" in source
    assert "step_outcome: $outcome" in source


def test_the_read_dispatch_surface_cannot_write() -> None:
    """A direct dispatch of the label claim workflow only reports factory state."""
    source = (WORKFLOWS / "rotisserie-label-claim.yml").read_text(encoding="utf-8")
    # The guard keys on the workflow-call-vs-direct signal: job.workflow_ref
    # equals github.workflow_ref on a direct run, so CALLED_WORKFLOW is empty
    # and the read-only restriction below fires; it differs under workflow_call,
    # so adopter callers keep the store-write surface.
    assert (
        "CALLED_WORKFLOW: ${{ job.workflow_ref != github.workflow_ref && 'called' || '' }}"
        in source
    )
    # The dead bare job.workflow_ref (never empty on direct dispatch) is gone.
    assert "CALLED_WORKFLOW: ${{ job.workflow_ref }}" not in source
    assert (
        'if [[ "$GITHUB_EVENT_NAME" == workflow_dispatch && -z "$CALLED_WORKFLOW" ]]; then'
        in source
    )
    # Only read-only modes pass the guard on direct dispatch.
    assert '""|dry-run|leases|backoffs|estimate-history|db-usage)' in source
    assert "A direct dispatch may only read factory state" in source
    # Write arms exist for workflow_call callers but are unreachable from a
    # direct dispatch: every write mode falls out of the read-only allowlist
    # above and is refused before any command runs.
    for write_mode in ("repair", "delete-legacy", "schema-apply", "reopen"):
        assert write_mode not in '""|dry-run|leases|backoffs|estimate-history|db-usage)'
    assert "schema-apply) args=(factory schema --apply) ;;" in source
    assert "reopen)" in source


def test_reusable_factory_workflows_stay_generic() -> None:
    """Adopter-specific values come from callers, variables or config, never source."""
    for path in _reusable():
        source = path.read_text(encoding="utf-8").lower()
        for forbidden in ("comic-pile", "comic_pile", "comicpile", "joshclwren/comic-pile"):
            assert forbidden not in source, f"{path} contains {forbidden}"
        assert "\nconcurrency:" not in source or path.name == "free-model-factory-run.yml", path
        assert "\nrun-name:" not in source, path


def test_active_actions_have_no_schedule_or_legacy_repository_coupling() -> None:
    """Reject schedules and legacy repository coupling."""
    for path in WORKFLOWS.iterdir():
        if not path.is_file() or path.name not in ALLOWED_WORKFLOWS:
            continue
        source = path.read_text(encoding="utf-8").lower()
        forbidden_text = FORBIDDEN_TEXT
        if path.name == "canary-merge.yml":
            forbidden_text = tuple(item for item in FORBIDDEN_TEXT if not item.endswith(": write"))
        for forbidden in forbidden_text:
            assert forbidden not in source, f"{path} contains forbidden text: {forbidden}"


def test_canary_workflow_is_manual_narrow_and_kill_switched() -> None:
    source = (WORKFLOWS / "canary-merge.yml").read_text(encoding="utf-8")
    assert "workflow_dispatch:" in source
    assert "\n  pull_request:\n" not in source
    assert "\n  push:\n" not in source
    assert "ROTISSERIE_CANARY_ENABLED" in source
    assert "github.ref == 'refs/heads/main'" in source
    assert "persist-credentials: false" in source
    assert "contents: write" in source
    assert "pull-requests: write" in source
    assert "issues: write" not in source
    assert source.count("permissions:") == 1
    permissions = re.search(r"(?m)^permissions:\n((?:  [^\n]+\n)+)", source)
    assert permissions is not None
    assert {line.strip() for line in permissions.group(1).splitlines()} == {
        "contents: write",
        "pull-requests: write",
    }
    run = source.split("run: >-", 1)[1]
    assert "${{ inputs." not in run
    assert '"$CANARY_PULL_REQUEST"' in run
    assert '"$CANARY_EXPECTED_HEAD"' in run
    assert source.count("GH_TOKEN:") == 1
    assert re.search(r"(?m)^        env:\n(?:          [^\n]+\n)*          GH_TOKEN:", source)


def test_canary_required_checks_match_ci_matrix() -> None:
    workflow = (WORKFLOWS / "ci.yml").read_text(encoding="utf-8")
    versions = set(re.findall(r'"(3\.\d+)"', workflow))
    assert CanaryScope("repository", 9, "branch").required_checks == {
        f"Python {version}" for version in versions
    }


def test_factory_runtime_shards_cover_the_python_suite_once() -> None:
    """Factory pytest is sharded by alternating test files over two legs.

    The union of the legs must be exactly the suite the unsharded job ran
    (the three configured testpaths in factory/pyproject.toml), each leg
    keeps pytest-xdist, and the one-shot JS/shell suites run on shard 0
    only so no check runs twice or is dropped.
    """
    workflow = (WORKFLOWS / "ci.yml").read_text(encoding="utf-8")
    factory = workflow.split("\n  factory-runtime:", 1)[1].split("\n  model-trailer:", 1)[0]
    assert "shard: [0, 1]" in factory
    assert factory.count("fail-fast: false") == 1
    assert "find tests .github/scripts scripts/tests -name 'test_*.py' | sort" in factory
    assert "i % 2 == ${{ matrix.shard }}" in factory
    assert 'pytest -q -n auto "${shard_files[@]}"' in factory
    assert factory.count("if: matrix.shard == 0") == 2
    assert (
        "node --test .github/scripts/*.test.cjs scripts/local-factory-acp-review.test.mjs"
        in factory
    )
    assert "shellcheck --severity=error" in factory


def test_factory_shell_dependencies_install_only_missing_tools() -> None:
    """Apt runs only for tools absent from the runner image, never dropping one."""
    workflow = (WORKFLOWS / "ci.yml").read_text(encoding="utf-8")
    factory = workflow.split("\n  factory-runtime:", 1)[1].split("\n  model-trailer:", 1)[0]
    for tool, package in (("rg", "ripgrep"), ("shellcheck", "shellcheck"), ("jq", "jq")):
        assert f"command -v {tool}" in factory
        assert f"missing+=({package})" in factory
    assert 'sudo apt-get install -y -qq "${missing[@]}"' in factory
