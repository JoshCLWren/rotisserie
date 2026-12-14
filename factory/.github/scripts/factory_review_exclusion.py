#!/usr/bin/env python3
"""Which models may not review a pull request: the author of its current head.

Owner decision (2026-11-24): only the model or models that authored the current
head are excluded. A model that authored an earlier head may review once a later
commit by someone else is the head. ``factory_review_policy.head_author_record``
holds the order of evidence; this module reads that evidence from GitHub through
one ``fetch`` callable (a repository-relative REST path to decoded JSON), so the
worker's reviewer selection, the outside-review bridge, the review controller and
the operator console resolve a pull request the same way.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from typing import Any

import factory_review_policy as policy
import factory_self_review_allowance as allowance

Fetch = Callable[[str], object]
HEAD_RE = re.compile(r"^[0-9a-f]{40}$")
# GitHub's compare API lists at most 300 files; a merge at that size fails closed.
MAX_BASE_MERGE_FILES = 300
MAX_BASE_MERGE_CHAIN = 5


def _obj(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _rows(value: object) -> list[Any]:
    return value if isinstance(value, list) else []


CLEAN, NOT_SYNC, UNKNOWN = "clean", "not-sync", "unknown"
FAIL_CLOSED = {
    "unrecorded-worker": "A factory worker pushed the head without a model record",
    "unprovable-merge": "A merge under the head could not be proven to be a clean sync",
    "sync-chain-too-long": f"The head sits on more than {MAX_BASE_MERGE_CHAIN} syncs",
    "unattributable": (
        "The head's author cannot be resolved (no controller author record "
        "and no 'Model:' trailer on the head commit)"
    ),
}


def merge_status(
    fetch: Fetch, head: str, *, base_branch: str, commit: object = None
) -> tuple[str, str]:
    """``(status, PR-side parent)``: whether ``head`` only merged the default branch in.

    "Update branch" (or an operator or Rotisserie sync) adds a merge commit
    authored by whoever ran it, so the head loses its attested author although
    it contributes no code of its own. That is provable from GitHub with three
    reads: the head commit (two parents), ``theirs...base`` (the second parent
    is on the default branch), and ``theirs...head``. Because ``theirs`` is an
    ancestor of ``head``, that last diff is exactly what the head adds on top of
    the default branch; ``ours...head`` is what the merge brought in. A file in
    both was changed by the merge relative to the default branch's version: a
    conflict resolution or an extra edit, so ``NOT_SYNC``. A read that fails, or
    a diff too large to list, is ``UNKNOWN``: it neither proves nor disproves.
    """
    payload = _obj(commit if commit is not None else fetch(f"commits/{head}"))
    if str(payload.get("sha") or "") != head:
        return UNKNOWN, ""
    parents = [str(_obj(raw).get("sha") or "") for raw in _rows(payload.get("parents"))]
    if len(parents) != 2:
        return NOT_SYNC, ""
    if not all(HEAD_RE.fullmatch(sha) for sha in parents) or not base_branch:
        return UNKNOWN, ""
    ours, theirs = parents
    on_base = fetch(f"compare/{theirs}...{base_branch}")
    if not isinstance(on_base, dict):
        return UNKNOWN, ""
    if on_base.get("status") not in ("ahead", "identical"):
        return NOT_SYNC, ""

    def changed(diff: object) -> set[str] | None:
        if not isinstance(diff, dict) or not isinstance(diff.get("files"), list):
            return None
        files = diff["files"]
        if len(files) >= MAX_BASE_MERGE_FILES:
            return None
        paths: set[str] = set()
        for raw in files:
            row = _obj(raw)
            if not row.get("filename"):
                return None
            paths.add(str(row["filename"]))
            if row.get("previous_filename"):
                paths.add(str(row["previous_filename"]))
        return paths

    brought_in = changed(fetch(f"compare/{ours}...{head}"))
    beyond_base = changed(fetch(f"compare/{theirs}...{head}"))
    if brought_in is None or beyond_base is None:
        return UNKNOWN, ""
    if brought_in & beyond_base:
        return NOT_SYNC, ""
    return CLEAN, ours


def clean_base_merge_parent(
    fetch: Fetch, head: str, *, base_branch: str, commit: object = None
) -> str | None:
    """The PR-side parent when ``head`` is provably a clean sync, else ``None``."""
    status, parent = merge_status(fetch, head, base_branch=base_branch, commit=commit)
    return parent if status == CLEAN else None


def _safe(fetch: Fetch) -> Fetch:
    def read(path: str) -> object:
        try:
            return fetch(path)
        except (RuntimeError, OSError, ValueError):
            return None

    return read


@dataclass(frozen=True)
class Exclusion:
    """Who may not review one pull request's current head, and why."""

    pr: int
    head: str
    author_commit: str  # the commit whose author record decided; "" when none
    excluded: tuple[str, ...]  # models that may not review the current head
    carried: tuple[str, ...]  # clean default-branch merges walked to reach author_commit
    earlier_authors: tuple[str, ...]  # every recorded author on the PR (informational)
    source: str = ""  # marker, trailer, a FAIL_CLOSED key, or "" (no evidence)
    allowed_by: str = ""  # the person whose allow-self-review label lifted the exclusion
    lifted: tuple[str, ...] = ()  # head authors the owner's exception lets review

    @property
    def via_sync(self) -> bool:
        return bool(self.author_commit) and self.author_commit != self.head

    def matches(self, model: str) -> list[str]:
        """The excluded models that ``model`` is the same actual model as."""
        return [author for author in self.excluded if policy.same_actual_model(model, author)]

    def describe(self) -> str:
        if self.allowed_by:
            return (
                f"{allowance.grant_text(self.allowed_by)}; the head's author"
                f" ({', '.join(self.lifted) or 'none recorded'}) may review this head."
            )
        if self.source in FAIL_CLOSED:
            if self.excluded:
                return (
                    f"{FAIL_CLOSED[self.source]}; every recorded author "
                    f"({', '.join(self.excluded)}) is excluded."
                )
            return (
                f"{FAIL_CLOSED[self.source]}; no model is recorded for any "
                "head of this PR, so no reviewer can be proven independent "
                "of its author."
            )
        if not self.author_commit:
            return "The current head has no author record (a human or outside push); none excluded."
        if not self.excluded:
            return "The current head's author is a human; no model is excluded."
        names = ", ".join(self.excluded)
        if self.via_sync:
            return (
                f"The current head is a sync on {self.author_commit[:10]}, which {names} authored;"
                " that model may not review."
            )
        return f"{names} authored the current head and may not review it."

    def to_dict(self) -> dict[str, object]:
        return {**asdict(self), "via_sync": self.via_sync}


