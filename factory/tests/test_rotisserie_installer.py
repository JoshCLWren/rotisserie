"""Installed adopter workflows run the pinned Rotisserie factory runtime."""

from __future__ import annotations

import importlib.util
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

FACTORY = Path(__file__).resolve().parents[1]
REUSABLE = FACTORY.parent / ".github" / "workflows"
SPEC = importlib.util.spec_from_file_location(
    "rotisserie_install", FACTORY / "install" / "install.py"
)
assert SPEC and SPEC.loader
install = importlib.util.module_from_spec(SPEC)
sys.modules["rotisserie_install"] = install
SPEC.loader.exec_module(install)

REF = "a" * 40
OVERLAY_PATHS = (FACTORY / "install" / "overlay-paths.txt").read_text().split()

def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "commit.gpgsign=false", *args],
        cwd=repo,
        check=True,
        text=True,
        capture_output=True,
    ).stdout

def _load(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8"))

def _triggers(workflow: dict) -> dict:
    return workflow.get("on", workflow.get(True)) or {}
CALLERS = sorted((FACTORY / "install" / "callers").glob("*.yml"))
# Rotisserie's own repository installs no adopter caller, so its label claim
# reusable workflow also answers the caller's claim events and accepts a
# read-only direct dispatch, as does the external frontier (self-dogfood, #233).
SELF_TRIGGERED = {
    "rotisserie-external-frontier.yml": {"workflow_dispatch"},
    "rotisserie-label-claim.yml": {
        "workflow_dispatch",
        "issues",
        "pull_request_target",
        "issue_comment",
    }
}
LEVEL = {"none": 0, "read": 1, "write": 2}
# A called workflow may request cache writes these triggers would not grant.
LOW_TRUST = {
    "workflow_run",
    "issues",
    "issue_comment",
    "pull_request_target",
    "pull_request_review",
    "pull_request_review_comment",
}
def _job_permissions(reusable: dict) -> list[dict]:
    blocks = [reusable.get("permissions") or {}]
    for job in reusable["jobs"].values():
        blocks.append(job.get("permissions") or {})
        local = str(job.get("uses", ""))
        if local.startswith("./.github/workflows/"):
            blocks.extend(_job_permissions(_load(REUSABLE / Path(local).name)))
    return blocks
# NEON_API_KEY stays declared in store workflows until adopters re-run the
# installer, so old callers fail closed; new callers never pass it there.
TRANSITIONAL = "Kept until every adopter re-runs the installer"
# OPENROUTER_JEV_API_KEY stays declared until existing adopter callers stop
# passing it; the installer no longer wires it into the merge drain.
CALLER_TRANSITIONAL = "Accepted but unused until every adopter caller stops passing it"
TRANSITIONAL_SECRETS = {
    TRANSITIONAL: {"NEON_API_KEY"},
    CALLER_TRANSITIONAL: {"OPENROUTER_JEV_API_KEY"},
}
def _discard_transitional(secrets: set[str], text: str) -> set[str]:
    for marker, names in TRANSITIONAL_SECRETS.items():
        if marker in text:
            secrets -= names
    return secrets
def _secrets_used(name: str) -> set[str]:
    text = (REUSABLE / name).read_text(encoding="utf-8")
    used = set(re.findall(r"secrets\.([A-Z0-9_]+)", text)) - {"GITHUB_TOKEN"}
    _discard_transitional(used, text)
    for local in re.findall(r"uses: \./\.github/workflows/(\S+)", text):
        used |= _secrets_used(local)
    return used
@pytest.mark.parametrize("caller", CALLERS, ids=lambda p: p.name)
def test_caller_is_thin_and_matches_its_reusable_workflow(caller: Path) -> None:
    workflow = _load(caller)
    assert set(workflow) - {"name", "run-name", True, "permissions", "concurrency", "jobs"} == set()
    assert list(workflow["jobs"]) == ["rotisserie"]
    job = workflow["jobs"]["rotisserie"]
    assert set(job) <= {"cache-mode", "uses", "with", "secrets"}
    if set(_triggers(workflow)) & LOW_TRUST:
        assert job["cache-mode"] == "read"
    assert job["uses"] == f"JoshCLWren/rotisserie/.github/workflows/{caller.name}@main"
    reusable = _load(REUSABLE / caller.name)
    extra = SELF_TRIGGERED.get(caller.name, set())
    assert set(_triggers(reusable)) == {"workflow_call"} | extra
    call = _triggers(reusable)["workflow_call"] or {}
    dispatch = _triggers(workflow).get("workflow_dispatch") or {}
    assert (
        set(job.get("with") or {})
        == set(call.get("inputs") or {})
        == set(dispatch.get("inputs") or {})
    )
    for name, value in (job.get("with") or {}).items():
        kind = dispatch["inputs"][name].get("type", "string")
        assert call["inputs"][name]["type"] == ("boolean" if kind == "boolean" else "string")
        suffix = " == true }}" if kind == "boolean" else " }}"
        assert value == f"${{{{ inputs.{name}{suffix}"
    declared = set(call.get("secrets") or {})
    _discard_transitional(declared, (REUSABLE / caller.name).read_text(encoding="utf-8"))
    assert declared == _secrets_used(caller.name)
    assert job.get("secrets", {}) == {name: f"${{{{ secrets.{name} }}}}" for name in declared}
    granted = workflow["permissions"]
    for block in _job_permissions(reusable):
        for scope, level in block.items():
            assert LEVEL[granted.get(scope, "none")] >= LEVEL[level], (scope, level)
    assert "concurrency" not in reusable and "run-name" not in reusable
def test_every_reusable_factory_workflow_has_a_caller_or_a_local_caller() -> None:
    reusable = {path.name for path in REUSABLE.glob("*.yml")} - {"ci.yml", "canary-merge.yml"}
    called_locally = {
        Path(match).name
        for path in REUSABLE.glob("*.yml")
        for match in re.findall(r"uses: \./(\.github/workflows/\S+)", path.read_text())
    }
    assert reusable == {path.name for path in CALLERS} | called_locally

BOOTSTRAP_ACTION = FACTORY / ".github" / "actions" / "factory-runtime-bootstrap" / "action.yml"
BOOTSTRAP_INPUTS = {"python", "python-version", "overlay", "runtime-path", "overlay-target"}


def _is_runtime_checkout(step: dict) -> bool:
    options = step.get("with") or {}
    return (
        str(step.get("uses", "")).startswith("actions/checkout")
        and options.get("repository") == "${{ job.workflow_repository }}"
        and str(options.get("path", "")).endswith(".rotisserie/runtime")
    )


def _is_bootstrap(step: dict) -> bool:
    return str(step.get("uses", "")).endswith(
        "/factory/.github/actions/factory-runtime-bootstrap"
    )


@pytest.mark.parametrize(
    "reusable",
    sorted(set(REUSABLE.glob("*.yml")) - {REUSABLE / "ci.yml", REUSABLE / "canary-merge.yml"}),
    ids=lambda p: p.name,
)
def test_every_runtime_checkout_is_followed_by_the_bootstrap_composite(reusable: Path) -> None:
    composite = _load(BOOTSTRAP_ACTION)["runs"]["steps"]
    assert [step["name"] for step in composite] == [
        "Set up factory Python",
        "Overlay Rotisserie factory runtime",
    ]
    python_step, overlay_step = composite
    assert python_step["uses"] == "actions/setup-python@v7"
    assert python_step["with"]["python-version"] == "${{ inputs.python-version }}"
    assert python_step["if"] == "${{ inputs.python == 'true' }}"
    assert overlay_step["shell"] == "bash"
    assert "factory/install/overlay.sh" in overlay_step["run"]
    assert overlay_step["if"] == "${{ inputs.overlay == 'true' }}"

    for job, spec in _load(reusable)["jobs"].items():
        steps = spec.get("steps") or []
        python_points = [
            i for i, s in enumerate(steps) if "setup-python" in str(s.get("uses", ""))
        ]
        for i, s in enumerate(steps):
            if _is_bootstrap(s) and str((s.get("with") or {}).get("python", "true")) == "true":
                python_points.append(i)
        python = min(python_points) if python_points else None
        for index, step in enumerate(steps):
            run = str(step.get("run", ""))
            if python is None or index < python:
                assert not re.search(r"\bpython3?\b", run), job
                assert not str(step.get("uses", "")).startswith("./"), job
            if _is_bootstrap(step):
                assert index > 0 and _is_runtime_checkout(steps[index - 1]), job
            assert "setup-python" not in str(step.get("uses", "")) or str(
                step["with"]["python-version"]
            ) == "3.14", job
            options = step.get("with") or {}
            if str(step.get("uses", "")).startswith("actions/checkout") and _is_runtime_checkout(
                step
            ):
                runtime_path = options["path"]
                assert options["ref"] == "${{ job.workflow_sha }}", job
                assert options["persist-credentials"] is False, job
                assert "secrets." not in str(step), job
                bootstrap = steps[index + 1]
                assert _is_bootstrap(bootstrap), job
                assert bootstrap["uses"] == (
                    f"./{runtime_path}/factory/.github/actions/factory-runtime-bootstrap"
                ), job
                assert bootstrap.get("if") == step.get("if"), job
                inputs = bootstrap.get("with") or {}
                assert set(inputs) <= BOOTSTRAP_INPUTS, job
                assert inputs.get("runtime-path", ".rotisserie/runtime") == runtime_path, job
                expected_target = (
                    "."
                    if runtime_path == ".rotisserie/runtime"
                    else runtime_path.removesuffix("/.rotisserie/runtime")
                )
                assert inputs.get("overlay-target", ".") == expected_target, job
                assert inputs.get("python-version", "3.14") == "3.14", job
                continue
            if not str(step.get("uses", "")).startswith("actions/checkout") or options.get(
                "repository"
            ) not in (None, "${{ github.repository }}"):
                continue
            runtime = steps[index + 1]
            assert _is_runtime_checkout(runtime), job
            assert runtime.get("if") == step.get("if"), job
def test_render_points_the_caller_at_the_source_and_ref() -> None:
    caller = (FACTORY / "install" / "callers" / "factory-ready-merge-drain.yml").read_text()
    rendered = install.render(caller, source="example/rotisserie", ref=REF)
    assert f"uses: example/rotisserie/.github/workflows/factory-ready-merge-drain.yml@{REF}" in (
        rendered
    )
    assert (
        rendered.replace(
            f"example/rotisserie/.github/workflows/factory-ready-merge-drain.yml@{REF}",
            "JoshCLWren/rotisserie/.github/workflows/factory-ready-merge-drain.yml@main",
        )
        == caller
    )
def test_ref_tracks_a_branch_or_pins_an_exact_commit() -> None:
    caller = CALLERS[0].read_text()
    for ref in ("main", "a" * 40):
        assert f"@{ref}" in install.render(caller, source="example/rotisserie", ref=ref)
    for bad in ("", "-main", "main branch", "main..evil", "ref;rm"):
        with pytest.raises(install.InstallError):
            install.render(caller, source="example/rotisserie", ref=bad)
    with pytest.raises(install.InstallError):
        install.render(caller, source="bad source", ref="main")
def test_installer_tracks_main_by_default() -> None:
    assert install.DEFAULT_REF == "main"
def test_overlay_never_ships_adopter_state_or_adopter_docs() -> None:
    forbidden = (
        ".github/factory-quota-pauses.json",
        ".github/factory-rotisserie-control.json",
        ".github/factory-source-budgets.json",
        ".github/factory-worker-github-apps.json",
        ".github/factory-worker-github-apps.md",
        ".github/NON_FACTORY_ACTIONS_PAUSED",
        "FACTORY_GATE_READY",
        "docs/ISSUE_EXECUTION_PROTOCOL.md",
        "docs/PRODUCT_ACCEPTANCE_PROTOCOL.md",
        ".rotisserie/config.toml",
        ".github/actions/fork-ci-toolchain",
    )
    assert not set(forbidden) & {path.rstrip("/") for path in OVERLAY_PATHS}
    assert all(not path.startswith(".github/workflows/") for path in OVERLAY_PATHS)
    assert all((FACTORY / path.rstrip("/")).exists() for path in OVERLAY_PATHS)
def _adopter(tmp_path: Path) -> Path:
    repo = tmp_path / "adopter"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / ".rotisserie").mkdir()
    (repo / ".rotisserie" / "config.toml").write_text('[repository]\nowner = "o"\nname = "r"\n')
    _git(repo, "add", ".")
    _git(repo, "-c", "user.email=t@example.com", "-c", "user.name=t", "commit", "-qm", "init")
    runtime = repo / ".rotisserie" / "runtime" / "factory"
    shutil.copytree(
        FACTORY, runtime, ignore=shutil.ignore_patterns(".venv", "__pycache__", "tests", "target")
    )
    return repo
