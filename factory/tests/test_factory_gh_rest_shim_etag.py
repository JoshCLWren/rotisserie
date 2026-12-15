"""ETag revalidation coverage for the factory gh shim read cache.

The shim's cache (factory-gh-read-cache.sh) stores each `gh api` body
with its ETag and the presenting credential's fingerprint. A later run
that restores the cache directory (actions/cache in the dispatcher and
merge-drain workflows) must revalidate with If-None-Match — a 304
serves the cached body at no rate-limit cost — and must never replay a
validator or serve a body to a different credential than the one that
stored it. Raw tokens never reach the cache directory.
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SHIM_SCRIPT = REPO_ROOT / ".github/scripts/factory-gh-rest-shim.sh"
RUNS = (
    "api",
    "repos/acme/widgets/actions/workflows/ci.yml/runs?per_page=1",
)


def _etag_gh(tmp_path: Path) -> tuple[Path, Path]:
    """A gh stand-in speaking --include with a versioned ETag."""
    version_file = tmp_path / "etag-version"
    version_file.write_text("1", encoding="utf-8")
    fake = tmp_path / "gh-etag-real"
    fake.write_text(
        """#!/usr/bin/env bash
set -Eeuo pipefail
printf '%s\\n' "$*" >> "$FACTORY_ENDPOINT_LOG"
[[ "${1:-}" == api ]] || { echo "unexpected command: $*" >&2; exit 9; }
shift
include=0
inm=''
endpoint=''
while (( $# )); do
  case "$1" in
    --include|-i) include=1; shift ;;
    -H)
      if [[ "${2:-}" == If-None-Match:* ]]; then
        inm="${2#If-None-Match: }"
      fi
      shift 2 ;;
    -*) shift ;;
    *) endpoint="$1"; shift ;;
  esac
done
version="$(cat "$FAKE_ETAG_VERSION_FILE")"
etag="\\"v${version}\\""
if [[ -n "$inm" && "$inm" == "$etag" ]]; then
  printf 'HTTP/2.0 304 Not Modified\\r\\nETag: %s\\r\\n\\r\\n' "$etag"
  exit 1
fi
if (( include )); then
  printf 'HTTP/2.0 200 OK\\r\\nETag: %s\\r\\nContent-Type: application/json\\r\\n\\r\\n' "$etag"
