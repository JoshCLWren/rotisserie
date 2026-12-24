"""Exercise the trusted worker policy bundle outside the source checkout."""

from __future__ import annotations

import importlib
import os
import shutil
import subprocess
import sys
from pathlib import Path

from rotisserie.factory_console.runtime_manifest import derive_sources
from tests.shell_split_support import script_text

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / ".github" / "scripts"
ELIGIBILITY_SOURCES = {"factory_eligibility": "factory/scripts/factory_eligibility.py"}


def _closure_paths(
    *seeds: str, scripts: Path = SCRIPTS, seed_unguarded_deferred: bool = False
) -> tuple[str, ...]:
    """Factory-relative paths in the import closure of staged entry points.

    Reuses the runtime-manifest derivation, limited to imports that execute
    when the staged module loads. With ``seed_unguarded_deferred`` it also
    follows lazy imports in the entry points themselves that no guard catches:
    the staged bundle runs those entries, so their unguarded lazy siblings are
    required too.
    """
    checkout = scripts == SCRIPTS
    sources = derive_sources(
        scripts,
        seeds,
        ELIGIBILITY_SOURCES if checkout else None,
        eligibility_dir=ROOT / "scripts" if checkout else None,
        import_time_only=True,
        seed_unguarded_deferred=seed_unguarded_deferred,
    )
    return tuple(sorted(relative.removeprefix("factory/") for relative in sources.values()))


def _sibling_paths(
    *seeds: str, scripts: Path = SCRIPTS, seed_unguarded_deferred: bool = False
) -> tuple[str, ...]:
    """Factory-relative sibling paths loaded by entry points at import time."""
    entries = {f".github/scripts/{seed}.py" for seed in seeds}
    return tuple(
        path
        for path in _closure_paths(
            *seeds, scripts=scripts, seed_unguarded_deferred=seed_unguarded_deferred
        )
        if path not in entries
    )


def _staging_block(script: str) -> str:
    content = script_text(SCRIPTS / script)
    return content.split("stage_trusted_review_controller() {", 1)[1].split("\n}", 1)[0]


def _staging_workers(entry_point: str | None = None) -> tuple[str, ...]:
    """Worker scripts that stage the trusted controller, optionally one entry."""
    workers = []
    for path in sorted(SCRIPTS.glob("*.sh")):
        content = script_text(path)
        if "stage_trusted_review_controller() {" not in content:
            continue
        staging = content.split("stage_trusted_review_controller() {", 1)[1].split("\n}", 1)[0]
        if entry_point is None or f".github/scripts/{entry_point} " in staging:
            workers.append(path.name)
    return tuple(workers)


def _unstaged_siblings(staging: str, siblings: tuple[str, ...]) -> tuple[str, ...]:
    """Expected siblings whose staging command is absent from ``staging``."""
    return tuple(sibling for sibling in siblings if f"{sibling} " not in staging)


def test_staged_worker_policy_imports_only_pinned_eligibility(tmp_path: Path) -> None:
    """The worker must not depend on /scripts or an untrusted PR worktree."""
    worker = script_text(ROOT / ".github/scripts/free-model-factory-worker.sh")
    assert 'cp scripts/factory_eligibility.py "$trusted_dir/factory_eligibility.py"' in worker

    staged = tmp_path / "trusted"
    staged.mkdir()
    expected = _sibling_paths("factory_work_policy")
    for script in _staging_workers("factory_work_policy.py"):
        text = script_text(SCRIPTS / script)
        for relative in expected:
            assert relative in text, (script, relative)
    for relative in _closure_paths("factory_work_policy"):
        shutil.copy2(ROOT / relative, staged / Path(relative).name)
    shutil.copy2(ROOT / "scripts/factory_eligibility.py", staged / "factory_eligibility.py")
    module = importlib.import_module("_rotisserie_native")
    shutil.copy2(module.__file__, staged)

    check = """
import pathlib
import sys
sys.path.insert(0, sys.argv[1])
import factory_work_policy
canonical = pathlib.Path(sys.argv[1], 'factory_eligibility.py').resolve()
assert pathlib.Path(factory_work_policy.eligibility.__file__).resolve() == canonical
assert pathlib.Path(factory_work_policy.eligibility._rotisserie_native.__file__).resolve().parent == canonical.parent
assert factory_work_policy.eligibility.is_manual_only('<!-- factory-execution:manual-only -->')
"""
    result = subprocess.run(
        [sys.executable, "-I", "-c", check, str(staged)],
        cwd=tmp_path,
        text=True,
        capture_output=True,
        check=False,
        timeout=20,
    )
    assert result.returncode == 0, result.stderr