def test_overlay_is_invisible_to_git_and_exports_runtime_paths(tmp_path: Path) -> None:
    repo = _adopter(tmp_path)
    env_file = tmp_path / "github_env"
    subprocess.run(
        ["bash", ".rotisserie/runtime/factory/install/overlay.sh", "."],
        cwd=repo,
        check=True,
        env={
            **os.environ,
            "GITHUB_ENV": str(env_file),
            "CARGO_TARGET_DIR": str(FACTORY / "native" / "target"),
        },
    )
    assert (repo / ".github" / "scripts" / "factory_checkpoint_handoff.py").is_file()
    # Exact-path shipping pin for the model-reset workflow script: this runs
    # the real overlay.sh expansion against the dummy adopter tree, so the
    # pin fails if overlay.sh stops expanding .github/scripts/.
    assert (repo / ".github" / "scripts" / "factory_turso_model_reset.py").is_file()
    subprocess.run(
        [sys.executable, "-c", "import _rotisserie_native; print(_rotisserie_native.__file__)"],
        cwd=repo / "scripts",
        check=True,
        capture_output=True,
        text=True,
    )
    assert (repo / "scripts" / "_rotisserie_native.abi3.so").is_file()
    assert _git(repo, "status", "--porcelain", "--untracked-files=all") == ""
    _git(repo, "add", "-A")
    assert _git(repo, "diff", "--cached", "--name-only") == ""
    exported = env_file.read_text()
    assert f"ROTISSERIE_FACTORY_ROOT={repo / '.rotisserie/runtime/factory'}" in exported
    assert f"ROTISSERIE_CONFIG={repo / '.rotisserie/config.toml'}" in exported
