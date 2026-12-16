"""``baste refill``: the coordinator's one-read view of hot lanes and the queue.

It composes reads the console already trusts -- the open-PR backlog
(``baste prs``), open items and their claims (``baste status``) and, when
cheap, main verification (``baste doctor``) -- into one answer: how many
local lanes are hot, what is claimable next, which lane to dispatch for each,
and which local claims have gone stale.

Everything here is plain data and pure policy: the command reads GitHub, then
these functions group, order and suggest. Nothing claims, dispatches or writes.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import datetime

from rotisserie.factory_console import work
from rotisserie.factory_console.service import pull_backlog

# Implementer lanes are alternated in this order so one model's backlog never
# absorbs the whole queue. Exact model IDs, as the factory roster names them.
IMPLEMENTER_MODELS = (
    "subq-savant-1.4-free",
    "muse-ember-1.1-free",
    "iceman-contributor-free",
)
# Review lanes alternate between these two. Ember is an implementer lane and is
# never suggested as a reviewer.
REVIEW_LANES = ("codex", "claude-sonnet")

GROUP_ORDER = ("needs-repair", "needs-review", "ready-to-merge")
REPAIR_BLOCKERS = frozenset(
    {"merge-conflict", "changes-requested", "checks-failing", "gate-rejected"}
)
REVIEW_BLOCKERS = frozenset({"review"})
MERGE_BLOCKERS = frozenset({"ready"})
STALE_MINUTES = 60


@dataclass(frozen=True)
class LocalClaim:
    """One open item held by a local worker (``factory:local``)."""

    target: str
    title: str
    via: str
    model: str
    labels: tuple[str, ...]
    age_minutes: float | None
    stale: bool

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


@dataclass(frozen=True)
class Queued:
    """One claimable pull request, grouped by its next blocker."""

    target: str
    title: str
    group: str
    blocker: str
    blocker_text: str
    age_hours: float
    labels: tuple[str, ...]

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


@dataclass(frozen=True)
class Suggestion:
    """One dispatch: which item, which lane, and the model that lane uses."""

    target: str
    title: str
    group: str
    lane: str
    model: str
    age_hours: float
    blocker: str

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


def group_of(blocker: str) -> str:
    """The queue group a blocker belongs to, or "" when it is not claimable."""
    if blocker in REPAIR_BLOCKERS:
        return "needs-repair"
    if blocker in REVIEW_BLOCKERS:
        return "needs-review"
    if blocker in MERGE_BLOCKERS:
        return "ready-to-merge"
    return ""


def via_of(labels: Iterable[str]) -> str:
    """The ``via:`` label's value, e.g. ``local/subq-savant-1.4-free``."""
    return next((label[4:] for label in sorted(labels) if label.startswith("via:")), "")


def model_of(via: str) -> str:
    """The model named by a ``via:`` value (the part after the route)."""
    return via.rsplit("/", 1)[-1] if "/" in via else via


def label_summary(labels: Iterable[str]) -> tuple[str, ...]:
    """The labels worth one line: everything but the bare ``factory`` label."""
    return tuple(sorted(label for label in labels if label != "factory"))


def local_claims(
    items: Iterable[work.Item],
    *,
    now: datetime,
    stale_minutes: float = STALE_MINUTES,
) -> tuple[LocalClaim, ...]:
    """Every open item carrying ``factory:local``, oldest activity first.

    Age is the item's last GitHub update, the cheapest activity signal there
    is. An unreadable timestamp is ``None`` (unknown), never zero: unknown age
    is not proof that a claim is fresh, and it is not proof that it is stale.
    """
    found: list[LocalClaim] = []
    for item in items:
        if "factory:local" not in item.labels:
            continue
        age = (
            round((now - item.updated).total_seconds() / 60, 1)
            if item.updated is not None
            else None
        )
        via = via_of(item.labels)
        found.append(
            LocalClaim(
                target=item.ref,
                title=item.title,
                via=via,
                model=model_of(via),
                labels=label_summary(item.labels),
                age_minutes=age,
                stale=age is not None and age > stale_minutes,
            )
        )
    found.sort(key=lambda claim: (-(claim.age_minutes or 0), claim.target))
    return tuple(found)


def hot(claims: Sequence[LocalClaim], target: int) -> dict[str, int]:
    """The hot count against its target: stale claims do not keep a lane hot."""
    live = sum(1 for claim in claims if not claim.stale)
    return {"count": live, "target": target, "gap": max(target - live, 0)}