def test_stage_does_not_copy_policy_from_pr_checkout() -> None:
    worker = script_text(ROOT / ".github/scripts/free-model-factory-worker.sh")
    staging = worker.split("stage_trusted_review_controller() {", 1)[1].split("\n}", 1)[0]
    assert staging.index('cp scripts/factory_eligibility.py') < staging.index('TRUSTED_REVIEW_CONTROLLER=')
    assert '[[ -z "${TRUSTED_REVIEW_CONTROLLER:-}" ]] || return 0' in staging


def test_dependency_merge_gate_modules_are_staged_from_trusted_main() -> None:
    """Both worker stages pin the dependency parser and closure module."""
    for name in ("free-model-factory-worker.sh", "free-model-factory-worker-primitives.sh"):
        content = script_text(ROOT / ".github/scripts" / name)
        staging = content.split("stage_trusted_review_controller() {", 1)[1].split("\n}", 1)[0]
        for dep in (
            ".github/scripts/factory_post_merge_closure.py",
            ".github/scripts/factory_implementation_delivery.py",
            "scripts/factory_eligibility.py",
        ):
            assert f"cp {dep} " in staging, (name, dep)


def test_closure_sibling_modules_are_staged_by_every_worker() -> None:
    """Workers stage the closure of the entry modules the trusted bundle runs.

    ``factory_partial_dispatch`` imports ``factory_partial_coverage`` lazily
    without a guard when the staged intake guard runs ``worker_mission``, so
    the derived closure follows that lazy import too. The entry modules
    themselves must also be staged by every worker.
    """
    entries = ("factory_partial_dispatch", "factory_post_merge_closure_github")
    expected = _closure_paths(*entries, seed_unguarded_deferred=True)
    assert ".github/scripts/factory_partial_dispatch.py" in expected
    assert ".github/scripts/factory_partial_coverage.py" in expected
    for name in _staging_workers():
        staging = _staging_block(name)
        for sibling in expected:
            assert f"{sibling} " in staging, (name, sibling)



def test_strict_review_history_dependency_is_staged_by_every_worker() -> None:
    """The trusted approval and carry imports must not fall back to PR code."""
    dependency = ".github/scripts/factory_strict_pagination.py"
    entries = ("factory_outside_approval", "factory_semantic_carry")
    assert dependency in _sibling_paths(*entries)
    workers = _staging_workers("factory_outside_approval.py")
    assert set(workers) == {
        "free-model-factory-worker.sh", "free-model-factory-worker-primitives.sh",
        "nvidia-factory-worker.sh", "omniroute-factory-worker.sh",
    }
    for name in workers:
        staging = _staging_block(name)
        assert f"{dependency} " in staging, name
        assert staging.index(dependency) < staging.index("TRUSTED_REVIEW_CONTROLLER="), name


def test_issue_reference_modules_are_staged_by_every_worker() -> None:
    """Acceptance/closure import shared reference modules from the trusted dir.

    Regression: PR #641 added factory_issue_references.py and
    factory_owner_provenance.py but trusted-controller staging omitted them,
    causing ModuleNotFoundError in CI Factory runtime 1.
    """
    for name in _staging_workers():
        staging = _staging_block(name)
        for dep in (
            "factory_issue_references.py",
            "factory_owner_provenance.py",
        ):
            assert f".github/scripts/{dep}" in staging, (name, dep)


def test_merge_guard_sibling_is_staged_by_every_worker() -> None:
    """The staged merge guard imports its siblings from its own directory."""
    for name in _staging_workers():
        staging = _staging_block(name)
        assert ".github/scripts/factory_deploy_dispatch.py " in staging, name
        assert ".github/scripts/factory_approval.py " in staging, name
        assert ".github/scripts/factory_merge_authority.py " in staging, name
        assert ".github/scripts/factory_approval_policy.py " in staging, name
        assert ".github/scripts/factory_approval_evidence.py " in staging, name
        assert ".github/scripts/factory_review_history.py " in staging, name
        assert ".github/scripts/factory_merge_independence.py " in staging, name


