"""Items the factory keeps sending workers to without moving them toward merge.

The rule is the factory's own (``factory_item_loop``), so ``baste turning``,
``recap``, ``doctor``, the control rooms and the dispatcher's breaker agree.
Bounded reads: one worker-run list over the loop window (at most three pages),
the persist job of at most ``LIMIT`` finished runs (a finished job's log is
cached for good once read), and one open pull-request list. ``parked`` adds
one search and at most ``MAX_HISTORY_PAGES`` comment pages for each of
``PARKED_LIMIT`` PRs, and an unreadable page is an error, never an empty park.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from types import ModuleType
from typing import Any

from rotisserie.factory_console import runtime
from rotisserie.factory_console.github import (
    GitHub,
    GitHubError,
    Obj,
    integer,
    job_name,
    label_names,
    obj,
    string,
    timestamp,
)
from rotisserie.factory_console.service import failures, incident, review
from rotisserie.factory_console.service.report import search
from rotisserie.factory_console.tracker import WORKER_WORKFLOW, Tracker, completed, run_version
from rotisserie.factory_console.verdicts import Result, outcome_class, parse_outcome

LIMIT = 60
PARKED_LIMIT = 10
PARK_LOOKBACK = timedelta(days=30)
PAGE = 100
MAX_HISTORY_PAGES = 30
INCIDENT_NEXT = (
    "Incident work: the loop breaker does not hold it. `baste incident` lists incidents."
)


class IncompleteHistory(RuntimeError):
    """The trusted park comment history could not be read completely."""


def rule() -> ModuleType:
    return runtime.module("factory_item_loop")


def is_incident(pr: Mapping[str, Any], incident_issues: Collection[int]) -> bool:
    return bool(incident_issues) and (
        runtime.module("factory_incident").linked_issue(pr) in incident_issues
    )


def mark_incidents(
    rows: Sequence[dict[str, object]], pulls: Sequence[Obj], incident_issues: Collection[int]
) -> None:
    """Flag each loop or park row whose PR is an active incident's work."""
    by_number = {integer(pr, "number") or 0: pr for pr in pulls}
    for row in rows:
        pr = by_number.get(int(str(row.get("number") or 0)), {})
        row["incident"] = is_incident(pr, incident_issues)
        if row["incident"] and "target" in row:
            row["next"] = INCIDENT_NEXT


def read_run(tracker: Tracker, run: Obj) -> tuple[str, Any] | None:
    """(target, Run) from one finished run's persisted outcome-class line."""
    finished = timestamp(run, "updated_at")
    run_id = integer(run, "id")
    if string(run, "status") != "completed" or finished is None or run_id is None:
        return None
    try:
        jobs = tracker.jobs(run_id, version=run_version(run))
    except GitHubError:
        return None
    persist = next((j for j in jobs if job_name(j).startswith(failures.PERSIST_JOB)), None)
    if persist is None:
        return None
    try:
        log = tracker.log(integer(persist, "id") or 0, final=completed(persist))
    except GitHubError:
        return None
    found = outcome_class(log)
    target = found.get("target", "")
    if not target.startswith(("pr:", "issue:")) or not found.get("class"):
        return None
    verdict = parse_outcome(log)
    item = rule().Run(
        at=finished,
        kind=found.get("kind", ""),
        model=found.get("model", ""),
        outcome=found["class"],
        url=string(run, "html_url"),
        delivered=verdict is not None and verdict.result == Result.DELIVERED,
        infra_review_failure=found.get("infra") == "1",
        head=found.get("head", ""),
    )
    return target, item


