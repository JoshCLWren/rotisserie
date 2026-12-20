# Linux test image that matches the CI runners (ubuntu-latest). Build and run it
# with scripts/test-in-docker; the repository is mounted, not copied.
FROM ubuntu:24.04
ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
    bash build-essential ca-certificates coreutils curl gh git jq nodejs procps python3 ripgrep shellcheck tzdata util-linux \
 && rm -rf /var/lib/apt/lists/*
COPY --from=ghcr.io/astral-sh/uv:0.13.9 /uv /uvx /usr/local/bin/
# Pinned Vale for the STE text gate (tools/vale; tests run it offline).
# Keep VALE_VERSION and the checksums in step with .github/workflows/ci.yml;
# tests/test_docker_test_image.py enforces the match.
ARG VALE_VERSION=3.32.0
ARG VALE_SHA256_AMD64=2ef171fe912ba94b3d0c41460920140484704c78d5fcb21207b7279938124252
ARG VALE_SHA256_ARM64=5c51964e2cdac552a960603a66f08a9bc117843761dbafc579aa701390bfe7f3
RUN set -eu; \
    arch="$(dpkg --print-architecture)"; \
    case "$arch" in \
      amd64) suffix="64-bit"; sha="$VALE_SHA256_AMD64" ;; \
      arm64) suffix="arm64"; sha="$VALE_SHA256_ARM64" ;; \
      *) echo "no pinned Vale build for $arch" >&2; exit 1 ;; \
    esac; \
    curl -fsSL -o /tmp/vale.tar.gz \
      "https://github.com/vale-cli/vale/releases/download/v${VALE_VERSION}/vale_${VALE_VERSION}_Linux_${suffix}.tar.gz"; \
    printf '%s  %s\n' "$sha" /tmp/vale.tar.gz | sha256sum -c -; \
    tar -xzf /tmp/vale.tar.gz -C /usr/local/bin vale; \
    rm -f /tmp/vale.tar.gz; \
    vale --version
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
