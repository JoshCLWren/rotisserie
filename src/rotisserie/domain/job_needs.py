"""Derive worker tools from repository paths and the adopter's versioned check rules."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import PurePosixPath

TOOLS = ("rust", "postgres", "node", "browser", "python", "workflows")
_TOKEN = re.compile(r"(?<![\w./:-])(?:\.?[\w<>-]+[\w.<>-]*/)*[\w.<>-]+(?:/[\w.<>-]*)?")
_UNKNOWN = "Not known: names no files"


def declared(text: str) -> frozenset[str]:
    """Parse only the worker's capability declaration; missing/invalid is not 'any'."""
    values = [part.strip().lower() for part in text.split(",")]
    invalid = sorted({item for item in values if item not in TOOLS})
    if invalid:
        raise ValueError("Expected tools from " + ", ".join(TOOLS))
    return frozenset(values)


@dataclass(frozen=True)
class Rule:
    paths: tuple[str, ...]
    check: str
    tools: frozenset[str]


def rules(config: Mapping[str, object]) -> tuple[Rule, ...]:
    section = config.get("job_needs", {})
    if not isinstance(section, Mapping):
        raise ValueError("job_needs must be a table")
    definitions = section.get("checks", [])
    if not isinstance(definitions, list):
        raise ValueError("job_needs.checks must be an array of tables")
    result = []
    for item in definitions:
        if not isinstance(item, dict) or set(item) != {"name", "paths", "tools"}:
            raise ValueError("each job_needs check requires only name, paths and tools")
        paths, tools, name = item["paths"], item["tools"], item["name"]
        if not isinstance(name, str) or not name.strip():
            raise ValueError("a job_needs check needs a name")
        if (
            not isinstance(paths, list)
            or not paths
            or not all(isinstance(p, str) and p for p in paths)
        ):
            raise ValueError(f"invalid job_needs paths for {name}")
        if not isinstance(tools, list) or not tools or not all(t in TOOLS for t in tools):
            raise ValueError(f"invalid job_needs tools for {name}")
        result.append(Rule(tuple(sorted(set(paths))), name, frozenset(tools)))
    return tuple(result)


@dataclass(frozen=True)
class Needs:
    paths: tuple[str, ...]
    checks: tuple[str, ...]
    tools: tuple[str, ...]
    inventory_complete: bool = True

    @property
    def note(self) -> str:
        if not self.inventory_complete:
            return "Not known: incomplete pull file inventory"
        if not self.paths:
            return _UNKNOWN
        return "" if self.checks else "Not known: no matching check rule"

    def missing(self, has: frozenset[str]) -> tuple[str, ...]:
        return tuple(tool for tool in self.tools if tool not in has)

    def as_dict(self) -> dict[str, object]:
        return {
            "paths": list(self.paths),
            "checks": list(self.checks),
            "tools": list(self.tools),
            "note": self.note,
        }


def resolve(paths: Iterable[str], policy: Iterable[Rule]) -> Needs:
    """PR paths are authoritative even for a deletion or a newly added file."""
    names = tuple(sorted(set(paths)))
    matched = [
        rule
        for rule in policy
        if any(fnmatchcase(path, pattern) for path in names for pattern in rule.paths)
    ]
    selected = {tool for rule in matched for tool in rule.tools}
    return Needs(
        names,
        tuple(sorted({rule.check for rule in matched})),
        tuple(tool for tool in TOOLS if tool in selected),
    )


class PathIndex:
    """Resolve issue references against one authoritative Git tree, never issue labels."""

    def __init__(self, files: Iterable[str]):
        self.paths = set(files)
        self.directories = {str(d) for p in self.paths for d in PurePosixPath(p).parents} - {"."}
        self.suffixes: dict[str, set[str]] = {}
        for path in self.paths:
            pieces = path.split("/")
            for i in range(len(pieces)):
                self.suffixes.setdefault("/".join(pieces[i:]), set()).add(path)

    def issue_paths(self, text: str) -> set[str]:
        result = set()
        for match in _TOKEN.finditer(text):
            token = match.group().removeprefix("./").rstrip(".,/")
            if not token or ".." in token.split("/"):
                continue
            if token in self.paths:
                result.add(token)
            elif token in self.directories:
                # A named folder may contain multiple checks. Match against its
                # real contents, not against an invented trailing-slash file.
                result.update(path for path in self.paths if path.startswith(token + "/"))
            elif len(self.suffixes.get(token, ())) == 1:
                result.update(self.suffixes[token])
            elif "/" in token and str(PurePosixPath(token).parent) in self.directories:
                # An issue may name a new file such as U<unix-seconds>__slug.sql.
                result.add(token)
        return result