fi
printf '{"version":%s,"endpoint":"%s"}\\n' "$version" "$endpoint"
""",
        encoding="utf-8",
    )
    fake.chmod(0o755)
    return fake, version_file


def _run(
    tmp_path: Path, fake: Path, *, token: str | None, args: tuple[str, ...]
) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env.update(
        {
            "FACTORY_REAL_GH": str(fake),
            "FACTORY_GH_READ_CACHE_DIR": str(tmp_path / "cache"),
            "FACTORY_ENDPOINT_LOG": str(tmp_path / "factory-requests.txt"),
            "FAKE_ETAG_VERSION_FILE": str(tmp_path / "etag-version"),
            "GITHUB_REPOSITORY": "acme/widgets",
            "GITHUB_WORKSPACE": str(REPO_ROOT),
            "HOME": str(tmp_path),
        }
    )
    for name in (
        "GH_TOKEN",
        "GITHUB_TOKEN",
        "GH_ENTERPRISE_TOKEN",
        "GH_CONFIG_DIR",
        "XDG_CONFIG_HOME",
        "FACTORY_GH_CALL_LOG",
        "FACTORY_DISCOVERY_DIR",
    ):
        env.pop(name, None)
    if token is not None:
        env["GH_TOKEN"] = token
    return subprocess.run(
        ["bash", str(SHIM_SCRIPT), *args],
        text=True,
        capture_output=True,
        check=False,
        env=env,
    )


def _age(path: Path, seconds: float) -> None:
    old = time.time() - seconds
    os.utime(path, (old, old))


def _entries(cache_dir: Path) -> list[Path]:
    return sorted(p for p in cache_dir.rglob("*") if p.is_file() and p.suffix != ".meta")


def _log_lines(tmp_path: Path) -> list[str]:
    return (tmp_path / "factory-requests.txt").read_text(encoding="utf-8").splitlines()


def test_expired_entry_revalidates_and_304_serves_the_cached_body(
    tmp_path: Path,
) -> None:
    """A restored entry past its TTL costs one conditional request, not a body."""
    fake, _ = _etag_gh(tmp_path)
    first = _run(tmp_path, fake, token="token-a", args=RUNS)
    assert first.returncode == 0, first.stderr
    assert json.loads(first.stdout)["version"] == 1

    (entry,) = _entries(tmp_path / "cache")
    meta = entry.with_suffix(".meta")
    meta_text = meta.read_text(encoding="utf-8")
    assert 'etag="v1"' in meta_text
    assert "token-a" not in meta_text  # only the fingerprint is persisted

    _age(entry, 120)
    _age(meta, 120)
    second = _run(tmp_path, fake, token="token-a", args=RUNS)
    assert second.returncode == 0, second.stderr
    assert json.loads(second.stdout)["version"] == 1
    assert "304" not in second.stdout
    lines = _log_lines(tmp_path)
    assert len(lines) == 2
    assert 'If-None-Match: "v1"' in lines[1]


def test_changed_etag_refetches_and_replaces_the_validator(tmp_path: Path) -> None:
    """A 200 answer replaces both body and stored ETag for the next revalidation."""
    fake, version_file = _etag_gh(tmp_path)
    assert _run(tmp_path, fake, token="token-a", args=RUNS).returncode == 0
    (entry,) = _entries(tmp_path / "cache")
    _age(entry, 120)
    _age(entry.with_suffix(".meta"), 120)

    version_file.write_text("2", encoding="utf-8")
    changed = _run(tmp_path, fake, token="token-a", args=RUNS)
    assert changed.returncode == 0, changed.stderr
    assert json.loads(changed.stdout)["version"] == 2

    _age(entry, 120)
    _age(entry.with_suffix(".meta"), 120)
    revalidated = _run(tmp_path, fake, token="token-a", args=RUNS)
    assert revalidated.returncode == 0, revalidated.stderr
    assert json.loads(revalidated.stdout)["version"] == 2
    assert 'If-None-Match: "v2"' in _log_lines(tmp_path)[-1]


def test_a_different_credential_never_replays_or_serves(tmp_path: Path) -> None:
    """Fingerprint mismatch forces an unconditional fetch and rebinds the entry."""
    fake, _ = _etag_gh(tmp_path)
    assert _run(tmp_path, fake, token="token-a", args=RUNS).returncode == 0
    (entry,) = _entries(tmp_path / "cache")
    _age(entry, 120)
    _age(entry.with_suffix(".meta"), 120)

    other = _run(tmp_path, fake, token="token-b", args=RUNS)
    assert other.returncode == 0, other.stderr
    assert json.loads(other.stdout)["version"] == 1
    assert "If-None-Match" not in _log_lines(tmp_path)[-1]

    # Even inside the fresh TTL, a different credential is not served.
    third = _run(tmp_path, fake, token="token-c", args=RUNS)
    assert third.returncode == 0, third.stderr
    assert "If-None-Match" not in _log_lines(tmp_path)[-1]
    assert len(_log_lines(tmp_path)) == 3

    meta_text = entry.with_suffix(".meta").read_text(encoding="utf-8")
    assert "token-a" not in meta_text
    assert "token-b" not in meta_text
    assert "token-c" not in meta_text


def test_stale_entries_are_pruned_on_store(tmp_path: Path) -> None:
    """A persisted cache cannot grow forever: week-old entries are dropped."""
    fake, _ = _etag_gh(tmp_path)
    assert _run(tmp_path, fake, token="token-a", args=RUNS).returncode == 0
    (stale,) = _entries(tmp_path / "cache")
    _age(stale, 8 * 86400)
    _age(stale.with_suffix(".meta"), 8 * 86400)

    other = (
        "api",
        "repos/acme/widgets/actions/workflows/ci.yml/runs?per_page=2",
    )
    assert _run(tmp_path, fake, token="token-a", args=other).returncode == 0
    assert not stale.exists()
    assert not stale.with_suffix(".meta").exists()
    assert len(_entries(tmp_path / "cache")) == 1


def test_plain_body_backend_keeps_legacy_caching(tmp_path: Path) -> None:
    """Backends without HTTP headers (test doubles) cache bodies as before."""
    fake = tmp_path / "gh-plain-real"
    fake.write_text(
        """#!/usr/bin/env bash
set -Eeuo pipefail
printf '%s\\n' "$*" >> "$FACTORY_ENDPOINT_LOG"
printf '%s\\n' '{"ok":true}'
""",
        encoding="utf-8",
    )
    fake.chmod(0o755)
    first = _run(tmp_path, fake, token="token-a", args=RUNS)
    second = _run(tmp_path, fake, token="token-a", args=RUNS)
    assert first.returncode == second.returncode == 0
    assert json.loads(first.stdout) == {"ok": True}
    assert json.loads(second.stdout) == {"ok": True}
    assert len(_log_lines(tmp_path)) == 1