def test_overlay_ships_new_dummy_script_without_registry_edit(tmp_path: Path) -> None:
    """A new script under .github/scripts/ overlays with no list edit."""
    repo = _adopter(tmp_path)
    dummy = repo / ".rotisserie/runtime/factory/.github/scripts/factory_dummy_overlay.py"
    dummy.write_text("# dummy overlay script\n", encoding="utf-8")
    # A new module in a one-level module directory beside an entry script
    # (the split-monolith layout) ships the same way.
    worker_modules = (
        repo / ".rotisserie/runtime/factory/.github/scripts/free-model-factory-worker"
    )
    module = worker_modules / "factory_dummy_module.sh"
    module.parent.mkdir(parents=True, exist_ok=True)
    module.write_text("# dummy overlay module\n", encoding="utf-8")
    env_file = tmp_path / "github_env"
    subprocess.run(
        ["bash", ".rotisserie/runtime/factory/install/overlay.sh", "."],
        cwd=repo,
        check=True,
        env={
            **os.environ,
            "GITHUB_ENV": str(env_file),
            "CARGO_TARGET_DIR": str(FACTORY / "native" / "target"),
        },
    )
    assert (repo / ".github/scripts/factory_dummy_overlay.py").is_file()
    assert (
        repo / ".github/scripts/free-model-factory-worker/factory_dummy_module.sh"
    ).is_file()
    # The split entry scripts and their module directories ship too.
    assert (repo / ".github/scripts/free-model-factory-worker-primitives.sh").is_file()
    assert (
        repo / ".github/scripts/free-model-factory-worker-primitives/01-claim.sh"
    ).is_file()
    assert (repo / "scripts/opencode-factory-heartbeat.sh").is_file()
    assert (repo / "scripts/opencode-factory-heartbeat/01-cli.sh").is_file()