def test_review_check_gate_sibling_is_staged_by_every_worker() -> None:
    for name in _staging_workers():
        staging = _staging_block(name)
        for module in ("factory_review_controller_checks", "factory_quick_checks"):
            dependency = f".github/scripts/{module}.py"
            assert f"{dependency} " in staging, name
            assert staging.index(dependency) < staging.index("TRUSTED_REVIEW_CONTROLLER="), name


def test_main_health_policy_sibling_is_staged_by_every_worker(tmp_path: Path) -> None:
    """The staged main-health CLI must import its pure policy from its own dir."""
    for name in _staging_workers():
        staging = _staging_block(name)
        assert ".github/scripts/factory_main_health.py " in staging, name
        assert ".github/scripts/factory_main_health_policy.py " in staging, name

    staged = tmp_path / "trusted"
    staged.mkdir()
    for name in ("factory_main_health.py", "factory_main_health_policy.py"):
        shutil.copy2(ROOT / ".github/scripts" / name, staged / name)
    result = subprocess.run(
        [sys.executable, "-I", str(staged / "factory_main_health.py"), "--help"],
        cwd=tmp_path,
        text=True,
        capture_output=True,
        check=False,
        timeout=20,
    )
    assert result.returncode == 0, result.stderr
    assert "ensure-verification" in result.stdout


def test_work_policy_sibling_modules_are_staged_with_the_work_policy() -> None:
    """The staged work policy imports its sibling modules from the same directory."""
    expected = _sibling_paths("factory_work_policy")
    for name in _staging_workers("factory_work_policy.py"):
        staging = _staging_block(name)
        assert "cp .github/scripts/factory_work_policy.py " in staging, name
        assert "scripts/_rotisserie_native.abi3.so" in staging, name
        for sibling in expected:
            assert f"{sibling} " in staging, (name, sibling)


def test_checkpoint_handoff_stages_every_imported_module(tmp_path: Path) -> None:
    """The staged checkpoint helper must import only from its own trusted copy.

    Regression: the worker staged ``factory_checkpoint_handoff.py`` with
    ``factory_adopter`` and ``factory_crash`` only, so every checkpoint attempt
    died with ``ModuleNotFoundError: factory_issue_pr_guard`` and the model's
    unpushed work was never saved for the next attempt.
    """
    worker = script_text(ROOT / ".github/scripts/free-model-factory-worker.sh")
    staging = worker.split("stage_trusted_checkpoint_helper() {", 1)[1].split("\n}", 1)[0]
    bundle = (
        "factory_checkpoint_handoff.py",
        "factory_adopter.py",
        "factory_crash.py",
        "factory_issue_pr_guard.py",
        "factory_lease_first.py",
    )
    for name in bundle:
        assert f".github/scripts/{name}" in staging, name

    staged = tmp_path / "trusted"
    staged.mkdir()
    for name in bundle:
        shutil.copy2(ROOT / ".github/scripts" / name, staged / name)
    check = "import sys; sys.path.insert(0, sys.argv[1]); import factory_checkpoint_handoff"
    result = subprocess.run(
        [sys.executable, "-I", "-c", check, str(staged)],
        cwd=tmp_path,
        text=True,
        capture_output=True,
        check=False,
        timeout=20,
        env={**os.environ, "ROTISSERIE_CONFIG": str(ROOT / "tests/fixtures/adopter/config.toml")},
    )
    assert result.returncode == 0, result.stderr