def scan(
    github: GitHub,
    *,
    now: datetime,
    tracker: Tracker | None = None,
    runs: Sequence[Obj] | None = None,
    pulls: Sequence[Obj] | None = None,
    parked: Sequence[int] = (),
    incident_issues: Collection[int] = (),
) -> list[dict[str, object]]:
    """Every looping open PR, worst first, with its title, link and runs."""
    module = rule()
    threshold, window = module.limits()
    start = now - timedelta(seconds=window)
    if runs is None:
        iso = start.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        runs = failures.runs_since(github, WORKER_WORKFLOW, iso)
    finished = [
        run
        for run in runs
        if string(run, "status") == "completed"
        and (done := timestamp(run, "updated_at")) is not None
        and done > start
    ]
    finished.sort(key=lambda run: string(run, "updated_at"), reverse=True)
    reader = tracker or Tracker(github)
    with ThreadPoolExecutor(max_workers=6) as pool:
        read = list(pool.map(lambda run: read_run(reader, run), finished[:LIMIT]))
    by_target: dict[str, list[Any]] = {}
    for row in read:
        if row is not None:
            by_target.setdefault(row[0], []).append(row[1])
    open_rows = list(pulls) if pulls is not None else review.open_pulls(github)
    by_number = {integer(pr, "number") or 0: pr for pr in open_rows}
    found = module.find(
        by_target,
        now=now,
        open_items={f"pr:{n}": label_names(pr) for n, pr in by_number.items() if n},
        current_heads={
            f"pr:{n}": string(obj(pr.get("head")), "sha") for n, pr in by_number.items() if n
        },
        threshold=threshold,
        window_seconds=window,
    )
    rows: list[dict[str, object]] = []
    for item in found:
        pr = by_number[item.number]
        rows.append(
            {
                **item.to_dict(),
                "number": item.number,
                "title": string(pr, "title"),
                "url": string(pr, "html_url"),
                "parked": item.number in parked,
                "owner": module.bypassed(label_names(pr)),
            }
        )
    mark_incidents(rows, open_rows, incident_issues)
    return rows


def live(
    github: GitHub, *, now: datetime, tracker: Tracker | None = None
) -> list[dict[str, object]]:
    """``scan`` over the open PRs, each row marked when it is an active incident's work."""
    pulls = review.open_pulls(github)
    rows = scan(github, now=now, tracker=tracker, pulls=pulls)
    if rows:
        mark_incidents(rows, pulls, incident.active_issues(github))
    return rows


def _strict_page(github: GitHub, path: str, page: int) -> list[Obj]:
    """One provably well-formed comment page, or :class:`IncompleteHistory`."""
    where = f"{path} page {page}"
    join = "&" if "?" in path else "?"
    try:
        payload = github.repo_api(f"{path}{join}per_page={PAGE}&page={page}")
    except GitHubError as exc:
        raise IncompleteHistory(f"could not read {where}: {exc}") from exc
    if not isinstance(payload, list):
        raise IncompleteHistory(f"malformed {where}: expected a list of comments")
    if len(payload) > PAGE:
        raise IncompleteHistory(f"malformed {where}: more than {PAGE} comments")
    rows: list[Obj] = []
    for row in payload:
        if not isinstance(row, dict):
            raise IncompleteHistory(f"malformed {where}: a comment was not an object")
        rows.append(row)
    return rows


def comment_history(
    github: GitHub, number: int, *, since: str = "", limit: int = MAX_HISTORY_PAGES
) -> list[Obj]:
    """Every comment page for a PR, or :class:`IncompleteHistory`.

    Completeness is proven only by a short, well-formed page, or by a provably
    empty probe after the last allowed full page. A failed fetch, an empty
    body, a malformed page or a history past the cap raises instead of reading
    as "no park": a partial history must never decide that a pull request is
    unparked. This mirrors the strict paged-history authority in
    ``factory_review_exclusion`` (on an unmerged branch when written) and
    should converge on it once that lands.
    """
    path = f"issues/{number}/comments"
    if since:
        path += f"?since={since}"
    rows: list[Obj] = []
    for page in range(1, limit + 1):
        batch = _strict_page(github, path, page)
        rows += batch
        if len(batch) < PAGE:
            return rows
    if _strict_page(github, path, limit + 1):
        raise IncompleteHistory(f"history continues past the {limit}-page cap at {path}")
    return rows


def park_hold(records: Sequence[Obj], *, pr: int, head: str) -> dict[str, str] | None:
    """The park still on at ``head``, or None when a later release ended it.

    A park and its release are both trusted self-heal comments. Only the newest
    one at the current head decides the hold, exactly as the store does.
    """
    rules = runtime.module("factory_self_heal_rules")
    holds = [
        heal
        for heal in rules.heals(records, pr=pr)
        if heal["kind"] in (rules.LOOP_PARKED, rules.LOOP_RELEASED) and heal["head"] == head
    ]
    return holds[-1] if holds and holds[-1]["kind"] == rules.LOOP_PARKED else None


