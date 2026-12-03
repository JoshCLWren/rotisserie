"""OpenAPI fast-check artifact generation contracts.

The runtime contracts and client schema are gitignored build outputs. A clean
worker checkout has none of them, so the freshness check must generate them
first exactly as CI does.
"""

from __future__ import annotations

import os
from pathlib import Path

from tests.test_factory_fast_checks import repo_with, run_checks, stub


def test_openapi_gate_generates_artifacts_before_freshness_check(tmp_path: Path) -> None:
    repo = repo_with(tmp_path, {"native/contracts/v2-runtime.openapi.json": "{}\n"})
    bin_dir = tmp_path / "bin"
    stub(bin_dir, "node", 'echo "node $*" >> ../node.log\nexit 0')
    result = run_checks(repo, env={"PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"})

    assert "FAST CHECKS FAILED" not in result.stdout, result.stdout
    log = (tmp_path / "node.log").read_text()
    assert "generate_api_artifacts.mjs --ensure" in log
    assert "export_openapi_schema.mjs --check" in log
    assert log.index("generate_api_artifacts.mjs") < log.index("export_openapi_schema.mjs")


def test_generation_failure_blocks_push_before_freshness_check(tmp_path: Path) -> None:
    repo = repo_with(tmp_path, {"native/contracts/v2-runtime.openapi.json": "{}\n"})
    bin_dir = tmp_path / "bin"
    stub(
        bin_dir,
        "node",
        'echo "node $*" >> ../node.log\n'
        'case "$*" in\n'
        '  *generate_api_artifacts.mjs*) echo "cargo example failed"; exit 1 ;;\n'
        'esac\nexit 0',
    )
    result = run_checks(repo, env={"PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"})

    assert result.returncode == 1, result.stdout + result.stderr
    assert "FAST CHECKS FAILED: API artifact generation" in result.stdout
    assert "export_openapi_schema.mjs" not in (tmp_path / "node.log").read_text()


def test_stale_schema_failure_is_reported_after_generation(tmp_path: Path) -> None:
    repo = repo_with(tmp_path, {"frontend/src/generated/openapi.json": "{}\n"})
    bin_dir = tmp_path / "bin"
    stub(
        bin_dir,
        "node",
        'echo "node $*" >> ../node.log\n'
        'case "$*" in\n'
        '  *export_openapi_schema.mjs*--check*) echo "Generated OpenAPI schema is stale"; exit 1 ;;\n'
        'esac\nexit 0',
    )
    result = run_checks(repo, env={"PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"})

    assert result.returncode == 1, result.stdout + result.stderr
    assert "FAST CHECKS FAILED: OpenAPI schema freshness" in result.stdout
    log = (tmp_path / "node.log").read_text()
    assert log.index("generate_api_artifacts.mjs") < log.index("export_openapi_schema.mjs")
