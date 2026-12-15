"""Who is working on what: live claims joined with running workers."""

from __future__ import annotations

import base64
import binascii
import json
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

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
from rotisserie.factory_console.work_open_items import (
    LOCAL_OWNER,
    WORKER_TITLE,
    _models_from_payload,
    _open_items_batched,
    _open_items_rest,
    owner_of,
    via_parts,
)
from rotisserie.factory_console.work_open_items import OWNER_LABEL as OWNER_LABEL
from rotisserie.factory_console.work_open_items import Item as Item
from rotisserie.factory_console.work_open_items import WorkerRun as WorkerRun
from rotisserie.factory_console.work_open_items import _connection_page as _connection_page
from rotisserie.factory_console.work_open_items import _graphql_open_page as _graphql_open_page
from rotisserie.factory_console.work_open_items import open_items as open_items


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
    return _models_from_payload(payload)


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


def _open_items_and_snapshot(
    github: GitHub,
) -> tuple[list[Item], dict[str, tuple[str, str]]]:
    """Open items plus published snapshot models, preferring the batched read.

    The batched GraphQL read carries the snapshot in its first round, so
    the REST snapshot read runs only when that alias was absent (or
    GraphQL could not answer at all) — the degrade-to-``{}`` semantics of
    :func:`published_worker_models` are unchanged either way.
    """
    batched = _open_items_batched(github, limit=300)
    if batched is None:
        return _open_items_rest(github, limit=300), published_worker_models(github)
    found, snapshot = batched
    return found, published_worker_models(github) if snapshot is None else snapshot


def current_work(github: GitHub, *, with_session: bool = True) -> list[Item]:
    """Every open item a worker holds, with its live worker run when there is one.

    The list-level reads are independent, so they run concurrently on
    cloned clients (shared memo, so identical reads still coalesce): the
    batched open-items read (which carries the published snapshot in its
    first GraphQL round, falling back to the REST snapshot read inside
    that lane only when the alias was absent or GraphQL could not answer)
    and both worker-run listings. Results, precedence (in-progress before
    queued), ordering, and error semantics match the sequential form:
    listing failures propagate, the snapshot degrades to ``{}``, and
    per-item session failures stay swallowed below (in the parallel
    session-start fetch that follows).
    """
    clones = [github.clone() for _ in range(3)]
    for clone in clones:
        clone.deadline = github.deadline
    with ThreadPoolExecutor(max_workers=3) as pool:
        open_future = pool.submit(_open_items_and_snapshot, clones[0])
        running_future = pool.submit(_runs_for_status, clones[1], "in_progress")
        queued_future = pool.submit(_runs_for_status, clones[2], "queued")
        items_found, reported = open_future.result()
        held = [item for item in items_found if item.owner]
        runs = running_future.result()
        for worker, run in queued_future.result().items():
            runs.setdefault(worker, run)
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