def _run_overlay(repo: Path, tmp_path: Path) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "GITHUB_ENV": str(tmp_path / "github_env"),
           "CARGO_TARGET_DIR": str(FACTORY / "native" / "target")}
    return subprocess.run(
        ["bash", ".rotisserie/runtime/factory/install/overlay.sh", "."],
        cwd=repo, text=True, capture_output=True, env=env,
    )
def test_overlay_prunes_retired_owned_modules_on_reinstall(tmp_path: Path) -> None:
    """Repeat installs remove modules the installer owned but source retired."""
    repo = _adopter(tmp_path)
    runtime = repo / ".rotisserie/runtime/factory/.github/scripts"
    retired_src = runtime / "free-model-factory-worker-primitives/99-retired-dummy.sh"
    retired_src.write_text("retired_dummy_function() { :; }\n", encoding="utf-8")
    assert _run_overlay(repo, tmp_path).returncode == 0
    adopter_module = repo / ".github/scripts/free-model-factory-worker-primitives"
    adopter_module = adopter_module / "99-retired-dummy.sh"
    assert adopter_module.is_file()
    # A user-added file the installer never owned must survive reconciliation.
    user_added = adopter_module.with_name("98-user-added.sh")
    user_added.write_text("# adopter-owned; the installer never shipped it\n", encoding="utf-8")
    _git(repo, "add", ".github/scripts/free-model-factory-worker-primitives/98-user-added.sh")
    _git(repo, "-c", "user.email=t@example.com", "-c", "user.name=t", "commit", "-qm", "user module")
    retired_src.unlink()
    assert _run_overlay(repo, tmp_path).returncode == 0
    assert not adopter_module.exists()
    assert user_added.is_file()
    probe_env = {**os.environ, "FACTORY_WORKER": "1", "FACTORY_SOURCE": "nvidia",
                 "FACTORY_MODEL": "x", "FACTORY_RUNTIME_MODEL": "nvidia/x",
                 "GITHUB_REPOSITORY": "o/r"}
    probe = subprocess.run(
        ["bash", "-c",
         "source <(sed '/^ensure_owner_label$/,$d' "
         ".github/scripts/free-model-factory-worker-primitives.sh); "
         "declare -F retired_dummy_function >/dev/null && echo PRESENT || echo ABSENT"],
        cwd=repo, env=probe_env, text=True, capture_output=True,
    )
    assert probe.returncode == 0, probe.stderr
    assert "ABSENT" in probe.stdout