def park_at(github: GitHub, *, pull: Obj, now: datetime) -> dict[str, str] | None:
    """The park on one PR at its current head, read from its trusted comments."""
    number = integer(pull, "number") or 0
    head = string(obj(pull.get("head")), "sha")
    if not number:
        raise IncompleteHistory("the pull request number is unreadable")
    if not head:
        raise IncompleteHistory(f"PR #{number}: its head is unreadable, so its park is unknown")
    since = (now - PARK_LOOKBACK).astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    records = comment_history(github, number, since=since)
    return park_hold(records, pr=number, head=head)


@dataclass(frozen=True)
class ParkRelease:
    """The store's answer to a park release.

    ``released`` is True when a live park was ended (which also re-ages the
    item's attempt window); False with no ``problem`` means the store held no
    park to end, so nothing is left to close the PR again. ``problem`` names a
    real failure: the caller must not reopen.
    """

    released: bool
    problem: str = ""

    @property
    def failed(self) -> bool:
        return bool(self.problem)


def latest_roster_pass(github: GitHub) -> dict[str, object] | None:
    """The newest roster-pass telemetry event from the store, or None.

    None means the store is not configured here or no pass has been
    recorded yet; a malformed payload also reads as None rather than a
    fabricated pass. Store errors propagate to the caller.
    """
    turso = runtime.module("factory_turso_loops")
    result = turso.latest_roster_pass(github.repo)
    if not isinstance(result, dict):
        return None
    reads = result.get("reads")
    return {
        "at": result.get("at"),
        "duration_seconds": result.get("duration_seconds"),
        "reads": reads if isinstance(reads, dict) else {},
    }


def release_park(github: GitHub, number: int, head: str, ref: str) -> ParkRelease:
    """End a park in the factory store (the same call a targeted run makes).

    A store error is returned as a failure, never hidden: reopening while the
    store park is live is exactly the useless reopen this command prevents.
    """
    try:
        turso = runtime.module("factory_turso_loops")
        released = turso.release(github.repo, number, head, ref)
    except Exception as exc:  # noqa: BLE001 - report a store failure, never swallow it
        return ParkRelease(False, f"the factory store release failed: {exc}")
    if released is True:
        return ParkRelease(True)
    if released is False:
        return ParkRelease(False)
    return ParkRelease(
        False,
        f"the factory store release returned {released!r}, not a boolean: whether the park "
        "was released is unknown",
    )


def parked(
    github: GitHub,
    *,
    now: datetime,
    pulls: Sequence[Obj],
    limit: int = PARKED_LIMIT,
    incident_issues: Collection[int] = (),
) -> list[dict[str, object]]:
    """Open PRs the factory parked at their current head, in any stage (the hold is still on)."""
    by_number = {integer(pr, "number") or 0: pr for pr in pulls}
    since = (now - PARK_LOOKBACK).astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    query = f'repo:{github.repo} is:pr is:open "Factory self-heal" "Parked" in:comments'
    rows: list[dict[str, object]] = []
    for hit in search(github, query)[:limit]:
        number = integer(hit, "number") or 0
        pr = by_number.get(number)
        if pr is None:
            continue
        head = string(obj(pr.get("head")), "sha")
        if not head:
            raise IncompleteHistory(f"PR #{number}: its head is unreadable, so its park is unknown")
        records = comment_history(github, number, since=since)
        hold = park_hold(records, pr=number, head=head)
        if hold is not None:
            rows.append(
                {
                    "number": number,
                    "title": string(pr, "title"),
                    "url": string(pr, "html_url"),
                    "head": head,
                    "ref": hold["ref"],
                    "text": hold["text"],
                }
            )
    mark_incidents(rows, pulls, incident_issues)
    return rows


def summary(rows: Sequence[dict[str, object]]) -> str:
    if not rows:
        return ""
    first = sorted(rows, key=lambda row: bool(row.get("incident")))[0]
    more = f" and {len(rows) - 1} more" if len(rows) > 1 else ""
    state = "is incident work, not held" if first.get("incident") else "is looping"
    return f"{first['title'] or first['target']} {state}{more}: {first['text']}"
