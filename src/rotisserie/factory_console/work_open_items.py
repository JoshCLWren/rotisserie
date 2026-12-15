"""Work items and the batched open-items read behind ``work.current_work``.

Split from ``work`` so each module stays under the file-size cap; ``work``
re-exports the names below for existing callers.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime

from rotisserie.factory_console import runtime
from rotisserie.factory_console.github import (
    GitHub,
    GitHubError,
    Obj,
    integer,
    items,
    label_names,
    obj,
    string,
    timestamp,
)

OWNER_LABEL = re.compile(r"^factory:(\d+)$")
LOCAL_LABEL = "factory:local"
LOCAL_OWNER = "local"
# ``via:<route>/<model>``; the route is a factory source key (or ``local``).
VIA_LABEL = re.compile(r"^via:(?P<route>[^/]+)/(?P<model>.+)$")
# ``Factory N · MODEL · fixed-model entry``; older runs have no model segment.
WORKER_TITLE = re.compile(r"^Factory (\d+)(?: · (?P<model>[^·]+?))? · fixed-model entry$")


@dataclass
class WorkerRun:
    run_id: int
    worker: str
    status: str
    started: datetime | None
    url: str
    coding_since: datetime | None = None
    # Exact model from the run name; "auto" when the worker picks it at start,
    # "" for runs started before run names carried the model.
    model: str = ""


@dataclass
class Item:
    kind: str  # issue | pr
    number: int
    title: str
    labels: set[str]
    updated: datetime | None
    url: str
    owner: str = ""  # worker identity holding it, if any
    run: WorkerRun | None = None
    # Last runtime pair the published status snapshot reported for this worker.
    # It can lag a running job, but it is the actual model the worker ran, not
    # the provider slot it was leased from.
    runtime_source: str = ""
    runtime_model: str = ""

    @property
    def ref(self) -> str:
        return f"{self.kind}:{self.number}"

    @property
    def provider(self) -> str:
        if self.runtime_source:
            return runtime.provider_for_source(self.runtime_source)
        if self.owner and self.owner != LOCAL_OWNER:
            found = runtime.provider_for_worker(self.owner)
            if found:
                return found.name
        route, _model = via_parts(self.labels)
        if route:
            return "Local" if route == "local" else runtime.provider_for_source(route)
        if self.owner == LOCAL_OWNER:
            return "Local"
        if self.owner:
            return f"worker {self.owner} (source not in the current slot map)"
        return ""

    @property
    def model(self) -> str:
        """The worker's model in operator words; empty when nothing is running."""
        if self.runtime_model:
            return self.runtime_model
        if self.run is not None:
            if self.run.model == "auto":
                return "auto (not yet reported)"
            return self.run.model or "not recorded (older run)"
        _route, via_model = via_parts(self.labels)
        return via_model


def owner_of(labels: set[str]) -> str:
    """The claiming worker's identity: its number, ``local``, or "" when unheld."""
    for label in sorted(labels):
        match = OWNER_LABEL.match(label)
        if match:
            return match.group(1)
    return LOCAL_OWNER if LOCAL_LABEL in labels else ""


def via_parts(labels: set[str]) -> tuple[str, str]:
    """The ``via:<route>/<model>`` label as a route/source and model pair.

    Canonical labels carry exactly one slash; a model segment containing
    further slashes is read by its last segment, matching the console's
    other ``via:`` readers.
    """
    for label in sorted(labels):
        match = VIA_LABEL.match(label)
        if match:
            return match.group("route"), match.group("model").rsplit("/", 1)[-1]
    return "", ""


_OPEN_NODES = "number title updatedAt url labels(first: 100) { nodes { name } }"
_SNAPSHOT_ALIAS = (
    '    snapshot: ref(qualifiedName: "refs/heads/factory-status-live") {\n'
    '      target { ... on Commit { file(path: "factory-status-snapshot.json") { text } } }\n'
    "    }\n"
)
_MIN_WHEN = datetime.min.replace(tzinfo=UTC)


