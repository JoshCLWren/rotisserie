"""Split status: each issue held for a split, its split runs, rejections and result.

The intake guard holds an oversized or umbrella issue, the self-heal sweep sends
split runs (``factory_self_heal_split``) and creates the children from a valid
plan. Read bounded GitHub history and, only for accepted handoffs in complete
history, read the exact trusted plan event keys in one store query.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from typing import Any

from rotisserie.factory_console import runtime
from rotisserie.factory_console.github import GitHub, Obj, integer, items, string
from rotisserie.factory_console.service import split_plan_inventory
from rotisserie.factory_console.service.report import search

LIMIT = 20
PAGES = 3
HOLD_LABELS = ("factory%3Aneeds-split", "umbrella")
REQUEST_TEXT = "needs a split before the factory takes it"


@dataclass(frozen=True)
class Split:
    issue: int
    title: str
    url: str
    state: str
    requested_at: str
    requests: int
    runs: list[dict[str, Any]] = field(default_factory=list)
    max_runs: int = 0
    done_at: str = ""
    children: int = 0

    @property
    def used_runs(self) -> int:
        return sum(run["end"] != "store-failed" for run in self.runs)

    def to_dict(self) -> dict[str, object]:
        return {**asdict(self), "used_runs": self.used_runs}


def state(record: dict[str, Any], max_runs: int, *, plan_stored: bool | None = None) -> str:
    runs = record["runs"]
    if record["done_at"]:
        return f"done: {record['children']} child issues"
    if not runs:
        return "waiting for a split run"
    last = runs[-1]
    if not last["end"]:
        return "split run in progress"
    if last["end"] in {"handoff", "store-failed"} and plan_stored is not None:
        if plan_stored:
            return "plan accepted; trusted plan is stored"
        return "plan accepted; no trusted plan is stored" + (
            "; retry start unconfirmed" if last["end"] == "store-failed" else ""
        )
    if last["end"] == "handoff":
        return "plan accepted; storage not confirmed by this view"
    if last["end"] == "store-failed":
        return "plan accepted but store write not confirmed; retry start unconfirmed"
    used = [run for run in runs if run["end"] != "store-failed"]
    if len(used) >= max_runs and all(run["end"] == "rejected" for run in used):
        return f"held: {max_runs} split plans rejected, no fallback"
    if last["end"] == "released":
        if len(used) >= max_runs:
            return f"held: {max_runs} split runs used, no plan accepted"
        return "split run ended without a plan; retry pending"
    if last["reason"]:
        return "plan rejected; the next split run starts on the next sweep"
    return "plan rejected with no recorded reason; the next split run starts on the next sweep"


def _comments(github: GitHub, number: int) -> tuple[list[Obj], bool]:
    found: list[Obj] = []
    for page in range(1, PAGES + 1):
        raw = github.repo_api(f"issues/{number}/comments?per_page=100&page={page}")
        rows = items(raw)
        found += rows
        if not isinstance(raw, list) or len(rows) != len(raw):
            return found, False
        if len(rows) < 100:
            return found, True
    return found, False


def recent(github: GitHub, *, since: datetime, limit: int = LIMIT) -> list[Split]:
    plans = runtime.module("factory_split_plan")
    iso = since.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    listed: dict[int, Obj] = {}
    for label in HOLD_LABELS:
        for row in items(github.repo_api(f"issues?labels={label}&state=open&per_page=100")):
            if "pull_request" not in row and integer(row, "number"):
                listed[integer(row, "number") or 0] = row
    query = f'repo:{github.repo} is:issue "{REQUEST_TEXT}" in:comments updated:>={iso}'
    for row in search(github, query):
        listed.setdefault(integer(row, "number") or 0, row)
    records: dict[int, dict[str, Any]] = {}
    accepted: list[int] = []
    for number in sorted(listed, reverse=True)[:limit]:
        notes, complete = _comments(github, number)
        record = plans.history(notes, plans.handoffs.issue_releases(github.repo, number), number)
        records[number] = record
        runs = record["runs"]
        if (
            complete
            and not record["done_at"]
            and runs
            and runs[-1]["end"] in {"handoff", "store-failed"}
        ):
            accepted.append(number)

    try:
        stored: set[int] | None = split_plan_inventory.stored_plans(github.repo, accepted)
    except Exception:  # noqa: BLE001 - an unavailable store cannot prove absence
        stored = None

    found: list[Split] = []
    for number, record in records.items():
        row = listed[number]
        plan_stored = number in stored if stored is not None and number in accepted else None
        found.append(
            Split(
                issue=number,
                title=string(row, "title"),
                url=string(row, "html_url"),
                state=state(record, plans.MAX_DISPATCHES, plan_stored=plan_stored),
                requested_at=record["requested_at"],
                requests=record["requests"],
                runs=record["runs"],
                max_runs=plans.MAX_DISPATCHES,
                done_at=record["done_at"],
                children=record["children"],
            )
        )
    return found