def resolve(
    fetch: Fetch,
    *,
    pr: int,
    head: str,
    base_branch: str,
    comments: Iterable[str],
    pull: Mapping[str, Any] | None = None,
) -> Exclusion:
    """The current head's excluded authors, lifted by the owner's allow-self-review label.

    ``pull`` carries the labels; without it no exception applies.
    """
    rows = [str(body or "") for body in comments]
    found = _resolve(fetch, pr=pr, head=head, base_branch=base_branch, comments=rows)
    if pull is None:
        return found
    grant = allowance.check(_safe(fetch), pr, pull=pull, head=head, comments=rows)
    if not grant.allowed:
        return found
    return replace(found, excluded=(), allowed_by=grant.actor, lifted=found.excluded)


def _resolve(
    fetch: Fetch,
    *,
    pr: int,
    head: str,
    base_branch: str,
    comments: Iterable[str],
) -> Exclusion:
    """Resolve the current head's author models from controller comment bodies and GitHub.

    A commit whose record names a model decides. A clean sync passes to its
    PR-side parent, even over a ``human`` record (the merge itself adds no code).
    A merge that cannot be proven either way, or more than ``MAX_BASE_MERGE_CHAIN``
    syncs, excludes every recorded author (fail closed). A head resolved to a
    human (a ``human`` marker or trailer) excludes no model. A head with no
    evidence at all -- no marker, no contributor record, no ``Model:``
    trailer -- is ``unattributable``: it excludes every recorded author and
    callers must fail its review gate closed instead of treating the unknown
    author as nobody.
    """
    rows = [str(body or "") for body in comments]
    earlier = tuple(policy.known_author_models(rows, pr=pr))
    read = _safe(fetch)
    walked: list[str] = []
    sha = head
    for _ in range(MAX_BASE_MERGE_CHAIN + 1):
        commit = _obj(read(f"commits/{sha}")) if HEAD_RE.fullmatch(sha) else {}
        message = str(_obj(commit.get("commit")).get("message") or "")
        trailers = {sha: policy.model_trailer_models(message)}
        decided, models, source = policy.head_author_record(
            rows, pr=pr, heads=(sha,), trailers=trailers
        )
        if models:
            return Exclusion(pr, head, decided, models, tuple(walked), earlier, source)
        status, parent = merge_status(read, sha, base_branch=base_branch, commit=commit)
        if status == UNKNOWN:
            return Exclusion(pr, head, sha, earlier, tuple(walked), earlier, "unprovable-merge")
        if status == NOT_SYNC:
            if not decided:
                return Exclusion(pr, head, sha, earlier, tuple(walked), earlier, "unattributable")
            return Exclusion(pr, head, decided, models, tuple(walked), earlier, source)
        walked.append(sha)
        sha = parent
    return Exclusion(pr, head, sha, earlier, tuple(walked), earlier, "sync-chain-too-long")


