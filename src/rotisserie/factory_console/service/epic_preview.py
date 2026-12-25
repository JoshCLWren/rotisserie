"""Collect complete live GitHub inputs for a read-only epic sync preview."""

from __future__ import annotations

import json
import re
from dataclasses import asdict
from typing import cast

from _rotisserie_native import parse_declared_dependencies
from rotisserie.domain.epic_preview import Child, missing_link_plan, prose, render
from rotisserie.factory_console.github import GitHub, Obj
from rotisserie.factory_console.service.handoff_receipt import _PARTIAL_LINK, Link, links


def _pages(github: GitHub, path: str) -> list[Obj]:
    pages = json.loads(github.gh("api", "--paginate", "--slurp", path))
    if not isinstance(pages, list) or not all(isinstance(page, list) for page in pages):
        raise ValueError("Incomplete epic inventory response")
    rows = [row for page in pages for row in page]
    if not all(isinstance(row, dict) for row in rows):
        raise ValueError("Malformed epic inventory row")
    return cast(list[Obj], rows)


def _number(row: Obj) -> int:
    value = row.get("number")
    if not isinstance(value, int) or isinstance(value, bool) or value < 1:
        raise ValueError("Invalid issue number in epic inventory")
    return value


def _body(row: Obj) -> str:
    value = row.get("body")
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError("Malformed issue body in epic inventory")
    return value


def _phase(row: Obj, body: str) -> str:
    labels = row.get("labels")
    if not isinstance(labels, list):
        raise ValueError("Missing labels in epic inventory")
    phases: set[str] = set()
    for label in labels:
        if not isinstance(label, dict):
            raise ValueError("Malformed label in epic inventory")
        name = label.get("name")
        if not isinstance(name, str):
            raise ValueError("Malformed label in epic inventory")
        if name.lower().startswith("phase:") and name[6:].strip():
            phases.add(name[6:].strip())
    if len(phases) > 1:
        raise ValueError(f"Conflicting phase labels on #{_number(row)}")
    if phases:
        return next(iter(phases))
    match = re.search(
        r"(?im)^## Phase(?:[ \t]*:[ \t]*|[ \t]+|[ \t]*\r?\n)([^\r\n#]+)$",
        body,
    )
    return match.group(1).strip() if match else "Unspecified phase"


def _local_parent(link: Link, repository: str, epic: int) -> bool:
    if link.kind != "partial" or link.number != epic:
        return False
    # Link retains its normalized source line but not the repository captures.
    # Reuse the existing standalone grammar, rather than accepting a different
    # syntax or reducing qualified references to an issue number.
    match = _PARTIAL_LINK.fullmatch(link.line)
    if match is None:
        return False
    qualified = match.group("url_repo") or match.group("repo")
    return qualified is None or qualified.casefold() == repository.casefold()


def preview(github: GitHub, epic: int) -> dict[str, object]:
    route = f"repos/{github.repo}/issues"
    parent = json.loads(github.gh("api", f"{route}/{epic}"))
    if not isinstance(parent, dict) or "pull_request" in parent or _number(parent) != epic:
        raise ValueError("Target is not the requested issue")
    child_ids: dict[int, object] = {}
    children: list[Child] = []
    seen: set[int] = set()
    for row in _pages(github, f"{route}?state=all&per_page=100"):
        if "pull_request" in row:
            continue
        number = _number(row)
        if number in seen:
            raise ValueError("Duplicate issue in paginated inventory; refresh before preview")
        seen.add(number)
        if number == epic:
            continue
        body = prose(_body(row))
        declared, _ = links(body)
        if not any(_local_parent(link, github.repo, epic) for link in declared):
            continue
        state = row.get("state")
        if state not in ("open", "closed"):
            raise ValueError("Unknown child issue state")
        child_ids[number] = row.get("id")
        children.append(
            Child(
                number,
                state == "closed",
                _phase(row, body),
                tuple(sorted(parse_declared_dependencies(body, repository=github.repo))),
            )
        )
    children.sort(key=lambda child: child.number)
    existing = _pages(github, f"{route}/{epic}/sub_issues?per_page=100")
    # A link to a different repository with the same issue number does not
    # satisfy a same-repository child. Preserve those links in the report.
    linked: set[int] = set()
    other_links: list[str] = []
    link_rows: list[tuple[int, object, bool]] = []
    for item in existing:
        url = item.get("html_url")
        if not isinstance(url, str) or not url:
            raise ValueError("Malformed existing sub-issue link")
        number = _number(item)
        local = url.casefold() == f"https://github.com/{github.repo}/issues/{number}".casefold()
        link_rows.append((number, item.get("id"), local))
        if local:
            linked.add(number)
        else:
            other_links.append(url)
    expected = {child.number for child in children}
    old = _body(parent)
    proposed = render(old, children)
    plan = missing_link_plan(parent.get("id"), child_ids, link_rows)
    return {
        "repository": github.repo,
        "epic": epic,
        "dry_run": True,
        "body_changed": old != proposed,
        "proposed_body": proposed,
        "children": [asdict(child) for child in children],
        "missing_sub_issues": [item["number"] for item in plan],
        "missing_sub_issue_links": plan,
        "existing_unmanaged_sub_issues": sorted(linked - expected),
        "other_repository_links": sorted(other_links),
    }