def queue_groups(
    pulls: Iterable[pull_backlog.Pull],
    *,
    fresh_local: frozenset[int] = frozenset(),
) -> dict[str, tuple[Queued, ...]]:
    """Group claimable pulls by next blocker, oldest first inside each group.

    A pull is not claimable while a worker owns it (``factory:<digits>``) or a
    fresh local claim holds it (``factory:local``). A stale local claim is not
    fresh: it is listed for release, not treated as ownership.
    """
    groups: dict[str, list[Queued]] = {name: [] for name in GROUP_ORDER}
    for pull in pulls:
        # Numeric owners only here: a local claim is ownership solely while
        # fresh, which the ``fresh_local`` check below decides.
        if any(work.OWNER_LABEL.fullmatch(label) for label in pull.labels):
            continue
        if pull.number in fresh_local:
            continue
        group = group_of(pull.blocker)
        if not group:
            continue
        groups[group].append(
            Queued(
                target=f"pr:{pull.number}",
                title=pull.title,
                group=group,
                blocker=pull.blocker,
                blocker_text=pull.blocker_text,
                age_hours=pull.age_hours,
                labels=label_summary(pull.labels),
            )
        )
    for rows in groups.values():
        rows.sort(key=lambda row: (-row.age_hours, row.target))
    return {name: tuple(rows) for name, rows in groups.items()}


def dispatch(
    groups: Mapping[str, Sequence[Queued]],
    *,
    limit: int,
) -> tuple[Suggestion, ...]:
    """Main-breakage items first, then the oldest claimable, each with its lane's next model.

    Repair items alternate through the implementer lanes; review items
    alternate between the review lanes. Ready items need the merge drain, not
    a worker, so they carry no model.
    """
    rows = [row for name in GROUP_ORDER for row in groups.get(name, ())]
    # Main-breakage fixes outrank age: while main is red they are the only
    # pieces that may merge, so the waiting fix dispatches first.
    rows.sort(
        key=lambda row: (0 if "main-breakage" in row.labels else 1, -row.age_hours, row.target)
    )
    repair = review = 0
    found: list[Suggestion] = []
    for row in rows[: max(limit, 0)]:
        if row.group == "needs-repair":
            lane, model = "repair", IMPLEMENTER_MODELS[repair % len(IMPLEMENTER_MODELS)]
            repair += 1
        elif row.group == "needs-review":
            lane, model = "review", REVIEW_LANES[review % len(REVIEW_LANES)]
            review += 1
        else:
            lane, model = "merge", ""
        found.append(
            Suggestion(
                target=row.target,
                title=row.title,
                group=row.group,
                lane=lane,
                model=model,
                age_hours=row.age_hours,
                blocker=row.blocker,
            )
        )
    return tuple(found)


def ready_breakage_counts(pulls: Iterable[pull_backlog.Pull]) -> tuple[int, int]:
    """Ready-to-merge PRs as (carrying main-breakage, without it)."""
    labeled = unlabeled = 0
    for pull in pulls:
        if pull.blocker != "ready":
            continue
        if "main-breakage" in pull.labels:
            labeled += 1
        else:
            unlabeled += 1
    return labeled, unlabeled


def main_caution(
    state: str,
    *,
    ready: int,
    main_breakage: int = 0,
    labeled_ready: int = 0,
    unlabeled_ready: int = 0,
) -> str:
    """One line about what main's state means for the queue that is waiting."""
    waiting = f" {ready} ready merge(s) wait." if ready else ""
    if state == "red":
        allowed = (
            f" {main_breakage} main-breakage PR(s) may still merge."
            if main_breakage
            else " No main-breakage PR is waiting."
        )
        preview = (
            f" {unlabeled_ready} unlabeled ready PR(s) may be preview-validated with a"
            " synthetic merged-tree CI run; add main-breakage to a main-repair PR for the"
            " fast lane."
            if unlabeled_ready and not labeled_ready
            else ""
        )
        return (
            "Main is red: main-breakage PRs use the direct fast lane until main is repaired."
            f"{waiting}{allowed}{preview}"
        )
    if state == "pending":
        return f"Main product CI is still running; merges wait for it.{waiting}"
    if state == "unverified":
        return f"Main has no product CI verdict yet; merges wait for it.{waiting}"
    if state == "green":
        return "Main is green; ready merges can drain."
    return f"Main verification is unknown; merges may wait.{waiting}"
