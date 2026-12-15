"""Validators and header parsing for conditional GitHub REST reads.

``gh api --include`` prints the status line and headers before the body;
this module splits that output and reads the two headers a revalidation
needs: ``ETag`` and ``Cache-Control``. It also reads the credential
material whose hash separates entries by login, so an ETag is only ever
replayed to the credential that stored it.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass
from pathlib import Path


class NotModified(Exception):
    """A conditional fetch was answered ``304 Not Modified``."""

    def __init__(self, *, max_age: int | None = None) -> None:
        super().__init__("304 Not Modified")
        self.max_age = max_age


@dataclass(frozen=True)
class Fetched:
    """One fetched response body plus the validators worth keeping."""

    body: str
    etag: str | None = None
    max_age: int | None = None
    no_store: bool = False


def parse_included(output: str) -> tuple[int | None, dict[str, str], str]:
    """Split ``gh api --include`` output into status, headers and body.

    Output without an ``HTTP/`` status line (a plain body, as test doubles
    return) parses as ``(None, {}, output)`` so callers need no second path.
    """
    if not output.startswith("HTTP/"):
        return None, {}, output
    split = next(
        (i for i in (output.find("\r\n\r\n"), output.find("\n\n")) if i >= 0),
        -1,
    )
    if split < 0:
        head, body = output, ""
    else:
        head, body = output[:split], output[split + (4 if output[split] == "\r" else 2) :]
    lines = head.splitlines()
    match = re.match(r"HTTP/\S+\s+(\d{3})\b", lines[0]) if lines else None
    headers: dict[str, str] = {}
    for line in lines[1:]:
        name, separator, value = line.partition(":")
        if separator:
            headers[name.strip().lower()] = value.strip()
    return (int(match.group(1)) if match else None), headers, body


_UNCONDITIONAL = frozenset(
    {
        "graphql",
        "--paginate",
        "--slurp",
        "--jq",
        "-q",
        "--template",
        "--input",
        "--allow-escape-sequences",
        "--include",
        "-i",
        "--cache",
    }
)


def conditional_candidate(args: Sequence[str], kind: str) -> bool:
    """True for a plain REST ``GET`` that can carry ``If-None-Match``.

    ``kind`` is the read-cache classification of the same arguments.
    GraphQL, paginated/slurped and escape-sequence (log) reads keep their
    existing paths: their output is not one single-header-block response.
    """
    return (
        tuple(args[:1]) == ("api",)
        and kind == "cache"
        and not any(arg in _UNCONDITIONAL for arg in args)
    )


def cache_control(value: str) -> tuple[bool, int | None]:
    """``(no_store, max_age)`` from a Cache-Control header value."""
    no_store = False
    max_age: int | None = None
    for part in value.split(","):
        name, separator, raw = part.partition("=")
        name = name.strip().lower()
        if name == "no-store":
            no_store = True
        elif name == "max-age" and separator:
            try:
                max_age = max(0, int(raw.strip().strip('"')))
            except ValueError:
                pass
    return no_store, max_age


def hosts_secret(env: Mapping[str, str]) -> str:
    """The credential text in the ``gh`` hosts file for ``env``, or ``""``."""
    home = Path(env.get("HOME") or Path.home())
    xdg = env.get("XDG_CONFIG_HOME")
    candidates = [
        env.get("GH_CONFIG_DIR"),
        str(Path(xdg) / "gh") if xdg else "",
        str(home / ".config" / "gh"),
        str(home / "Library" / "Application Support" / "gh"),
    ]
    for folder in candidates:
        if not folder:
            continue
        try:
            return (Path(folder) / "hosts.yml").read_text(encoding="utf-8").strip()
        except OSError:
            continue
    return ""


COUNTERS_FILE = "conditional-counters.json"


def _count(value: object) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0


def read_counters(directory: Path) -> dict[str, int]:
    """Persisted conditional requests/hits in ``directory``; absent/corrupt is zero.

    Reporting must never fail a command: a missing file, unparseable JSON, a
    non-object payload, or a non-integer/negative field all read as zero for
    the affected counter.
    """
    try:
        raw = json.loads((directory / COUNTERS_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"requests": 0, "hits": 0}
    if not isinstance(raw, dict):
        return {"requests": 0, "hits": 0}
    return {"requests": _count(raw.get("requests")), "hits": _count(raw.get("hits"))}


def record_counters(
    directory: Path,
    *,
    requests: int = 0,
    hits: int = 0,
    lock: Callable[[], AbstractContextManager[None]],
    atomic: Callable[[Path, bytes], None],
) -> None:
    """Add to the persisted counters under the caller's lock + atomic replace.

    The read-modify-write runs inside ``lock()`` (the read cache's existing
    flock discipline), so concurrent processes and doctor's per-clone
    threads serialize on it and cannot lose an increment. Counting failures
    are swallowed: accounting must never fail a read.
    """
    try:
        with lock():
            counts = read_counters(directory)
            counts["requests"] += requests
            counts["hits"] += hits
            atomic(directory / COUNTERS_FILE, json.dumps(counts).encode("utf-8"))
    except OSError:
        pass
