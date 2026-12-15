"""ETag revalidation coverage for the factory gh shim read cache.

The shim's cache (factory-gh-read-cache.sh) stores each `gh api` body
and its ETag as ONE record file (header block + body, written
atomically under a per-key flock), plus the presenting credential's
fingerprint. A later run that restores the cache directory
(actions/cache in the dispatcher and merge-drain workflows) must
revalidate with If-None-Match — a 304 serves the paired cached body at
no rate-limit cost — and must never replay a validator or serve a body
to a different credential than the one that stored it. The fingerprint
covers the token actually sent, including the meter's read-token swap
(FACTORY_READ_TOKEN). Raw tokens never reach the cache directory.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SHIM_SCRIPT = REPO_ROOT / ".github/scripts/factory-gh-rest-shim.sh"
HELPER_SCRIPT = REPO_ROOT / ".github/scripts/factory-gh-read-cache.sh"
RUNS = (
    "api",
    "repos/acme/widgets/actions/workflows/ci.yml/runs?per_page=1",
)
ENTRY_NAME = re.compile(r"^[0-9a-f]{40}$")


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
    tmp_path: Path,
    fake: Path,
    *,
    token: str | None,
    args: tuple[str, ...],
    read_token: str | None = None,
    read_token_expires: str | None = None,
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
        "FACTORY_READ_TOKEN",
        "FACTORY_READ_TOKEN_EXPIRES",
    ):
        env.pop(name, None)
    if token is not None:
        env["GH_TOKEN"] = token
    if read_token is not None:
        env["FACTORY_READ_TOKEN"] = read_token
    if read_token_expires is not None:
        env["FACTORY_READ_TOKEN_EXPIRES"] = read_token_expires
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
    return sorted(p for p in cache_dir.rglob("*") if p.is_file() and ENTRY_NAME.match(p.name))


def _header(entry: Path) -> dict[str, str]:
    lines = entry.read_text(encoding="utf-8").splitlines()
    assert lines[0] == "#factory-gh-cache-v1"
    parsed: dict[str, str] = {}
    for line in lines[1:]:
        if not line:
            break
        key, _, value = line.partition("=")
        parsed[key] = value
    return parsed


def _log_lines(tmp_path: Path) -> list[str]:
    return (tmp_path / "factory-requests.txt").read_text(encoding="utf-8").splitlines()


def _fingerprint(material: str) -> str:
    return hashlib.sha256(material.encode()).hexdigest()[:16]


FAR_FUTURE = "9999999999"


def test_expired_entry_revalidates_and_304_serves_the_paired_body(
    tmp_path: Path,
) -> None:
    """A restored entry past its TTL costs one conditional request, not a body."""
    fake, _ = _etag_gh(tmp_path)
    first = _run(tmp_path, fake, token="token-a", args=RUNS)
    assert first.returncode == 0, first.stderr
    assert json.loads(first.stdout)["version"] == 1

    (entry,) = _entries(tmp_path / "cache")
    header = _header(entry)
    assert header["etag"] == '"v1"'
    assert header["auth"] == _fingerprint("token-a")
    assert "token-a" not in entry.read_text(encoding="utf-8")  # hash only

    _age(entry, 120)
    second = _run(tmp_path, fake, token="token-a", args=RUNS)
    assert second.returncode == 0, second.stderr
    assert json.loads(second.stdout)["version"] == 1
    assert "304" not in second.stdout
    assert "#factory-gh-cache-v1" not in second.stdout
    lines = _log_lines(tmp_path)
    assert len(lines) == 2
    assert 'If-None-Match: "v1"' in lines[1]


def test_changed_etag_refetches_and_replaces_the_validator(tmp_path: Path) -> None:
    """A 200 answer replaces body and ETag together in the one record."""
    fake, version_file = _etag_gh(tmp_path)
    assert _run(tmp_path, fake, token="token-a", args=RUNS).returncode == 0
    (entry,) = _entries(tmp_path / "cache")
    _age(entry, 120)

    version_file.write_text("2", encoding="utf-8")
    changed = _run(tmp_path, fake, token="token-a", args=RUNS)
    assert changed.returncode == 0, changed.stderr
    assert json.loads(changed.stdout)["version"] == 2
    assert _header(entry)["etag"] == '"v2"'

    _age(entry, 120)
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

    other = _run(tmp_path, fake, token="token-b", args=RUNS)
    assert other.returncode == 0, other.stderr
    assert json.loads(other.stdout)["version"] == 1
    assert "If-None-Match" not in _log_lines(tmp_path)[-1]
    assert _header(entry)["auth"] == _fingerprint("token-b")

    # Even inside the fresh TTL, a different credential is not served.
    third = _run(tmp_path, fake, token="token-c", args=RUNS)
    assert third.returncode == 0, third.stderr
    assert "If-None-Match" not in _log_lines(tmp_path)[-1]
    assert len(_log_lines(tmp_path)) == 3

    raw = entry.read_text(encoding="utf-8")
    for token in ("token-a", "token-b", "token-c"):
        assert token not in raw


def test_fingerprint_covers_the_meter_read_token_swap(tmp_path: Path) -> None:
    """Pure reads send FACTORY_READ_TOKEN, so entries bind to that token.

    Rotating the read token must force an unconditional fetch (the old
    validator belongs to the previous reader credential), and an
    expired read token falls back to fingerprinting the ambient token
    the meter will actually send.
    """
    fake, _ = _etag_gh(tmp_path)
    first = _run(
        tmp_path,
        fake,
        token="workflow-token",
        read_token="reader-one",
        read_token_expires=FAR_FUTURE,
        args=RUNS,
    )
    assert first.returncode == 0, first.stderr
    (entry,) = _entries(tmp_path / "cache")
    assert _header(entry)["auth"] == _fingerprint("reader-one")
    _age(entry, 120)

    rotated = _run(
        tmp_path,
        fake,
        token="workflow-token",
        read_token="reader-two",
        read_token_expires=FAR_FUTURE,
        args=RUNS,
    )
    assert rotated.returncode == 0, rotated.stderr
    assert "If-None-Match" not in _log_lines(tmp_path)[-1]
    assert _header(entry)["auth"] == _fingerprint("reader-two")

    _age(entry, 120)
    expired = _run(
        tmp_path,
        fake,
        token="workflow-token",
        read_token="reader-two",
        read_token_expires="1",
        args=RUNS,
    )
    assert expired.returncode == 0, expired.stderr
    assert "If-None-Match" not in _log_lines(tmp_path)[-1]
    assert _header(entry)["auth"] == _fingerprint("workflow-token")
    raw = entry.read_text(encoding="utf-8")
    assert "reader-two" not in raw
    assert "workflow-token" not in raw


def test_concurrent_writers_never_pair_a_body_with_another_validator(
    tmp_path: Path,
) -> None:
    """Production read path under mid-read swaps keeps body+validator paired.

    A v1 locked-store writer and a legacy body-only writer (the old
    format a restored cache can still contain) swap the same entry
    while the reader loops through the REAL snapshot functions the
    shim uses (single snapshot read, header parse, auth gate, serve).
    Every served body must match the ETag/auth parsed from that same
    snapshot, and both formats must actually be observed.
    """
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    entry = cache_dir / ("0" * 40)
    violations = tmp_path / "violations.txt"
    seen = tmp_path / "seen.txt"
    ready_v1 = tmp_path / "ready-v1"
    ready_legacy = tmp_path / "ready-legacy"
    stop = tmp_path / "stop"
    harness = tmp_path / "race.sh"
    # Event-synchronized, never count/sleep-based: writers store at
    # least once, publish a ready flag, then keep swapping the entry
    # until the reader's stop flag appears; the reader waits for both
    # ready flags before its first snapshot and stops only after it
    # has observed BOTH formats. (The previous fixed-iteration loops
    # flaked under load: the reader could burn all 400 cheap
    # file-missing iterations before either writer was scheduled, or
    # observe only the final format after both writers finished.)
    harness.write_text(
        f"""#!/usr/bin/env bash
