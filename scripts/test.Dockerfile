# Linux test image that matches the CI runners (ubuntu-latest). Build and run it
# with scripts/test-in-docker; the repository is mounted, not copied.
FROM ubuntu:24.04
ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
    bash build-essential ca-certificates coreutils curl gh git jq nodejs procps python3 ripgrep shellcheck tzdata util-linux \
 && rm -rf /var/lib/apt/lists/*
COPY --from=ghcr.io/astral-sh/uv:0.13.9 /uv /uvx /usr/local/bin/
# scripts/test-in-docker passes the invoking user's uid so the container can
# write the mounted checkout (ruff and pytest caches) on Linux hosts. The base
# image's own "ubuntu" user holds uid 1000, so remove it first.
ARG RUNNER_UID=1001
RUN (userdel --remove ubuntu 2>/dev/null || true) \
 && useradd --create-home --uid "$RUNNER_UID" runner
USER runner
# The rotisserie package builds factory/native with cargo (hatch_build.py), so
# the image needs Rust. Keep RUST_TOOLCHAIN equal to rust-version in
# factory/native/Cargo.toml; tests/test_docker_test_image.py enforces that.
# Build output goes to the cache volume, not the mounted checkout, so the
# container user needs no write access to the host's files.
ENV RUSTUP_HOME=/home/runner/.rustup \
    CARGO_HOME=/home/runner/.cargo \
    CARGO_TARGET_DIR=/home/runner/.cache/cargo-target \
    PATH=/home/runner/.cargo/bin:$PATH
ARG RUST_TOOLCHAIN=1.88.0
RUN curl --proto '=https' --tlsv1.2 -fsSL https://sh.rustup.rs \
    | sh -s -- -y --no-modify-path --profile minimal --default-toolchain "$RUST_TOOLCHAIN" \
 && cargo --version
ENV UV_PYTHON_INSTALL_DIR=/home/runner/.python \
    UV_CACHE_DIR=/home/runner/.cache/uv \
    UV_LINK_MODE=copy
RUN uv python install 3.14 \
 && git config --global user.name "Rotisserie CI" \
 && git config --global user.email "rotisserie-ci@users.noreply.github.com" \
 && git config --global --add safe.directory '*' \
 && mkdir -p /home/runner/.cache/uv /home/runner/venvs/root /home/runner/venvs/factory
WORKDIR /work