def _open_items_query(*, snapshot: bool, issues: bool = True, pulls: bool = True) -> str:
    """The batched query over whichever connections are still live.

    An exhausted connection is left out entirely (with its cursor
    variable), so a later round can never re-request its first page.
    """
    variables = "$owner: String!, $name: String!"
    if issues:
        variables += ", $issuesAfter: String"
    if pulls:
        variables += ", $pullsAfter: String"
    fields = f"query({variables}) {{\n  repository(owner: $owner, name: $name) {{\n"
    if issues:
        fields += (
            "    issues(first: 100, states: OPEN, orderBy: {field: UPDATED_AT, direction: DESC}, "
            "after: $issuesAfter) {\n"
            f"      pageInfo {{ hasNextPage endCursor }}\n      nodes {{ {_OPEN_NODES} }}\n    }}\n"
        )
    if pulls:
        fields += (
            "    pullRequests(first: 100, states: OPEN, "
            "orderBy: {field: UPDATED_AT, direction: DESC}, after: $pullsAfter) {\n"
            f"      pageInfo {{ hasNextPage endCursor }}\n      nodes {{ {_OPEN_NODES} }}\n    }}\n"
        )
    return fields + (_SNAPSHOT_ALIAS if snapshot else "") + "  }\n}\n"


def _models_from_payload(payload: object) -> dict[str, tuple[str, str]]:
    """Worker runtime pairs from a decoded status-snapshot payload."""
    workers = payload.get("workers") if isinstance(payload, dict) else None
    if not isinstance(workers, list):
        return {}
    found: dict[str, tuple[str, str]] = {}
    for worker in workers:
        if not isinstance(worker, dict):
            continue
        identity = str(worker.get("worker") or "")
        source = str(worker.get("runtime_source") or "")
        if identity and source:
            found[identity] = (source, str(worker.get("runtime_model") or ""))
    return found


def _snapshot_models(repository: Obj) -> dict[str, tuple[str, str]] | None:
    """Snapshot models from the aliased GraphQL file read.

    ``None`` when the alias is absent from the reply (the caller then makes
    the REST snapshot read as before); an answered-but-empty or unreadable
    file degrades to ``{}``, exactly like the REST read.
    """
    ref = repository.get("snapshot")
    if not isinstance(ref, dict):
        return None
    text = string(obj(obj(ref.get("target")).get("file")), "text")
    if not text:
        return {}
    try:
        return _models_from_payload(json.loads(text))
    except ValueError:
        return {}


def _graphql_open_page(
    github: GitHub, *, issues_after: str | None, pulls_after: str | None, snapshot: bool
) -> Obj | None:
    """One batched open-items page, or ``None`` when GraphQL cannot answer it.

    A ``None`` cursor drops that connection from the query entirely (it is
    exhausted); ``""`` keeps it and reads its first page.
    """
    owner, name = github.repo.split("/", 1)
    query = _open_items_query(
        snapshot=snapshot, issues=issues_after is not None, pulls=pulls_after is not None
    )
    fields = [f"query={query}", f"owner={owner}", f"name={name}"]
    if issues_after:
        fields.append(f"issuesAfter={issues_after}")
    if pulls_after:
        fields.append(f"pullsAfter={pulls_after}")
    args = ["api", "graphql"] + [item for field in fields for item in ("-f", field)]
    try:
        raw = github.gh(*args)
        payload = obj(json.loads(raw) if raw.strip() else {})
    except GitHubError, ValueError:
        return None
    # A reply carrying errors may hold partial data (null connections
    # included); never read it as an empty page — fall back to REST.
    if payload.get("errors"):
        return None
    data = obj(payload.get("data"))
    repository = data.get("repository")
    return repository if isinstance(repository, dict) else None


def _connection_page(repository: Obj, key: str) -> tuple[list[Obj], bool, str] | None:
    connection = repository.get(key)
    if not isinstance(connection, dict):
        return None
    page_info = connection.get("pageInfo")
    if not isinstance(page_info, dict):
        return None
    has_next = page_info.get("hasNextPage")
    cursor = page_info.get("endCursor")
    if not isinstance(has_next, bool):
        return None
    if has_next and not (isinstance(cursor, str) and cursor):
        return None
    nodes = connection.get("nodes")
    if not isinstance(nodes, list):
        return None
    return items(nodes), has_next, cursor if isinstance(cursor, str) else ""


def _graphql_item(row: Obj, kind: str) -> Item | None:
    number = integer(row, "number")
    if number is None:
        return None
    labels = {
        name
        for name in (string(node, "name") for node in items(obj(row.get("labels")).get("nodes")))
        if name
    }
    return Item(
        kind=kind,
        number=number,
        title=string(row, "title").replace("\n", " "),
        labels=labels,
        updated=timestamp(row, "updatedAt"),
        url=string(row, "url"),
        owner=owner_of(labels),
    )


def _when(item: Item) -> datetime:
    return item.updated or _MIN_WHEN


def _dedupe_items(fetched: list[Item]) -> list[Item]:
    """Fetched items with later repeats of a (kind, number) dropped, order kept."""
    seen: set[tuple[str, int]] = set()
    unique: list[Item] = []
    for item in fetched:
        key = (item.kind, item.number)
        if key not in seen:
            seen.add(key)
            unique.append(item)
    return unique