def _tree_snapshot(repo: Path) -> dict[str, str]:
    import hashlib
    paths = [p for p in repo.rglob("*") if p.is_file() and ".git" not in p.relative_to(repo).parts]
    paths += [repo / ".git/info/overlay-modules.txt", repo / ".git/info/exclude"]
    return {str(p.relative_to(repo)): hashlib.sha256(p.read_bytes()).hexdigest() for p in paths}
def test_overlay_refuses_before_touching_destination_on_tracked_conflicts(tmp_path: Path) -> None:
    """Preflight: tracked conflicts refuse before any copy, prune, or record change."""
    repo = _adopter(tmp_path)
    runtime = repo / ".rotisserie/runtime/factory/.github/scripts/free-model-factory-worker-primitives"
    for name in ("99-retired-a.sh", "98-retired-b.sh", "97-tracked-conflict.sh"):
        (runtime / name).write_text(f"{name}() {{ :; }}\n", encoding="utf-8")
    assert _run_overlay(repo, tmp_path).returncode == 0
    tracked = repo / ".github/scripts/free-model-factory-worker-primitives/97-tracked-conflict.sh"
    _git(repo, "add", "-f", ".github/scripts/free-model-factory-worker-primitives/97-tracked-conflict.sh")
    _git(repo, "-c", "user.email=t@example.com", "-c", "user.name=t", "commit", "-qm", "adopted module")
    for name in ("99-retired-a.sh", "98-retired-b.sh", "97-tracked-conflict.sh"):
        (runtime / name).unlink()
    before = _tree_snapshot(repo)
    result = _run_overlay(repo, tmp_path)
    assert result.returncode == 1
    assert ".github/scripts/free-model-factory-worker-primitives/97-tracked-conflict.sh" in result.stderr
    assert _tree_snapshot(repo) == before