def test_staged_review_controller_starts_without_source_checkout(tmp_path: Path) -> None:
    """The staged review controller must load its implementation-delivery helper.

    Regression for #4104 (Greptile PR #4050, 6 open P1s): before #4050 the
    trusted staging copied the controller without
    ``factory_implementation_delivery.py``, so the staged controller died at
    import with ``ModuleNotFoundError`` and no factory command could start.
    Copy exactly the bundle both worker wrappers stage and prove the staged
    controller starts in isolation from the source checkout.
    """
    staged = tmp_path / "trusted"
    staged.mkdir()
    bundle = (
        ".github/scripts/factory-review-controller.py",
        ".github/scripts/factory_review_controller_checks.py",
        ".github/scripts/factory_quick_checks.py",
        ".github/scripts/factory_adopter.py",
        ".github/scripts/factory_review_policy.py",
        ".github/scripts/factory_model_trailer.py",
        ".github/scripts/factory_review_exclusion.py",
        ".github/scripts/factory_self_review_allowance.py",
        ".github/scripts/factory_gh_budget.py",
        ".github/scripts/factory_outside_approval.py",
        ".github/scripts/factory_semantic_carry.py",
        ".github/scripts/factory_strict_pagination.py",
        ".github/scripts/factory_semantic_carry_rules.py",
        ".github/scripts/factory_outside_verdict.py",
        ".github/scripts/factory_issue_acceptance.py",
        ".github/scripts/factory_acceptance_criteria.py",
        ".github/scripts/factory_issue_references.py",
        ".github/scripts/factory_owner_provenance.py",
        ".github/scripts/factory_acceptance_escalation.py",
        ".github/scripts/factory_implementation_delivery.py",
        ".github/scripts/factory_post_merge_closure.py",
        ".github/scripts/factory_post_merge_closure_policy.py",
        ".github/scripts/factory_post_merge_closure_github.py",
        ".github/scripts/factory_merge_linkage.py",
        ".github/scripts/factory_partial_coverage.py",
        ".github/scripts/factory_partial_dispatch.py",
        ".github/scripts/factory_partial_reconciliation.py",
        ".github/scripts/factory_self_heal.py",
        ".github/scripts/factory_self_heal_rules.py",
        ".github/scripts/factory_verification_contract.py",
        ".github/scripts/factory_verification_evidence.py",
        ".github/scripts/factory_merge_guard.py",
        ".github/scripts/factory_merge_authority.py",
        ".github/scripts/factory_deploy_dispatch.py",
        ".github/scripts/factory_approval.py",
        ".github/scripts/factory_approval_policy.py",
        ".github/scripts/factory_approval_evidence.py",
        ".github/scripts/factory_review_history.py",
        ".github/scripts/factory_merge_independence.py",
        ".github/scripts/factory_review_findings.py",
        ".github/scripts/factory_review_blockers.py",
        ".github/scripts/factory_review_line_gate.py",
        ".github/scripts/factory_review_lease.py",
        ".github/scripts/factory_worker_slots.py",
        ".github/scripts/factory_provider_registry.py",
        ".github/scripts/factory_work_policy.py",
        *_sibling_paths("factory_work_policy"),
        ".github/scripts/factory_fork_control.py",
        ".github/scripts/factory_crash.py",
        "scripts/factory_eligibility.py",
    )
    for relative in bundle:
        shutil.copy2(ROOT / relative, staged / Path(relative).name)

    result = subprocess.run(
        [sys.executable, "-I", str(staged / "factory-review-controller.py"), "--help"],
        cwd=tmp_path,
        text=True,
        capture_output=True,
        check=False,
        timeout=20,
    )
    assert result.returncode == 0, result.stderr
    assert "review" in result.stdout
    assert "gates" in result.stdout


def _issue_mission_line(name: str) -> str:
    for line in script_text(ROOT / ".github/scripts" / name).splitlines():
        if "factory_issue_intake_guard.py" in line and "issue-mission" in line:
            return line.strip()
    raise AssertionError(f"{name} has no issue-mission line")


def _run_issue_mission(
    tmp_path: Path, name: str, guard_status: int
) -> subprocess.CompletedProcess[str]:
    """Run one worker's real issue-mission line against a trusted and a branch guard."""
    line = _issue_mission_line(name)
    trusted = tmp_path / "trusted"
    branch = tmp_path / "branch/.github/scripts"
    trusted.mkdir()
    branch.mkdir(parents=True)
    marker = tmp_path / "ran"
    (trusted / "factory_issue_intake_guard.py").write_text(
        "import pathlib, sys\n"
        f"pathlib.Path({str(marker)!r}).write_text('trusted ' + ' '.join(sys.argv[1:]))\n"
        f"raise SystemExit({guard_status})\n"
    )
    (branch / "factory_issue_intake_guard.py").write_text(
        f"import pathlib\npathlib.Path({str(marker)!r}).write_text('branch')\n"
    )
    script = (
        "record_terminal_outcome() { printf '%s\\t%s\\n' \"$1\" \"$2\" > \"$OUTCOME\"; }\n"
        f'OUTCOME="{tmp_path}/outcome"\n'
        f'TRUSTED_REVIEW_CONTROLLER="{trusted}/factory-review-controller.py"\n'
        "GITHUB_REPOSITORY=owner/project\n"
        "run_mission() {\n"
        "  local number=8 mission\n"
        f"  {line}\n"
        "  printf '%s' \"$mission\"\n"
        "}\n"
        "run_mission\n"
    )
    return subprocess.run(
        ["bash", "-c", script], cwd=tmp_path / "branch", text=True, capture_output=True, check=False
    )


