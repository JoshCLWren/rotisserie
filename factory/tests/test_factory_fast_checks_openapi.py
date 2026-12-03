"""OpenAPI fast-check contracts and artifact generation.

The runtime contracts and client schema are gitignored build outputs. A clean
worker checkout has none of them, so the freshness check must generate them
first exactly as CI does, including the pnpm toolchain the generator needs.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

from tests.test_factory_fast_checks import HELPER, repo_with, run_checks, stub


def _stub_artifacts_toolchain(tmp_path: Path, node_body: str) -> dict[str, str]:
    bin_dir = tmp_path / "bin"
    stub(bin_dir, "node", node_body)
    stub(bin_dir, "pnpm", "exit 0")
    return {"PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"}


def test_openapi_paths_select_schema_freshness_check(tmp_path: Path) -> None:
    """Contract sources and generated artifacts must select the contract gate."""
    paths = {
        "native/contracts/v2-runtime.openapi.json": "{}\n",
        "scripts/export_openapi_schema.mjs": "export {};\n",
        "frontend/src/generated/openapi.json": "{}\n",
        "frontend/src/generated/openapi.ts": "export {};\n",
        "frontend/src/generated/nativeV2Client.ts": "export {};\n",
    }
    repo = repo_with(tmp_path, paths)
    result = subprocess.run(
        ["bash", "-c", f"source {HELPER!s}; factory_fast_check_paths HEAD | factory_fast_check_plan"],
        cwd=repo,
        text=True,
        capture_output=True,
        check=True,
    )
    plan = set(result.stdout.splitlines())
    for path in paths:
        assert f"openapi\t{path}" in plan


def test_openapi_gate_generates_artifacts_before_freshness_check(tmp_path: Path) -> None:
    repo = repo_with(tmp_path, {"native/contracts/v2-runtime.openapi.json": "{}\n"})
    env = _stub_artifacts_toolchain(tmp_path, 'echo "node $*" >> ../node.log\nexit 0')
    result = run_checks(repo, env=env)

    assert "FAST CHECKS FAILED" not in result.stdout, result.stdout
    log = (tmp_path / "node.log").read_text()
    assert "generate_api_artifacts.mjs --ensure" in log
    assert "export_openapi_schema.mjs --check" in log
    assert log.index("generate_api_artifacts.mjs") < log.index("export_openapi_schema.mjs")


def test_generation_failure_blocks_push_before_freshness_check(tmp_path: Path) -> None:
    repo = repo_with(tmp_path, {"native/contracts/v2-runtime.openapi.json": "{}\n"})
    env = _stub_artifacts_toolchain(
        tmp_path,
        'echo "node $*" >> ../node.log\n'
        'case "$*" in\n'
        '  *generate_api_artifacts.mjs*) echo "cargo example failed"; exit 1 ;;\n'
        'esac\nexit 0',
    )
    result = run_checks(repo, env=env)

    assert result.returncode == 1, result.stdout + result.stderr
    assert "FAST CHECKS FAILED: API artifact generation" in result.stdout
    assert "export_openapi_schema.mjs" not in (tmp_path / "node.log").read_text()


def test_stale_openapi_blocks_factory_push(tmp_path: Path) -> None:
    """A stale generated schema fails closed while the change is still local."""
    repo = repo_with(tmp_path, {"native/contracts/v2-runtime.openapi.json": "{}\n"})
    node = (
        'echo "node $*" >> ../node.log\n'
        'case "$*" in\n'
        '  *export_openapi_schema.mjs*--check*) echo "Generated OpenAPI schema is stale"; exit 1 ;;\n'
        'esac\nexit 0'
    )
    result = run_checks(repo, env=_stub_artifacts_toolchain(tmp_path, node))
    assert result.returncode == 1, result.stdout + result.stderr
    assert "FAST CHECKS FAILED: OpenAPI schema freshness" in result.stdout
    assert "Generated OpenAPI schema is stale" in result.stdout
    log = (tmp_path / "node.log").read_text()
    assert "generate_api_artifacts.mjs --ensure" in log
    assert "scripts/export_openapi_schema.mjs --check" in log
    assert log.index("generate_api_artifacts.mjs") < log.index("export_openapi_schema.mjs")


def test_current_openapi_passes_factory_gate(tmp_path: Path) -> None:
    """A current schema does not block the push."""
    repo = repo_with(tmp_path, {"frontend/src/generated/openapi.json": "{}\n"})
    env = _stub_artifacts_toolchain(tmp_path, 'echo "node $*" >> ../node.log\nexit 0')
    result = run_checks(repo, env=env)
    assert "FAST CHECKS FAILED" not in result.stdout, result.stdout
    log = (tmp_path / "node.log").read_text()
    assert "generate_api_artifacts.mjs --ensure" in log
    assert "export_openapi_schema.mjs --check" in log


def test_missing_openapi_toolchain_blocks_generated_schema_change(tmp_path: Path) -> None:
    """Missing node fails closed rather than silently pushing a stale schema."""
    repo = repo_with(tmp_path, {"frontend/src/generated/openapi.json": "{}\n"})
    result = run_checks(repo, prelude="command() { return 1; }")
    assert result.returncode == 1
    assert "OpenAPI check toolchain (node)" in result.stdout


def test_missing_pnpm_blocks_artifact_generation(tmp_path: Path) -> None:
    """The generator needs pnpm; fail closed instead of hiding a stale schema."""
    repo = repo_with(tmp_path, {"native/contracts/v2-runtime.openapi.json": "{}\n"})
    bin_dir = tmp_path / "bin"
    stub(bin_dir, "node", 'echo "node $*" >> ../node.log\nexit 0')
    env = {"PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"}
    result = run_checks(repo, env=env, prelude="_factory_fast_check_ensure_pnpm() { return 1; }")
    assert result.returncode == 1, result.stdout + result.stderr
    assert "FAST CHECKS FAILED: OpenAPI artifact toolchain (pnpm)" in result.stdout
    assert not (tmp_path / "node.log").exists()
