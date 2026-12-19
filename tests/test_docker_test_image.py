"""The Docker test image must carry the pinned Rust toolchain and Vale."""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_docker_image_installs_pinned_rust_matching_crate_rust_version() -> None:
    dockerfile = (ROOT / "scripts" / "test.Dockerfile").read_text()
    pin = re.search(r"^ARG RUST_TOOLCHAIN=(\d+\.\d+\.\d+)$", dockerfile, re.MULTILINE)
    assert pin, "scripts/test.Dockerfile must pin ARG RUST_TOOLCHAIN"
    cargo = tomllib.loads((ROOT / "factory/native/Cargo.toml").read_text())
    assert pin.group(1).rsplit(".", 1)[0] == cargo["package"]["rust-version"]
    assert "build-essential" in dockerfile, "cargo needs a C linker"
    assert "CARGO_HOME=/home/runner/.cargo" in dockerfile


def test_vale_pin_matches_between_dockerfile_and_ci() -> None:
    """One Vale version and checksum everywhere; no drifting installs."""
    dockerfile = (ROOT / "scripts" / "test.Dockerfile").read_text()
    ci = (ROOT / ".github/workflows/ci.yml").read_text()
    version = re.search(r"^ARG VALE_VERSION=(\d+\.\d+\.\d+)$", dockerfile, re.MULTILINE)
    amd64 = re.search(r"^ARG VALE_SHA256_AMD64=([0-9a-f]{64})$", dockerfile, re.MULTILINE)
    arm64 = re.search(r"^ARG VALE_SHA256_ARM64=([0-9a-f]{64})$", dockerfile, re.MULTILINE)
    assert version and amd64 and arm64, "Dockerfile must pin Vale version and checksums"
    assert "sha256sum -c -" in dockerfile, "Dockerfile must verify the Vale checksum"
    ci_version = re.search(r"vale_version=(\d+\.\d+\.\d+)", ci)
    ci_sha = re.search(r"vale_sha256=([0-9a-f]{64})", ci)
    assert ci_version and ci_version.group(1) == version.group(1), "CI Vale version differs"
    assert ci_sha and ci_sha.group(1) == amd64.group(1), "CI Vale checksum differs (amd64)"
    assert "sha256sum -c -" in ci, "CI must verify the Vale checksum"
    notice = (ROOT / "tools/vale/NOTICE").read_text()
    assert amd64.group(1) in notice and arm64.group(1) in notice, "NOTICE must record the pins"