def test_issue_mission_executes_the_staged_guard_not_the_branch_copy(tmp_path: Path) -> None:
    """A pre-PR issue branch lacks issue-mission; only the trusted copy may run."""
    for name in ("free-model-factory-worker.sh", "free-model-factory-worker-primitives.sh"):
        case = tmp_path / name
        case.mkdir()
        result = _run_issue_mission(case, name, 0)
        assert result.returncode == 0, (name, result.stderr)
        assert (case / "ran").read_text().startswith("trusted issue-mission 8"), name


def test_stale_reconciliation_releases_instead_of_failing_over(tmp_path: Path) -> None:
    """Exit 75 turns a stale assignment into a provider failure and fleet failover."""
    for name in ("free-model-factory-worker.sh", "free-model-factory-worker-primitives.sh"):
        case = tmp_path / name
        case.mkdir()
        result = _run_issue_mission(case, name, 3)
        assert result.returncode != 0, name
        assert result.returncode != 75, name
        outcome = (case / "outcome").read_text()
        assert outcome.startswith("control_plane_failure\t"), (name, outcome)
        assert "reacquire" in outcome, (name, outcome)


def test_intake_guard_is_staged_and_never_invoked_from_the_branch() -> None:
    primitives = script_text(ROOT / ".github/scripts/free-model-factory-worker-primitives.sh")
    staging = primitives.split("stage_trusted_review_controller() {", 1)[1].split("\n}", 1)[0]
    assert ".github/scripts/factory_issue_intake_guard.py " in staging
    for name in ("free-model-factory-worker.sh", "free-model-factory-worker-primitives.sh"):
        content = script_text(ROOT / ".github/scripts" / name)
        assert ".github/scripts/factory_issue_intake_guard.py issue-mission" not in content, name


def test_new_sibling_in_fixture_entry_closure_needs_no_expected_set_edit(tmp_path: Path) -> None:
    """A new sibling in a fixture entry point's closure is covered automatically."""
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    entry = scripts / "factory_fixture_entry.py"
    entry.write_text("import factory_fixture_sibling\n", encoding="utf-8")
    (scripts / "factory_fixture_sibling.py").write_text("VALUE = 1\n", encoding="utf-8")
    assert _sibling_paths("factory_fixture_entry", scripts=scripts) == (
        ".github/scripts/factory_fixture_sibling.py",
    )

    # Add a new module to the fixture entry point's import closure. No test
    # expectation list changes; the derived set now requires the new sibling.
    (scripts / "factory_fixture_new_sibling.py").write_text("VALUE = 2\n", encoding="utf-8")
    entry.write_text(
        "import factory_fixture_sibling\nimport factory_fixture_new_sibling\n",
        encoding="utf-8",
    )
    expected = _sibling_paths("factory_fixture_entry", scripts=scripts)
    assert expected == (
        ".github/scripts/factory_fixture_new_sibling.py",
        ".github/scripts/factory_fixture_sibling.py",
    )
    old_staging = 'cp .github/scripts/factory_fixture_sibling.py "$trusted_dir/"'
    assert _unstaged_siblings(old_staging, expected) == (
        ".github/scripts/factory_fixture_new_sibling.py",
    )
    new_staging = (
        'cp .github/scripts/factory_fixture_sibling.py '
        '.github/scripts/factory_fixture_new_sibling.py "$trusted_dir/"'
    )
    assert _unstaged_siblings(new_staging, expected) == ()

    # The derivation follows unguarded lazy imports in the entry point itself,
    # and ignores lazy imports guarded as optional.
    (scripts / "factory_fixture_lazy.py").write_text("VALUE = 3\n", encoding="utf-8")
    (scripts / "factory_fixture_optional.py").write_text("VALUE = 4\n", encoding="utf-8")
    entry.write_text(
        "import factory_fixture_sibling\n"
        "def run():\n"
        "    import factory_fixture_lazy\n"
        "    try:\n"
        "        import factory_fixture_optional\n"
        "    except ImportError:\n"
        "        pass\n",
        encoding="utf-8",
    )
    lazy = _closure_paths(
        "factory_fixture_entry", scripts=scripts, seed_unguarded_deferred=True
    )
    assert ".github/scripts/factory_fixture_lazy.py" in lazy
    assert ".github/scripts/factory_fixture_sibling.py" in lazy
    assert ".github/scripts/factory_fixture_optional.py" not in lazy