def test_overlay_record_publishes_only_after_verified_install(tmp_path: Path) -> None:
    """A failed install must leave the previous successful record byte-identical."""
    repo = _adopter(tmp_path)
    assert _run_overlay(repo, tmp_path).returncode == 0
    record = repo / ".git/info/overlay-modules.txt"
    published = record.read_bytes()
    runtime = repo / ".rotisserie/runtime/factory/.github/scripts/free-model-factory-worker"
    (runtime / "99-new-dummy.sh").write_text("# shipped by the failing install\n", encoding="utf-8")
    # Force the final visibility verification to fail with an untracked file.
    junk = repo / ".github/scripts/zz-visible-junk.txt"
    junk.write_text("junk\n", encoding="utf-8")
    result = _run_overlay(repo, tmp_path)
    assert result.returncode == 1
    assert "visible to git" in result.stderr
    assert record.read_bytes() == published
    # Third install after upstream removes the copied-but-unrecorded module:
    # the leftover must be pruned, and the record returns to the A bytes.
    junk.unlink()
    (runtime / "99-new-dummy.sh").unlink()
    assert _run_overlay(repo, tmp_path).returncode == 0
    assert not (repo / ".github/scripts/free-model-factory-worker/99-new-dummy.sh").exists()
    assert record.read_bytes() == published
def test_overlay_rejects_unexpected_script_shapes(tmp_path: Path) -> None:
    """Stray files and a missing scripts directory fail the overlay loudly."""
    repo = _adopter(tmp_path)
    stray = repo / ".rotisserie/runtime/factory/.github/scripts/stray-fixture.bak"
    stray.write_text("not a shipped shape\n", encoding="utf-8")
    result = subprocess.run(
        ["bash", ".rotisserie/runtime/factory/install/overlay.sh", "."],
        cwd=repo,
        text=True,
        capture_output=True,
        env={"PATH": "/usr/bin:/bin"},
    )
    assert result.returncode != 0
    assert "stray-fixture.bak" in result.stderr
    second = tmp_path / "second"
    second.mkdir()
    repo2 = _adopter(second)
    shutil.rmtree(repo2 / ".rotisserie/runtime/factory/.github/scripts")
    result = subprocess.run(
        ["bash", ".rotisserie/runtime/factory/install/overlay.sh", "."],
        cwd=repo2,
        text=True,
        capture_output=True,
        env={"PATH": "/usr/bin:/bin"},
    )
    assert result.returncode != 0
    assert "missing scripts directory" in result.stderr
def test_overlay_refuses_an_adopter_that_still_tracks_factory_code(tmp_path: Path) -> None:
    repo = _adopter(tmp_path)
    tracked = repo / ".github" / "scripts" / "factory_checkpoint_handoff.py"
    tracked.parent.mkdir(parents=True)
    tracked.write_text("adopter copy\n")
    _git(repo, "add", ".github")
    _git(
        repo, "-c", "user.email=t@example.com", "-c", "user.name=t", "commit", "-qm", "old factory"
    )
    result = subprocess.run(
        ["bash", ".rotisserie/runtime/factory/install/overlay.sh", "."],
        cwd=repo,
        text=True,
        capture_output=True,
        env={"PATH": "/usr/bin:/bin"},
    )
    assert result.returncode == 1
    assert ".github/scripts/factory_checkpoint_handoff.py" in result.stderr
    assert tracked.read_text() == "adopter copy\n"