set -Eeuo pipefail
source {HELPER_SCRIPT}
writer_v1() {{
  local n=0 tmp
  while [[ ! -f "{stop}" ]]; do
    n=$((n + 1))
    tmp="{entry}.bodyA.$n"
    printf '%s\\n' "body-A" > "$tmp"
    factory_gh_locked_store "{entry}" "auth-A" 'etag-A' "$tmp"
    rm -f "$tmp"
    [[ -f "{ready_v1}" ]] || : > "{ready_v1}"
  done
}}
writer_legacy() {{
  local n=0 tmp
  while [[ ! -f "{stop}" ]]; do
    n=$((n + 1))
    tmp="{entry}.legacy.$n"
    printf '%s\\n' "body-legacy" > "$tmp"
    mv "$tmp" "{entry}"
    [[ -f "{ready_legacy}" ]] || : > "{ready_legacy}"
  done
}}
reader() {{
  local snapshot etag served seen_v1=0 seen_legacy=0 iterations=0
  while [[ ! -f "{ready_v1}" || ! -f "{ready_legacy}" ]]; do
    :
  done
  while (( iterations < 200000 )); do
    iterations=$((iterations + 1))
    snapshot="$(cat "{entry}")"
    etag="$(factory_gh_snapshot_header_value "$snapshot" etag)"
    if ! factory_gh_snapshot_auth_allows "$snapshot" "auth-A"; then
      printf 'auth-gate mismatch\\n' >> "{violations}"
      continue
    fi
    served="$(factory_gh_snapshot_serve "$snapshot")"
    case "$etag" in
      'etag-A')
        [[ "$served" == "body-A" ]] || \\
          printf 'etag=%s served=%s\\n' "$etag" "$served" >> "{violations}"
        printf 'v1\\n' >> "{seen}"
        seen_v1=1
        ;;
      '')
        [[ "$served" == "body-legacy" ]] || printf 'legacy served=%s\\n' "$served" >> "{violations}"
        printf 'legacy\\n' >> "{seen}"
        seen_legacy=1
        ;;
      *)
        printf 'unexpected etag=%s served=%s\\n' "$etag" "$served" >> "{violations}"
        ;;
    esac
    if (( seen_v1 && seen_legacy )); then
      : > "{stop}"
      return 0
    fi
  done
  printf 'reader never observed both formats\\n' >> "{violations}"
  : > "{stop}"
  return 1
}}
writer_v1 &
writer_legacy &
reader
wait
""",
        encoding="utf-8",
    )
    result = subprocess.run(
        ["bash", str(harness)], text=True, capture_output=True, check=False, timeout=120
    )
    assert result.returncode == 0, result.stderr
    assert not violations.exists() or violations.read_text(encoding="utf-8") == ""
    observed = seen.read_text(encoding="utf-8") if seen.exists() else ""
    assert "v1" in observed
    assert "legacy" in observed


def test_stale_entries_are_pruned_on_store(tmp_path: Path) -> None:
    """A persisted cache cannot grow forever: week-old entries are dropped."""
    fake, _ = _etag_gh(tmp_path)
    assert _run(tmp_path, fake, token="token-a", args=RUNS).returncode == 0
    (stale,) = _entries(tmp_path / "cache")
    _age(stale, 8 * 86400)

    other = (
        "api",
        "repos/acme/widgets/actions/workflows/ci.yml/runs?per_page=2",
    )
    assert _run(tmp_path, fake, token="token-a", args=other).returncode == 0
    assert not stale.exists()
    assert len(_entries(tmp_path / "cache")) == 1


def test_no_store_and_errors_never_persist(tmp_path: Path) -> None:
    """no-store responses are served but not kept; failing calls store nothing."""
    fake = tmp_path / "gh-nostore-real"
    fake.write_text(
        """#!/usr/bin/env bash
set -Eeuo pipefail
printf '%s\\n' "$*" >> "$FACTORY_ENDPOINT_LOG"
printf 'HTTP/2.0 200 OK\\r\\nETag: "v1"\\r\\nCache-Control: no-store\\r\\n\\r\\n'
printf '%s\\n' '{"version":1}'
""",
        encoding="utf-8",
    )
    fake.chmod(0o755)
    first = _run(tmp_path, fake, token="token-a", args=RUNS)
    second = _run(tmp_path, fake, token="token-a", args=RUNS)
    assert first.returncode == second.returncode == 0
    assert json.loads(first.stdout)["version"] == 1
    assert _entries(tmp_path / "cache") == []
    assert len(_log_lines(tmp_path)) == 2  # refetched: nothing was kept

    failing = tmp_path / "gh-failing-real"
    failing.write_text(
        """#!/usr/bin/env bash
set -Eeuo pipefail
printf '%s\\n' "$*" >> "$FACTORY_ENDPOINT_LOG"
echo 'boom' >&2
exit 3
""",
        encoding="utf-8",
    )
    failing.chmod(0o755)
    failed = _run(tmp_path, failing, token="token-a", args=RUNS)
    assert failed.returncode == 3
    assert _entries(tmp_path / "cache") == []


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
