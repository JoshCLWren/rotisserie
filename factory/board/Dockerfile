# The factory's board. Build from the repository root:
#   docker build -f factory/board/Dockerfile -t rotisserie-board .
# Keep the Rust version equal to rust-version in factory/native/Cargo.toml.
FROM rust:1.88-slim AS wheel
COPY --from=ghcr.io/astral-sh/uv:0.13.9 /uv /usr/local/bin/uv
WORKDIR /source
COPY . .
RUN uv build --wheel --python 3.14 --out-dir /wheel

FROM python:3.14-slim
COPY --from=wheel /wheel /wheel
RUN pip install --no-cache-dir /wheel/*.whl && rm -r /wheel && useradd --system board
WORKDIR /factory
COPY factory/.github .github
COPY factory/scripts scripts
USER board
CMD ["python3", ".github/scripts/factory_board_server.py", "serve"]