def _open_items_batched(
    github: GitHub, *, limit: int
) -> tuple[list[Item], dict[str, tuple[str, str]] | None] | None:
    """Open issues and pull requests from batched GraphQL pages, newest first.

    Both connections ride every request until one exhausts, so each round
    costs one GraphQL call instead of two REST pages; an exhausted
    connection (``hasNextPage`` false) leaves the query for good and is
    never re-requested on its stale empty cursor. The published-status
    snapshot file rides the first round as ``snapshot: ref(...)``.
    Fetching stops only
    once each connection is exhausted or its tail is strictly older than
    the ``limit``-th newest fetched item, so the merged top-``limit``
    (the REST read's ``sort=updated`` window) is preserved exactly.
    Rounds are bounded by exhaustion, with no truncating cap: each round
    advances both connections by one 100-item page, so the worst case
    (tails tied at the threshold, which the strict-older stop cannot
    prove complete) fetches both connections to exhaustion —
    ``max(ceil(open issues / 100), ceil(open PRs / 100))`` rounds — and
    a round with no progress falls back to REST instead of spinning.
    Returns ``(items, snapshot_models)``; ``snapshot_models`` is ``None``
    when the reply omitted the alias. ``None`` overall means GraphQL
    could not answer and the caller falls back to the REST read.
    """
    if limit <= 0:
        return [], None
    fetched: list[Item] = []
    tails: dict[str, datetime | None] = {"issue": None, "pr": None}
    counts: dict[str, int] = {"issue": 0, "pr": 0}
    cursors: dict[str, str] = {"issue": "", "pr": ""}
    exhausted: dict[str, bool] = {"issue": False, "pr": False}
    snapshot: dict[str, tuple[str, str]] | None = None
    snapshot_done = False
    while not all(exhausted.values()):
        before = (cursors["issue"], cursors["pr"], len(fetched))
        repository = _graphql_open_page(
            github,
            issues_after=None if exhausted["issue"] else cursors["issue"],
            pulls_after=None if exhausted["pr"] else cursors["pr"],
            snapshot=not snapshot_done,
        )
        if repository is None:
            return None
        if not snapshot_done:
            snapshot_done = True
            snapshot = _snapshot_models(repository)
        for kind, key in (("issue", "issues"), ("pr", "pullRequests")):
            if exhausted[kind]:
                continue
            page = _connection_page(repository, key)
            if page is None:
                return None
            rows, has_next, cursor = page
            for row in rows:
                item = _graphql_item(row, kind)
                if item is not None:
                    fetched.append(item)
                    tails[kind] = item.updated
                    counts[kind] += 1
            if has_next:
                cursors[kind] = cursor
            else:
                exhausted[kind] = True
        if (cursors["issue"], cursors["pr"], len(fetched)) == before:
            return None
        unique = _dedupe_items(fetched)
        if len(unique) >= limit:
            ordered = sorted(unique, key=_when, reverse=True)
            threshold = _when(ordered[limit - 1])
            if all(
                exhausted[kind] or (counts[kind] > 0 and (tails[kind] or _MIN_WHEN) < threshold)
                for kind in ("issue", "pr")
            ):
                break
    return sorted(_dedupe_items(fetched), key=_when, reverse=True)[:limit], snapshot


def open_items(github: GitHub, *, limit: int = 300) -> list[Item]:
    """Open issues and pull requests, newest first, capped at ``limit``.

    One aliased GraphQL request per page round (both kinds together) when
    GraphQL answers; the paged REST read otherwise, with identical
    ordering and limit semantics (see :func:`_open_items_batched`).
    """
    batched = _open_items_batched(github, limit=limit)
    if batched is not None:
        return batched[0]
    return _open_items_rest(github, limit=limit)


def _open_items_rest(github: GitHub, *, limit: int = 300) -> list[Item]:
    found: list[Item] = []
    page = 1
    while len(found) < limit:
        rows = items(github.repo_api(f"issues?state=open&per_page=100&page={page}&sort=updated"))
        if not rows:
            break
        for row in rows:
            number = integer(row, "number")
            if number is None:
                continue
            labels = label_names(row)
            found.append(
                Item(
                    kind="pr" if "pull_request" in row else "issue",
                    number=number,
                    title=string(row, "title").replace("\n", " "),
                    labels=labels,
                    updated=timestamp(row, "updated_at"),
                    url=string(row, "html_url"),
                    owner=owner_of(labels),
                )
            )
        if len(rows) < 100:
            break
        page += 1
    return found[:limit]