def test_overlay_first_install_refusal_leaves_exclude_and_record_untouched(tmp_path: Path) -> None:
    """A refused first install appends nothing to .git/info/exclude and creates no record."""
    repo = _adopter(tmp_path)
    tracked = repo / ".github/scripts/free-model-factory-worker-primitives/01-claim.sh"
    tracked.parent.mkdir(parents=True)
    tracked.write_text("adopter copy\n")
    _git(repo, "add", ".github")
    _git(repo, "-c", "user.email=t@example.com", "-c", "user.name=t", "commit", "-qm", "old factory")
    exclude = repo / ".git/info/exclude"
    before = exclude.read_bytes()
    result = _run_overlay(repo, tmp_path)
    assert result.returncode == 1
    assert ".github/scripts/free-model-factory-worker-primitives/01-claim.sh" in result.stderr
    assert tracked.read_text() == "adopter copy\n"
    assert exclude.read_bytes() == before
    assert not (repo / ".git/info/overlay-modules.txt").exists()
def test_install_writes_callers_under_their_own_names(tmp_path: Path) -> None:
    repo = tmp_path / "adopter"
    repo.mkdir()
    _git(repo, "init", "-q")
    written, removed = install.install(
        repo, source="example/rotisserie", ref=REF, names=["factory-ready-merge-drain.yml"]
    )
    assert written == [repo / ".github" / "workflows" / "factory-ready-merge-drain.yml"]
    assert removed == []
    with pytest.raises(install.InstallError):
        install.install(repo, source="example/rotisserie", ref=REF, names=["missing.yml"])

def test_full_install_writes_every_caller_and_removes_retired_files(tmp_path: Path) -> None:
    repo = tmp_path / "adopter"
    workflows = repo / ".github" / "workflows"
    workflows.mkdir(parents=True)
    _git(repo, "init", "-q")
    (workflows / "free-model-factory-run.yml").write_text("old\n")
    (workflows / "factory-completion-drain.yml").write_text("old\n")
    (workflows / "deploy-production.yml").write_text("adopter\n")
    written, removed = install.install(repo, source="example/rotisserie", ref=REF)
    assert {path.name for path in written} == {path.name for path in CALLERS}
    assert removed == [
        workflows / "factory-completion-drain.yml",
        workflows / "free-model-factory-run.yml",
    ]
    assert (workflows / "deploy-production.yml").read_text() == "adopter\n"

def test_every_factory_script_is_overlaid() -> None:
    listed = {path.rstrip("/") for path in OVERLAY_PATHS}
    scripts = [
        path
        for path in (FACTORY / ".github" / "scripts").iterdir()
        if path.is_file() and not path.name.startswith("test_") and ".test." not in path.name
    ]
    missing = sorted(
        f".github/scripts/{path.name}"
        for path in scripts
        if f".github/scripts/{path.name}" not in listed and ".github/scripts" not in listed
    )
    assert missing == []

ADOPTER_OWNED_DOCS = (
    "docs/AUTONOMOUS_FACTORY_POLICY.md",
    "docs/CHATGPT_FACTORY_PROMPT.md",
    "docs/FACTORY_GITHUB_VISIBILITY.md",
    "docs/RUST_FACTORY_ENDPOINT_PATTERN.md",
    "prompts/agent-next-task.md",
    "scripts/check-autonomous-factory-policy.py",
)

def test_overlay_never_ships_an_adopters_product_policy() -> None:
    paths = (FACTORY / "install" / "overlay-paths.txt").read_text(encoding="utf-8").split()
    for doc in ADOPTER_OWNED_DOCS:
        assert doc not in paths
        assert not (FACTORY / doc).exists()

def test_worker_prompt_names_no_adopter_files() -> None:
    scripts = FACTORY / ".github/scripts"
    worker = (scripts / "free-model-factory-worker-primitives.sh").read_text(encoding="utf-8")
    worker += "".join(
        path.read_text(encoding="utf-8")
        for path in sorted((scripts / "free-model-factory-worker-primitives").glob("*.sh"))
    )
    assert "Read AGENTS.md first and follow its instructions" in worker
    for doc in ADOPTER_OWNED_DOCS:
        assert doc not in worker