class IncompleteHistory(ValueError):
    """A paged history could not be proven complete; callers must not mint from it."""


PAGE_SIZE = 100


def _strict_rows(
    payload: object, label: str, error: type[Exception]
) -> list[dict[str, Any]]:
    """One provably well-formed page: a list of at most ``PAGE_SIZE`` objects.

    Anything else — an error dict, ``None`` from an empty body, a scalar, a
    non-object row, or an oversized page — is not a short history; it is an
    unreadable one, and raises ``error``. This is the one strict page
    validator every paged-history reader in the carry/approval path shares:
    per-page fetches raise :class:`IncompleteHistory`, ``gh --slurp`` readers
    raise ``RuntimeError`` like a failed ``gh`` read.
    """
    if not isinstance(payload, list):
        raise error(f"malformed {label}: not a list")
    if len(payload) > PAGE_SIZE:
        raise error(f"malformed {label}: more than {PAGE_SIZE} rows")
    if any(not isinstance(row, dict) for row in payload):
        raise error(f"malformed {label}: non-object row")
    return list(payload)


def strict_graphql_connection(
    connection: object, label: str, *, error: type[Exception] = IncompleteHistory
) -> tuple[list[dict[str, Any]], bool, str | None]:
    """One GraphQL connection page, or ``error``: proven nodes and pagination.

    The GraphQL twin of :func:`_strict_rows`: the connection must be an
    object with ``nodes`` (a list of at most ``PAGE_SIZE`` objects) and a
    ``pageInfo`` object whose ``hasNextPage`` is a boolean. Missing
    ``nodes``/``pageInfo``, a non-boolean ``hasNextPage``, or ``true``
    without a non-empty ``endCursor`` proves nothing about completeness
    and raises ``error`` — never a complete empty connection. Returns
    ``(nodes, has_next_page, end_cursor)``.
    """
    if not isinstance(connection, dict):
        raise error(f"malformed {label}: pagination connection was not an object")
    if "nodes" not in connection:
        raise error(f"malformed {label}: pagination connection missing nodes")
    nodes = _strict_rows(connection["nodes"], f"{label} nodes", error)
    page_info = connection.get("pageInfo")
    if not isinstance(page_info, dict):
        raise error(f"malformed {label}: pagination metadata missing pageInfo")
    has_next = page_info.get("hasNextPage")
    if not isinstance(has_next, bool):
        raise error(f"malformed {label}: pagination hasNextPage was not a boolean")
    cursor = page_info.get("endCursor")
    if has_next and (not isinstance(cursor, str) or not cursor):
        raise error(f"malformed {label}: pagination hasNextPage without endCursor")
    return nodes, has_next, cursor if isinstance(cursor, str) and cursor else None


