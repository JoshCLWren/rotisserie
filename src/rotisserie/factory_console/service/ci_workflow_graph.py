"""Needs graph of one workflow file, parsed from the subset GitHub uses.

The locked runtime carries no YAML parser (the root package declares no
runtime dependencies), so this extracts only what the critical-path DP
needs: job ids, each job's ``needs`` (scalar, inline-list, or block-list
forms), its display ``name:`` when plainly stated, and whether the job is
a reusable-workflow call (``uses:``). Anything outside that subset —
block scalars, anchors, expressions, flow mappings, odd indentation —
fails closed to ``None`` and the caller falls back to its longest-job
approximation rather than guessing edges.
"""

from __future__ import annotations

import base64
import re
from dataclasses import dataclass

from rotisserie.factory_console.github import GitHub, GitHubError, obj, string

_JOB_LINE = re.compile(r"^  ([A-Za-z0-9_-]+):[ \t]*(?:#.*)?$")
_KEY_LINE = re.compile(r"^    ([A-Za-z0-9_-]+):[ \t]*(.*)$")
_ITEM_LINE = re.compile(r"^      -[ \t]+(.*)$")
_TOKEN_BAD = ("${{", "&", "*", "{", "}", "|", ">", "\n")


@dataclass(frozen=True)
class WorkflowGraph:
    """One workflow file's job graph: needs edges, display names, reusable jobs."""

    needs: dict[str, tuple[str, ...]]
    names: dict[str, str]  # job id -> display name (job id when unstated/expr)
    reusable: frozenset[str]  # job ids calling a reusable workflow via uses:


def _plain_token(raw: str) -> str | None:
    """One needs/name token with quotes and trailing comment stripped, or None."""
    text = raw.strip()
    if " #" in text and not text.startswith(("'", '"')):
        text = text.split(" #", 1)[0].strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in ("'", '"'):
        text = text[1:-1]
    if not text or any(bad in text for bad in _TOKEN_BAD):
        return None
    return text


def _needs_value(rest: str, lines: list[str], index: int) -> tuple[tuple[str, ...], int] | None:
    """Parse one ``needs:`` value; ``index`` is the needs line's position."""
    rest = rest.strip()
    if rest.startswith("["):
        if not rest.endswith("]"):
            return None
        tokens = [_plain_token(part) for part in rest[1:-1].split(",")]
        if any(token is None for token in tokens):
            return None
        return tuple(token for token in tokens if token is not None), index + 1
    if rest:
        token = _plain_token(rest)
        return ((token,), index + 1) if token is not None else None
    items: list[str] = []
    cursor = index + 1
    while cursor < len(lines):
        match = _ITEM_LINE.match(lines[cursor])
        if not match:
            break
        token = _plain_token(match.group(1))
        if token is None:
            return None
        items.append(token)
        cursor += 1
    if not items:
        return None
    return tuple(items), cursor


def extract_workflow_graph(text: str) -> WorkflowGraph | None:
    """Parse the jobs/needs subset of one workflow file; None outside the subset."""
    lines = text.splitlines()
    start = next(
        (i for i, line in enumerate(lines) if re.match(r"^jobs:[ \t]*(?:#.*)?$", line)),
        None,
    )
    if start is None:
        return None
    needs: dict[str, tuple[str, ...]] = {}
    names: dict[str, str] = {}
    reusable: set[str] = set()
    job_id: str | None = None
    index = start + 1
    while index < len(lines):
        line = lines[index]
        if line.strip() == "" or line.lstrip().startswith("#"):
            index += 1
            continue
        if not line.startswith(" "):
            break  # next top-level key ends the jobs section
        if "\t" in line[: len(line) - len(line.lstrip())]:
            return None
        job_match = _JOB_LINE.match(line)
        if job_match:
            job_id = job_match.group(1)
            if job_id in needs:
                return None
            needs[job_id] = ()
            names[job_id] = job_id
            index += 1
            continue
        if job_id is None:
            return None
        indent = len(line) - len(line.lstrip(" "))
        if indent < 4:
            # Indent 1-3 (or a 2-space line that is not a job id) is job
            # structure outside the subset; deeper lines are block content
            # under a job key (run scripts, steps) and carry no graph data.
            return None
        key_match = _KEY_LINE.match(line)
        if not key_match:
            index += 1  # deeper nested content (steps, env, ...) is not graph data
            continue
        key, rest = key_match.group(1), key_match.group(2)
        if key == "needs":
            parsed = _needs_value(rest, lines, index)
            if parsed is None:
                return None
            needs[job_id], index = parsed
            continue
        if key == "uses" and rest.strip():
            reusable.add(job_id)
        elif key == "name":
            display = _plain_token(rest)
            if display is not None:
                names[job_id] = display
        index += 1
    if not needs:
        return None
    return WorkflowGraph(needs=needs, names=names, reusable=frozenset(reusable))


def fetch_workflow_graph(github: GitHub, workflow: str, head_sha: str) -> WorkflowGraph | None:
    """Graph of ``workflow`` at ``head_sha`` via the contents API; None on any failure."""
    try:
        content = obj(github.repo_api(f"contents/.github/workflows/{workflow}?ref={head_sha}"))
        raw = string(content, "content")
        if not raw or string(content, "encoding") != "base64":
            return None
        # GitHub wraps contents base64 with newlines; decode tolerates them.
        text = base64.b64decode(raw).decode("utf-8")
    except GitHubError, OSError, ValueError:
        return None
    return extract_workflow_graph(text)
