"""The Docker test image must carry the Rust toolchain the native crate needs."""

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