def paged_graphql_records(
    fetch_page: Callable[[str | None], object],
    label: str,
    *,
    limit: int = 10,
    error: type[Exception] = IncompleteHistory,
) -> list[dict[str, Any]]:
    """Every node of a cursor-paginated GraphQL connection, or ``error``.

    ``fetch_page(cursor)`` returns the connection for the page after
    ``cursor`` (``None`` for the first page). Completeness is proven only
    by a terminal page validated by :func:`strict_graphql_connection`
    whose ``hasNextPage`` is ``False``; reaching ``limit`` non-terminal
    pages, a malformed page, or a cursor that does not advance raises
    ``error`` instead of returning a partial listing.
    """
    rows: list[dict[str, Any]] = []
    cursor: str | None = None
    seen: set[str] = set()
    for _ in range(limit):
        try:
            connection = fetch_page(cursor)
        except Exception as exc:  # noqa: BLE001 - a failed read proves nothing
            raise error(f"unreadable {label} page: {exc}") from exc
        nodes, has_next, next_cursor = strict_graphql_connection(
            connection, label, error=error
        )
        rows += nodes
        if not has_next:
            return rows
        if next_cursor is None or next_cursor in seen:
            raise error(f"malformed {label}: pagination cursor did not advance")
        seen.add(next_cursor)
        cursor = next_cursor
    raise error(f"history continues past the {limit}-page cap at {label}")


def _strict_page(fetch: Fetch, path: str) -> list[dict[str, Any]]:
    """One provably well-formed fetched page, or :class:`IncompleteHistory`."""
    try:
        payload = fetch(path)
    except Exception as exc:  # noqa: BLE001 - a failed read proves nothing
        raise IncompleteHistory(f"unreadable history page {path}: {exc}") from exc
    return _strict_rows(payload, f"history page {path}", IncompleteHistory)


def _page_path(path: str, page: int) -> str:
    """A paged list URL, keeping any query the caller already put on ``path``."""
    joiner = "&" if "?" in path else "?"
    return f"{path}{joiner}per_page={PAGE_SIZE}&page={page}"


def paged_records(fetch: Fetch, path: str, *, limit: int = 30) -> list[dict[str, Any]]:
    """Every row of a 100-per-page list endpoint, or :class:`IncompleteHistory`.

    Completeness is proven only by a short (``< PAGE_SIZE``) well-formed
    page terminating the scan, or — when exactly ``limit`` full pages were
    read — by a provably empty probe of the next page. A malformed page is
    never silently treated as the end of the history.
    """
    rows: list[dict[str, Any]] = []
    for page in range(1, limit + 1):
        batch = _strict_page(fetch, _page_path(path, page))
        rows += batch
        if len(batch) < PAGE_SIZE:
            return rows
    if _strict_page(fetch, _page_path(path, limit + 1)):
        raise IncompleteHistory(f"history continues past the {limit}-page cap at {path}")
    return rows


def paged_records_until(
    fetch: Fetch,
    path: str,
    stop: Callable[[list[dict[str, Any]]], bool],
    *,
    limit: int = 30,
) -> list[dict[str, Any]]:
    """Rows of a list endpoint up to a caller-proven stop page, or ``error``.

    Each page is validated by :func:`_strict_page` exactly like
    :func:`paged_records`; the scan ends only when ``stop(page)`` is true for a
    well-formed page, so an early cutoff never has to trust an unreadable page.
    Reaching ``limit`` pages without a stop raises :class:`IncompleteHistory`.
    Use this only for a bounded, deliberately early-terminating scan; a full
    history uses :func:`paged_records`.
    """
    rows: list[dict[str, Any]] = []
    for page in range(1, limit + 1):
        batch = _strict_page(fetch, _page_path(path, page))
        rows += batch
        if stop(batch):
            return rows
    raise IncompleteHistory(f"history continues past the {limit}-page cap at {path}")


