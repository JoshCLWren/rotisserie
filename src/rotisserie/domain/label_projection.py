"""Expected ownership and stage labels, projected from the factory store (issue #742).

Pure and deterministic: the caller passes one item's labels plus the store facts
(lease holder and stage record) and gets the label set the item should carry.

Label classes:

* **Projected** -- ownership (``factory:unowned``, ``factory:claimed``,
  ``factory:<n>``, ``agent:<name>``) and stage (:data:`STAGE_LABELS`). Only these
  change, plus the ``factory`` marker (added with a worker owner) and
  ``factory:available`` (dropped beside an owner).

An ``agent:<name>`` label is a claim request until the store records it and the
owner label after: with a live outside claim the projection keeps exactly the
label the store's client names, and with no claim it keeps a lone request for the
claim controller to answer. It never removes the last agent label of an
unclaimed item, because that would cancel a request that is still being read.
* **Blocked-reason** (:data:`BLOCKED_REASON_LABELS`) -- never added or removed
  here (the dependency reconciler and people own them). ``factory:blocked`` and
  ``ralph-status:blocked`` also freeze the stage.
* **Human-authored** -- every other label (priority, bug, epic, area, ``via:``,
  ``ralph-status:*`` ...). Never touched.

``factory:local`` is a claim that exists only as a label: the local lane writes
no store lease yet, so it is never removed here.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Literal

FACTORY = "factory"
UNOWNED = "factory:unowned"
CLAIMED = "factory:claimed"
LOCAL = "factory:local"
AVAILABLE = "factory:available"
BUILDING = "factory:building"
# In precedence order: an item carrying several is read as the first.
STAGE_LABELS = (
    "factory:ready",
    "factory:review",
    "factory:changes-requested",
    "factory:ci",
    BUILDING,
)
STAGE_BLOCKERS = frozenset({"factory:blocked", "ralph-status:blocked"})
BLOCKED_REASON_LABELS = STAGE_BLOCKERS | {
    "needs-human",
    "do-not-merge",
    "security-review",
    "wontfix",
    "invalid",
    "duplicate",
}
DONE = "ralph-status:done"
AGENT_PREFIX = "agent:"
_AGENT_OWNER = re.compile(r"^agent:[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_WORKER_OWNER = re.compile(r"^factory:[1-9][0-9]*$")

# worker: a factory worker lease. external: an outside claim taken through the
# store. label-claim: an outside claim made with ``factory:claimed``. unsettled:
# a slot, controller operation or expired lease, which names no owner label.
HolderKind = Literal["none", "worker", "external", "label-claim", "unsettled"]
Provenance = Literal["recorded", "inferred"]


@dataclass(frozen=True)
class Holder:
    kind: HolderKind
    worker: str = ""
    # The owner label the store's outside claim names (agent:<name> or
    # factory:claimed), resolved by the caller from the claim client.
    label: str = ""


NO_HOLDER = Holder("none")


@dataclass(frozen=True)
class StageRecord:
    """The store's stage for one item. ``inferred`` rows were copied from labels."""

    stage: str | None
    provenance: Provenance


@dataclass(frozen=True)
class ItemFacts:
    labels: frozenset[str]
    holder: Holder
    stage: StageRecord | None = None
    manual_only: bool = False


@dataclass(frozen=True)
class Projection:
    current: frozenset[str]
    expected: frozenset[str]
    notes: tuple[str, ...] = ()

    @property
    def add(self) -> tuple[str, ...]:
        return tuple(sorted(self.expected - self.current))

    @property
    def remove(self) -> tuple[str, ...]:
        return tuple(sorted(self.current - self.expected))

    @property
    def drift(self) -> bool:
        return self.current != self.expected


def is_owner_label(label: str) -> bool:
    return (
        label in (UNOWNED, CLAIMED, LOCAL)
        or _WORKER_OWNER.fullmatch(label) is not None
        or _AGENT_OWNER.fullmatch(label) is not None
    )


def stage_from_labels(labels: Iterable[str]) -> str | None:
    """The stage a label set shows, for the ``inferred`` backfill."""
    present = set(labels)
    return next((label for label in STAGE_LABELS if label in present), None)


def managed(labels: frozenset[str]) -> bool:
    """Whether the factory's labels are on this item at all."""
    return FACTORY in labels or any(is_owner_label(v) or v in STAGE_LABELS for v in labels)


def project(facts: ItemFacts) -> Projection:
    current = facts.labels

    def unchanged(*notes: str) -> Projection:
        return Projection(current, current, notes)

    if facts.manual_only:
        return unchanged("manual-only: never written")
    if DONE in current:
        return unchanged("done: left to settlement")
    if facts.holder.kind == "none" and not managed(current):
        return unchanged()
    labels = set(current)
    notes: list[str] = []
    _ownership(facts.holder, labels, notes)
    _stage(facts.stage, labels, notes)
    return Projection(current, frozenset(labels), tuple(notes))


def _ownership(holder: Holder, labels: set[str], notes: list[str]) -> None:
    owners = {label for label in labels if is_owner_label(label)}
    workers = {label for label in owners if _WORKER_OWNER.fullmatch(label)}
    agents = {label for label in owners if _AGENT_OWNER.fullmatch(label)}
    if holder.kind == "unsettled":
        notes.append("unsettled lease (slot, operation or expired): owner left as is")
    elif holder.kind == "worker":
        if LOCAL in owners:
            notes.append("factory:local beside a worker lease: owner left for a person")
            return
        wanted = f"factory:{holder.worker}"
        labels.difference_update(owners | {AVAILABLE})
        labels.update((FACTORY, wanted))
    elif holder.kind == "label-claim":
        labels.difference_update(owners - {CLAIMED, LOCAL})
        labels.difference_update({AVAILABLE})
        labels.add(CLAIMED)
    elif holder.kind == "external":
        labels.difference_update({UNOWNED, AVAILABLE})
        if holder.label:
            # The store names the one owner: its label replaces every other.
            labels.difference_update(owners - {holder.label, LOCAL})
            labels.add(holder.label)
            labels.add(FACTORY)
        else:
            # A store-only outside claim no label names: drop the factory
            # owners it contradicts, keep an agent label as the only clue.
            labels.difference_update(workers)
            notes.append("outside claim with no matching owner label")
    elif LOCAL in owners:
        notes.append("factory:local has no store lease: label-only local claim kept")
        labels.difference_update(workers | {UNOWNED})
    elif agents:
        # A claim request the store has not answered yet: the claim controller
        # decides it, so neither unowned nor a worker label may sit beside it.
        labels.difference_update(workers | {UNOWNED})
        notes.append("agent claim request: left to the claim controller")
    elif CLAIMED in owners:
        labels.difference_update(workers | {UNOWNED})
    else:
        labels.difference_update(workers)
        if FACTORY in labels or workers:
            labels.add(UNOWNED)


def _stage(record: StageRecord | None, labels: set[str], notes: list[str]) -> None:
    present = labels & set(STAGE_LABELS)
    if labels & STAGE_BLOCKERS:
        notes.append("blocked: stage left as is")
        return
    if record is None:
        if present:
            notes.append("no stage in the store: stage left as is")
    elif record.provenance == "inferred":
        if present != ({record.stage} if record.stage else set()):
            notes.append("stage in the store was inferred from labels: stage left as is")
    else:
        labels.difference_update(present)
        if record.stage:
            labels.add(record.stage)
    if UNOWNED in labels and BUILDING in labels:
        labels.discard(BUILDING)
        notes.append("nobody holds it, so it is not building")
