"""Validate and render a decoded epic manifest, before any write (#727).

The caller supplies the Markdown contents, not paths. YAML decoding, issue
discovery/allocation and applying the rendered records belong to a future
operator command. The renderer is identical for previews and allocated IDs;
a preview ID is never an authorization or an observed remote issue number.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from graphlib import CycleError, TopologicalSorter

from _rotisserie_native import declared_issue_refs, parse_declared_dependencies
from rotisserie.factory_console.service.groom import PART_OF

_KEY = re.compile(r"[A-Z][A-Z0-9_]*")
_REF = re.compile(r"#([1-9][0-9]*)")
_PLACEHOLDER = re.compile(r"\{([A-Z][A-Z0-9_]*)\}")
_REQUIRED = frozenset({"factory", "factory:unowned", "ralph-task", "ralph-status:pending"})
_MANAGED_PREFIXES = ("agent:", "factory:", "ralph-status:", "via:")
_PRIORITY_PREFIX = "ralph-priority:"
# The shared parser reads declaration lines only. A manifest also refuses
# dependency wording inside a sentence: structured input is its only source.
_PROSE_DEPENDENCY = re.compile(
    r"\b(?:depends on|blocked by|after|requires|waits? (?:on|for))\s*:?\s*#(\d+)",
    re.IGNORECASE,
)


class PlanError(ValueError):
    """A manifest or issue allocation cannot be rendered without ambiguity."""


@dataclass(frozen=True)
class Defaults:
    labels: tuple[str, ...] = ()
    footer: str = ""


@dataclass(frozen=True)
class Child:
    key: str
    title: str
    body: str
    depends_on: tuple[str, ...] = ()
    labels: tuple[str, ...] = ()


@dataclass(frozen=True)
class Manifest:
    epic_title: str
    epic_body: str
    children: tuple[Child, ...]
    epic_labels: tuple[str, ...] = ()
    defaults: Defaults = Defaults()


@dataclass(frozen=True)
class Prepared:
    manifest: Manifest
    children: tuple[Child, ...]


@dataclass(frozen=True)
class Record:
    key: str
    number: int
    title: str
    body: str
    labels: tuple[str, ...]
    dependencies: tuple[int, ...] = ()


@dataclass(frozen=True)
class Rendered:
    epic: Record
    children: tuple[Record, ...]


def _canonical_label(label: str) -> str:
    # GitHub matches label identities case-insensitively. Fold the managed
    # vocabulary before any policy check, while retaining custom label names.
    folded = label.casefold()
    if folded in _REQUIRED or folded.startswith((*_MANAGED_PREFIXES, _PRIORITY_PREFIX)):
        return folded
    return label


def _labels(defaults: tuple[str, ...], specific: tuple[str, ...]) -> tuple[str, ...]:
    defaults = tuple(_canonical_label(label) for label in defaults)
    specific = tuple(_canonical_label(label) for label in specific)
    for supplied in (defaults, specific):
        if any(not label or label != label.strip() for label in supplied):
            raise PlanError("labels must be nonempty and trimmed")
        if any(
            label.startswith(_MANAGED_PREFIXES) and label not in _REQUIRED for label in supplied
        ):
            raise PlanError("manifest cannot assign ownership, stage, or provenance labels")
        if sum(label.startswith(_PRIORITY_PREFIX) for label in set(supplied)) > 1:
            raise PlanError("multiple priority labels")
    if any(label.startswith(_PRIORITY_PREFIX) for label in specific):
        defaults = tuple(label for label in defaults if not label.startswith(_PRIORITY_PREFIX))
    return tuple(sorted(set(defaults) | set(specific)))


def _fields(title: str, body: str) -> None:
    if not title.strip() or "\n" in title or "\r" in title:
        raise PlanError("issue title must be one nonempty line")
    if "baste-plan-key:" in body.lower():
        raise PlanError("reserved marker in manifest body")


def _external(children: tuple[Child, ...]) -> set[int]:
    return {
        int(match.group(1))
        for child in children
        for ref in child.depends_on
        if (match := _REF.fullmatch(ref))
    }


def prepare(manifest: Manifest) -> Prepared:
    """Reject ambiguity and cycles before the caller obtains or writes IDs."""
    _fields(manifest.epic_title, manifest.epic_body)
    _labels((), manifest.epic_labels)
    if not manifest.children:
        raise PlanError("manifest needs at least one child")
    by_key: dict[str, Child] = {}
    for child in manifest.children:
        if not _KEY.fullmatch(child.key) or child.key == "EPIC":
            raise PlanError(f"invalid or reserved key: {child.key}")
        if child.key in by_key:
            raise PlanError(f"duplicate key: {child.key}")
        _fields(child.title, child.body)
        _labels(manifest.defaults.labels, child.labels)
        by_key[child.key] = child

    graph: dict[str, tuple[str, ...]] = {}
    for key, child in sorted(by_key.items()):
        for ref in child.depends_on:
            if ref not in by_key and not _REF.fullmatch(ref):
                raise PlanError(f"{key}: unknown dependency {ref}")
        graph[key] = tuple(sorted({ref for ref in child.depends_on if ref in by_key}))
    try:
        order = tuple(TopologicalSorter(graph).static_order())
    except CycleError as exc:
        raise PlanError("dependency cycle: " + " -> ".join(exc.args[1])) from exc
    prepared = Prepared(manifest, tuple(by_key[key] for key in order))

    # A complete dry validation uses distinct fictional IDs that cannot collide
    # with explicit external prerequisites. This catches hidden dependencies
    # and unknown placeholders before a future apply command allocates issues.
    forbidden = _external(prepared.children)
    preview: list[int] = []
    n = 1
    while len(preview) <= len(order):
        if n not in forbidden:
            preview.append(n)
        n += 1
    render(prepared, epic_number=preview[0], numbers=dict(zip(order, preview[1:], strict=True)))
    return prepared


def _resolve(value: str, numbers: Mapping[str, int]) -> str:
    def replace(match: re.Match[str]) -> str:
        key = match.group(1)
        if key not in numbers:
            raise PlanError(f"unknown placeholder: {key}")
        return f"#{numbers[key]}"

    result = _PLACEHOLDER.sub(replace, value).strip()
    if "baste-plan-key:" in result.lower():
        raise PlanError("reserved marker in manifest body")
    return result


def _dependency_refs(text: str) -> set[tuple[str | None, int]]:
    """Every dependency the text declares or words, with its repository if named."""
    prose = {(None, int(value)) for value in _PROSE_DEPENDENCY.findall(text)}
    return declared_issue_refs(text) | prose


def _authored_body(key: str, value: str, numbers: Mapping[str, int]) -> str:
    rendered = _resolve(value, numbers)
    # Declarations are structured input only. Reject even duplicates: a
    # literal dependency matching a fictional preview ID could otherwise
    # appear valid now and become invalid after real allocation.
    if _dependency_refs(rendered):
        raise PlanError(f"{key}: undeclared dependency in authored body")
    if PART_OF.findall(rendered):
        raise PlanError(f"{key}: parent/reference declarations belong in manifest metadata")
    return rendered


def _join(*parts: str) -> str:
    return "\n\n".join(part for part in parts if part)


def _assert_dependencies(key: str, body: str, expected: tuple[int, ...]) -> None:
    # Check both the scheduler's local-number view and the repository-qualified
    # view grooming reads. Joined parts must not alter the declared graph.
    local: set[tuple[str | None, int]] = {(None, number) for number in expected}
    if parse_declared_dependencies(body) != set(expected) or _dependency_refs(body) != local:
        raise PlanError(f"{key}: undeclared dependency in rendered body")


def render(prepared: Prepared, *, epic_number: int, numbers: Mapping[str, int]) -> Rendered:
    """Render the same records for dry-run and real, already allocated numbers."""
    assigned = [epic_number, *numbers.values()]
    keys = {child.key for child in prepared.children}
    if (
        keys != set(numbers)
        or any(type(n) is not int or n <= 0 for n in assigned)
        or len(set(assigned)) != len(assigned)
    ):
        raise PlanError("numbers must be distinct positive integers for the epic and every child")
    if _external(prepared.children).intersection(assigned):
        raise PlanError("external dependency references a planned item; use its manifest key")
    resolved = {**numbers, "EPIC": epic_number}
    manifest = prepared.manifest
    rows: list[Record] = []
    for child in prepared.children:
        dependencies = tuple(
            sorted(
                {int(ref[1:]) if ref.startswith("#") else numbers[ref] for ref in child.depends_on}
            )
        )
        declarations = "\n".join(
            [f"Part of #{epic_number}.", *(f"Depends on #{n}" for n in dependencies)]
        )
        body = _join(
            declarations,
            _authored_body(child.key, child.body, resolved),
            _authored_body(child.key, manifest.defaults.footer, resolved),
            f"<!-- baste-plan-key: {child.key} -->",
        )
        _assert_dependencies(child.key, body, dependencies)
        rows.append(
            Record(
                child.key,
                numbers[child.key],
                _resolve(child.title, resolved),
                body,
                tuple(sorted(_REQUIRED | set(_labels(manifest.defaults.labels, child.labels)))),
                dependencies,
            )
        )
    epic_body = _join(
        _authored_body("EPIC", manifest.epic_body, resolved),
        "## Tasks\n" + "\n".join(f"- [ ] #{row.number}" for row in rows),
    )
    _assert_dependencies("EPIC", epic_body, ())
    epic = Record(
        "EPIC",
        epic_number,
        _resolve(manifest.epic_title, resolved),
        epic_body,
        _labels((), manifest.epic_labels),
    )
    return Rendered(epic, tuple(rows))