def comment_records(fetch: Fetch, pr: int, *, limit: int = 30) -> list[dict[str, Any]]:
    """Every issue comment on the PR, complete or :class:`IncompleteHistory`."""
    return paged_records(fetch, f"issues/{pr}/comments", limit=limit)


def records_from_slurp_pages(
    pages: object, *, max_pages: int = 30
) -> list[dict[str, Any]]:
    """List-endpoint records from ``gh --paginate --slurp`` output.

    Every veto/approval history reader in the carry path reads through
    here, so a malformed page must never be skipped or read as an
    empty/short history: an approval on page 1 with a ``CHANGES_REQUESTED``
    review or veto on an unreadable later page would otherwise pass.
    Production slurp yields a non-empty list of list pages, each at most
    ``PAGE_SIZE`` objects; a bare object, ``None``, an empty page list, a
    flat/mixed list, a non-list or oversized page, a non-object row, or more
    than ``max_pages`` pages is unreadable and raises ``RuntimeError``,
    exactly like a failed ``gh`` read. Completeness is gh's pagination over
    well-formed pages: an empty history is ``[[]]``, never a missing/``None``
    page.
    """
    if not isinstance(pages, list) or not pages:
        raise RuntimeError("slurp pages are unreadable: not a page list")
    if len(pages) > max_pages:
        raise RuntimeError(f"slurp pages exceed the {max_pages}-page cap")
    records: list[dict[str, Any]] = []
    for index, page in enumerate(pages):
        records += _strict_rows(page, f"slurp page {index + 1}", RuntimeError)
    return records


def search_records_from_slurp_pages(
    pages: object, *, max_pages: int = 30
) -> list[dict[str, Any]]:
    """Search rows from ``gh --paginate --slurp`` search output.

    Search pages are envelope objects (``{total_count, items}``), not list
    pages, so they need their own shape at this one strict validator: each
    page must be an envelope whose ``items`` is a well-formed page and whose
    ``total_count``, when present, is a non-negative integer. An error
    dict, ``None``, a list page, or an oversized/malformed ``items`` page
    raises ``RuntimeError`` like a failed ``gh`` read.
    """
    if not isinstance(pages, list) or not pages:
        raise RuntimeError("search pages are unreadable: not a page list")
    if len(pages) > max_pages:
        raise RuntimeError(f"search pages exceed the {max_pages}-page cap")
    records: list[dict[str, Any]] = []
    for index, page in enumerate(pages):
        if not isinstance(page, dict) or "items" not in page:
            raise RuntimeError(f"search page {index + 1} is unreadable: not a search envelope")
        total = page.get("total_count")
        if total is not None and (
            isinstance(total, bool) or not isinstance(total, int) or total < 0
        ):
            raise RuntimeError(f"search page {index + 1} is unreadable: bad total_count")
        records += _strict_rows(page["items"], f"search page {index + 1} items", RuntimeError)
    return records


def for_pull(
    fetch: Fetch,
    pr: int,
    *,
    pull: object = None,
    records: Sequence[object] | None = None,
) -> Exclusion:
    """Resolve one pull request's exclusions, reading what the caller did not pass.

    ``records`` are raw issue-comment payloads; only the controller stream is
    trusted for author records, as everywhere else.
    """
    raw = _obj(pull if pull is not None else fetch(f"pulls/{pr}"))
    head = str(_obj(raw.get("head")).get("sha") or raw.get("headRefOid") or "")
    base = str(_obj(raw.get("base")).get("ref") or raw.get("baseRefName") or "")
    rows = list(records) if records is not None else comment_records(fetch, pr)
    bodies = policy.controller_comment_bodies([_obj(row) for row in rows])
    return resolve(fetch, pr=pr, head=head, base_branch=base, comments=bodies, pull=raw)
