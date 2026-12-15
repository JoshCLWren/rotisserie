"""Who is working on what: live claims joined with running workers."""

from __future__ import annotations

import base64
import binascii
import json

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


def active_worker_runs(github: GitHub) -> dict[str, WorkerRun]:
    """Running or queued worker runs, keyed by worker identity."""
    runs: dict[str, WorkerRun] = {}
    for status in ("in_progress", "queued"):
        rows = items(
            github.repo_api(
                f"actions/workflows/{WORKER_WORKFLOW}/runs?status={status}&per_page=100"
            ),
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


def current_work(github: GitHub, *, with_session: bool = True) -> list[Item]:
    """Every open item a worker holds, with its live worker run when there is one.

    The batched open-items read carries the published snapshot in its first
    round, so the REST snapshot read runs only when that alias was absent
    (or GraphQL could not answer at all) — the degrade-to-``{}`` semantics
    of :func:`published_worker_models` are unchanged either way.
    """
    batched = _open_items_batched(github, limit=300)
    if batched is None:
        items_found: list[Item] = _open_items_rest(github, limit=300)
        reported = published_worker_models(github)
    else:
        items_found, snapshot = batched
        reported = published_worker_models(github) if snapshot is None else snapshot
    held = [item for item in items_found if item.owner]
    runs = active_worker_runs(github)
    tracker = Tracker(github)
    for item in held:
        item.run = runs.get(item.owner)
        item.runtime_source, item.runtime_model = reported.get(item.owner, ("", ""))
        if item.run is not None and with_session:
            try:
                item.run.coding_since = session_started(tracker.jobs(item.run.run_id))
            except GitHubError:
                pass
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
