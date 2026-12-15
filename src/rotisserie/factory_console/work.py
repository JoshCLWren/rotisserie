"""Who is working on what: live claims joined with running workers."""

from __future__ import annotations

import base64
import binascii
import json
import re
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime

from rotisserie.factory_console import runtime
from rotisserie.factory_console.github import (
    GitHub,
    GitHubError,
    Obj,
    integer,
    items,
    label_names,
    string,
    timestamp,
)
from rotisserie.factory_console.tracker import WORKER_WORKFLOW, Tracker, session_started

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


def open_items(github: GitHub, *, limit: int = 300) -> list[Item]:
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


def _runs_for_status(github: GitHub, status: str) -> dict[str, WorkerRun]:
    """Worker runs with one status, keyed by worker identity."""
    runs: dict[str, WorkerRun] = {}
    rows = items(
        github.repo_api(f"actions/workflows/{WORKER_WORKFLOW}/runs?status={status}&per_page=100"),
        "workflow_runs",
    )
    for row in rows:
        match = WORKER_TITLE.match(string(row, "display_title"))
        run_id = integer(row, "id")
        if match is None or run_id is None:
            continue
        runs.setdefault(
            match.group(1),
            WorkerRun(
                run_id,
                match.group(1),
                string(row, "status"),
                timestamp(row, "run_started_at") or timestamp(row, "created_at"),
                string(row, "html_url"),
                model=(match.group("model") or "").strip(),
            ),
        )
    return runs


def active_worker_runs(github: GitHub) -> dict[str, WorkerRun]:
    """Running or queued worker runs, keyed by worker identity (running wins)."""
    runs = _runs_for_status(github, "in_progress")
    for worker, run in _runs_for_status(github, "queued").items():
        runs.setdefault(worker, run)
    return runs


def published_worker_models(github: GitHub) -> dict[str, tuple[str, str]]:
    """The last runtime source/model each worker reported in the published snapshot.

    The status page is written by the trusted status job, not the model job, so
    this read is safe from the operator console. A missing or unreadable
    snapshot degrades to the configured slot label instead of failing status.
    """
    try:
        row = github.repo_api("contents/factory-status-snapshot.json?ref=factory-status-live")
        if not isinstance(row, dict):
            return {}
        encoded = string(row, "content")
        if not encoded:
            return {}
        payload = json.loads(base64.b64decode(encoded))
    except GitHubError, ValueError, binascii.Error, json.JSONDecodeError:
        return {}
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


SESSION_JOBS_WORKERS = 6


def _session_starts(github: GitHub, run_ids: Sequence[int]) -> dict[int, datetime | None]:
    """When each run's model session began, fetched in parallel, bounded.

    One jobs read per distinct run id, on per-task client clones (doctor's
    pattern): each clone carries the parent's deadline and its own call
    count, summed back into the parent when the pool drains. Results are
    gathered in ``run_ids`` order regardless of completion order, and a
    run whose jobs read fails with :class:`GitHubError` keeps ``None`` —
    exactly the per-item isolation the sequential loop had.
    """
    if not run_ids:
        return {}
    clones = [github.clone() for _ in run_ids]
    for clone in clones:
        clone.deadline = github.deadline

    def read(run_id: int, client: GitHub) -> datetime | None:
        try:
            return session_started(Tracker(client).jobs(run_id))
        except GitHubError:
            return None

    workers = min(SESSION_JOBS_WORKERS, len(run_ids))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        starts = list(pool.map(read, run_ids, clones))
    github.calls += sum(clone.calls for clone in clones)
    return dict(zip(run_ids, starts, strict=True))


def current_work(github: GitHub, *, with_session: bool = True) -> list[Item]:
    """Every open item a worker holds, with its live worker run when there is one.

    The four list-level reads (open items, both run listings, the published
    snapshot) are independent, so they run concurrently on cloned clients
    (shared memo, so identical reads still coalesce). Results, precedence
    (in-progress before queued), ordering, and error semantics match the
    sequential form: listing failures propagate, the snapshot degrades to
    ``{}``, and per-item session failures stay swallowed below (in the
    parallel session-start fetch that follows).
    """
    clones = [github.clone() for _ in range(4)]
    for clone in clones:
        clone.deadline = github.deadline
    with ThreadPoolExecutor(max_workers=4) as pool:
        open_future = pool.submit(open_items, clones[0])
        running_future = pool.submit(_runs_for_status, clones[1], "in_progress")
        queued_future = pool.submit(_runs_for_status, clones[2], "queued")
        reported_future = pool.submit(published_worker_models, clones[3])
        held = [item for item in open_future.result() if item.owner]
        runs = running_future.result()
        for worker, run in queued_future.result().items():
            runs.setdefault(worker, run)
        reported = reported_future.result()
    github.calls += sum(clone.calls for clone in clones)
    for item in held:
        item.run = runs.get(item.owner)
        item.runtime_source, item.runtime_model = reported.get(item.owner, ("", ""))
    if with_session:
        run_ids = list(dict.fromkeys(item.run.run_id for item in held if item.run is not None))
        starts = _session_starts(github, run_ids)
        for item in held:
            if item.run is not None:
                item.run.coding_since = starts.get(item.run.run_id)
    return sorted(
        held, key=lambda item: item.run.started.timestamp() if item.run and item.run.started else 0
    )


def lookup(github: GitHub, kind: str, number: int) -> Item:
    row = github.repo_api(f"issues/{number}")
    labels = label_names(row if isinstance(row, dict) else {})
    data: Obj = row if isinstance(row, dict) else {}
    item = Item(
        kind="pr" if "pull_request" in data else "issue",
        number=number,
        title=string(data, "title"),
        labels=labels,
        updated=timestamp(data, "updated_at"),
        url=string(data, "html_url"),
        owner=owner_of(labels),
    )
    if item.owner:
        item.run = active_worker_runs(github).get(item.owner)
        item.runtime_source, item.runtime_model = published_worker_models(github).get(
            item.owner, ("", "")
        )
    return item


def one_per_worker(work: list[Item]) -> list[Item]:
    """One entry per worker: a worker holds an issue and its pull request together.

    ``status`` and ``report`` both count work this way, so their numbers agree.
    """
    by_worker: dict[str, list[Item]] = {}
    for item in work:
        # Distinct local sessions share the ``local`` owner; their ``via:``
        # label is the only session signal the labels carry, so group by it.
        key = item.owner
        if key == LOCAL_OWNER:
            route, via_model = via_parts(item.labels)
            key = f"{LOCAL_OWNER}:{route}/{via_model}" if route else LOCAL_OWNER
        by_worker.setdefault(key, []).append(item)
    merged: list[Item] = []
    for held in by_worker.values():
        pr = next((item for item in held if item.kind == "pr"), None)
        issue = next((item for item in held if item.kind == "issue"), None)
        main = pr or held[0]
        if pr is not None and issue is not None:
            main.title = f"{issue.title}  (issue #{issue.number})"
        merged.append(main)
    return merged
