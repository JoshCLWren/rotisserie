"""Ready-for-work label projection and label doctor policy (issue #191).

Pure and deterministic: callers pass the item's labels plus authoritative
facts (the controller frontier offer and the store lease holder) and get the
exact label changes back. The existing stage labels stay the next-step
vocabulary. This module owns only the claim labels and the legacy set; owner
and stage contradictions use the work policy's own normaliser so the doctor
never fights the existing reconcilers.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field

import factory_work_policy as work

AVAILABLE = "factory:available"
CLAIMED = "factory:claimed"
REJECTED = "factory:claim-rejected"
OVERRIDE = "factory:override"
CLAIM_LABELS = frozenset({AVAILABLE, CLAIMED, REJECTED})
LABEL_CLIENT = "label"
# ``agent:NAME`` claims under its own client, so agents that share one GitHub
# login still get separate claims. The store accepts these characters only.
AGENT_PREFIX = "agent:"
AGENT_CLIENT_PREFIX = "agent."
_CLIENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
MERGE_CONFLICT = "factory:merge-conflict"

# Actions an outside agent can claim. Merge and post-merge verification stay
# with the factory: they need merge authorization and production evidence.
CLAIMABLE_ACTIONS = frozenset(
    {"implement", "review", "review-findings", "ci-repair", "merge-conflict"}
)

# A claim request the event handler has not answered yet looks exactly like a
# stale one, so the doctor leaves young requests alone.
CLAIM_REQUEST_GRACE_SECONDS = 600
REJECTED_TTL_SECONDS = 3600

# Explicit, never computed: each entry has no reference in Rotisserie or the
# adopter. Quoted spellings are matched separately and map to their inner name.
LEGACY_LABELS = frozenset(
    {
        "priority:%20high",
        "factory:revision",
        "factory:done",
        "factory:ci/review",
        "factory:test",
        "factory:in-review",
        "factory:ready-nominated",
        "factory:torque",
        "factory:chatgpt",
        "factory-23",
        "status-building",
        "factory:works-by-opencode-free-model-factory-23",
        "chatgpt:claimed",
        "ralph-status:ready",
        "ralph-status:todo",
        "ralph-status:needs-review",
        "ralph-priority:normal",
        "ralph-wave:0",
    }
)


def is_agent_label(label: str) -> bool:
    return label.startswith(AGENT_PREFIX) and label != AGENT_PREFIX


def claim_client(label: str) -> str | None:
    """The store client a claim label asks for, or None when it cannot claim."""
    if label == CLAIMED:
        return LABEL_CLIENT
    if not is_agent_label(label):
        return None
    client = AGENT_CLIENT_PREFIX + label.removeprefix(AGENT_PREFIX)
    return client if _CLIENT.fullmatch(client) else None


def claim_label(client: str) -> str | None:
    """The label that shows a store client's claim, or None for a claim without one."""
    if client == LABEL_CLIENT:
        return CLAIMED
    if client.startswith(AGENT_CLIENT_PREFIX):
        return AGENT_PREFIX + client.removeprefix(AGENT_CLIENT_PREFIX)
    return None


def is_legacy(label: str) -> bool:
    return label in LEGACY_LABELS or _quoted(label) is not None


def _quoted(label: str) -> str | None:
    if len(label) > 2 and label.startswith('"') and label.endswith('"'):
        return label[1:-1]
    return None


def legacy_replacement(label: str) -> str | None:
    """The label a legacy one certainly means, or None to drop it.

    A quoted factory or Ralph label is dropped, never unquoted: restoring
    ``"factory:ready"`` or ``"factory:41"`` would invent a stage or an owner
    that no controller wrote.
    """
    inner = _quoted(label)
    if inner is None or inner.startswith(("factory", "ralph-")):
        return None
    return inner


@dataclass(frozen=True)
class Holder:
    """Who the factory store says holds the item. ``kind`` is none, factory, external or unknown."""

    kind: str
    actor: str = ""
    client: str = ""
    claim_id: str = ""

    @property
    def label_claim(self) -> bool:
        return self.kind == "external" and self.client == LABEL_CLIENT

    def backs(self, label: str) -> bool:
        """Whether this claim is what an ``agent:NAME`` label shows.

        ``baste assign`` claims with ``factory:claimed`` and names the agent beside it.
        """
        return self.label_claim or (
            self.kind == "external" and self.client == claim_client(label)
        )


NO_HOLDER = Holder("none")
UNKNOWN_HOLDER = Holder("unknown")


@dataclass(frozen=True)
class Facts:
    number: int
    kind: str  # issue | pr
    labels: frozenset[str]
    holder: Holder
    offer_status: str | None = None  # candidate | held | None (not offered)
    offer_action: str | None = None
    claimed_age: int | None = None  # seconds since factory:claimed was added
    rejected_age: int | None = None
    # State label -> whether the store says it applies; a missing name is unknown.
    state: Mapping[str, bool] = field(default_factory=dict)
    # Who last added factory:override: True=bot (auto), False=human, None=unknown.
    override_bot_added: bool | None = None
    # Seconds since each ``agent:NAME`` label was added; a missing name is unknown.
    agent_ages: Mapping[str, int | None] = field(default_factory=dict)
    # Factory writers leave a manual-only item alone, except for a dead agent label.
    manual_only: bool = False


@dataclass(frozen=True)
class Plan:
    number: int
    kind: str
    add: tuple[str, ...] = ()
    remove: tuple[str, ...] = ()
    reasons: tuple[str, ...] = ()
    holds: tuple[str, ...] = ()

    @property
    def changes(self) -> bool:
        return bool(self.add or self.remove)

    def as_dict(self, before: Iterable[str]) -> dict[str, object]:
        start = sorted(set(before))
        after = sorted((set(start) - set(self.remove)) | set(self.add))
        return {
            "target": f"{self.kind}:{self.number}",
            "before": start,
            "after": after,
            "add": list(self.add),
            "remove": list(self.remove),
            "reasons": list(self.reasons),
            "holds": list(self.holds),
        }


@dataclass
class _Draft:
    labels: set[str]
    add: set[str] = field(default_factory=set)
    remove: set[str] = field(default_factory=set)
    reasons: list[str] = field(default_factory=list)
    holds: list[str] = field(default_factory=list)

    def drop(self, label: str, reason: str) -> None:
        if label in self.labels:
            self.labels.discard(label)
            self.remove.add(label)
            self.add.discard(label)
            self.reasons.append(reason)

    def put(self, label: str, reason: str) -> None:
        if label not in self.labels:
            self.labels.add(label)
            self.add.add(label)
            self.remove.discard(label)
            self.reasons.append(reason)


def available_wanted(facts: Facts, labels: set[str]) -> tuple[bool, str]:
    """Whether the frontier, the factory store and the labels agree the item is open for a claim."""
    if facts.holder.kind == "unknown":
        return False, "store lease state unknown: availability withheld"
    if facts.holder.kind != "none":
        return False, "a lease holds this item"
    if labels & work.BLOCKED_LABELS:
        return False, "blocked"
    owner = work.owner_of(labels)
    if owner not in (None, "factory:unowned"):
        return False, f"owned by {owner}"
    if CLAIMED in labels:
        return False, "a claim is requested or held"
    if facts.offer_status != "candidate":
        return False, "the controller frontier does not offer it now"
    if facts.offer_action not in CLAIMABLE_ACTIONS:
        return False, f"action {facts.offer_action} is factory-only"
    return True, f"frontier offers {facts.offer_action}"


def plan(facts: Facts) -> Plan:
    """Exact label changes that bring one item to its trustworthy projection."""
    draft = _Draft(set(facts.labels))
    _agent_labels(facts, draft)
    if facts.manual_only:
        draft.holds.append("manual-only")
    if facts.manual_only or work.agent_hold(draft.labels):
        return _finished(facts, draft)

    for label in sorted(facts.labels):
        if not is_legacy(label):
            continue
        replacement = legacy_replacement(label)
        draft.drop(label, f"remove obsolete label {label}")
        if replacement and replacement not in draft.labels:
            draft.put(replacement, f"{label} means {replacement}")

    managed = "factory" in draft.labels or bool(draft.labels & CLAIM_LABELS)
    active = sorted(
        label
        for label in draft.labels
        if work.OWNER_RE.fullmatch(label) and label != "factory:unowned"
    )
    if len(active) > 1:
        draft.holds.append("several active owners: " + ", ".join(active))

    stages = [label for label in work.STAGE_PRECEDENCE if label in draft.labels]
    if len(stages) > 1:
        for extra in stages[1:]:
            draft.drop(extra, f"{stages[0]} outranks {extra}; one stage at a time")

    if facts.kind == "issue" and MERGE_CONFLICT in draft.labels:
        draft.drop(MERGE_CONFLICT, "merge conflict is a pull-request state")

    if managed and len(active) <= 1 and "factory" in draft.labels:
        owner, stage = work.normalize_target_state(set(draft.labels), None)
        if owner != "factory:unowned" and "factory:unowned" in draft.labels:
            draft.drop("factory:unowned", f"{owner} owns it; unowned is stale")
        current = work.stage_of(draft.labels)
        if current is not None and stage != current:
            draft.drop(current, f"{current} contradicts owner {owner}")
            if stage is not None:
                draft.put(stage, f"normalized stage is {stage}")

    _claim_labels(facts, draft)
    _override_label(facts, draft)
    for name, wanted in sorted(facts.state.items()):
        if wanted:
            draft.put(name, f"the factory store holds {name}")
        else:
            draft.drop(name, f"the factory store no longer holds {name}")

    return _finished(facts, draft)


def _finished(facts: Facts, draft: _Draft) -> Plan:
    return Plan(
        facts.number,
        facts.kind,
        tuple(sorted(draft.add)),
        tuple(sorted(draft.remove)),
        tuple(draft.reasons),
        tuple(draft.holds),
    )


def _agent_labels(facts: Facts, draft: _Draft) -> None:
    """An ``agent:NAME`` label shows a store claim; without one it holds nothing."""
    for label in sorted(name for name in facts.labels if is_agent_label(name)):
        if facts.holder.kind == "unknown":
            draft.holds.append(f"Factory store unavailable: {label} left as is")
        elif facts.holder.backs(label):
            draft.holds.append(f"outside agent hold {label}")
        elif (facts.agent_ages.get(label) or 0) < CLAIM_REQUEST_GRACE_SECONDS:
            draft.holds.append(f"{label}: claim request not answered yet")
        else:
            draft.drop(label, f"no store claim backs {label}")


def _claim_labels(facts: Facts, draft: _Draft) -> None:
    holder = facts.holder
    if holder.label_claim:
        draft.put(CLAIMED, f"The factory store holds a label claim by {holder.actor}")
        draft.drop(REJECTED, "the claim was accepted")
    elif CLAIMED in draft.labels and holder.kind == "none":
        if facts.claimed_age is not None and facts.claimed_age >= CLAIM_REQUEST_GRACE_SECONDS:
            draft.drop(CLAIMED, "no store claim backs factory:claimed")
        else:
            draft.holds.append("claim request not answered yet")
    elif CLAIMED in draft.labels and holder.kind == "unknown":
        draft.holds.append("Factory store unavailable: factory:claimed left as is")
    elif CLAIMED in draft.labels and holder.kind in ("factory", "external"):
        if facts.claimed_age is not None and facts.claimed_age >= CLAIM_REQUEST_GRACE_SECONDS:
            draft.drop(CLAIMED, "another lease holds the item; the label claim is not it")
        else:
            draft.holds.append("claim request not answered yet")

    if (
        REJECTED in draft.labels
        and facts.rejected_age is not None
        and facts.rejected_age >= REJECTED_TTL_SECONDS
    ):
        draft.drop(REJECTED, "rejection is older than an hour")

    wanted, why = available_wanted(facts, draft.labels)
    if wanted:
        draft.put(AVAILABLE, why)
    else:
        draft.drop(AVAILABLE, f"not available: {why}")


def _override_label(facts: Facts, draft: _Draft) -> None:
    if OVERRIDE not in draft.labels:
        return
    if facts.override_bot_added is False:
        return  # explicit human override: preserve
    if facts.override_bot_added is None:
        draft.holds.append("factory:override provenance unknown: left as is")
        return
    # Provenance: bot added it (auto). Current claim state decides if it's safe to clear.
    if facts.holder.kind == "unknown":
        draft.holds.append("Factory store unavailable: bot-added factory:override left as is")
        return
    draft.drop(
        OVERRIDE,
        "bot-added factory:override is stale auto override; claims do not confer override",
    )


def facts_from_item(
    item: Mapping[str, object],
    *,
    holder: Holder,
    offer: Mapping[str, object] | None,
    claimed_age: int | None = None,
    rejected_age: int | None = None,
) -> Facts:
    return Facts(
        number=int(str(item["number"])),
        kind="pr" if item.get("pull_request") is not None or item.get("kind") == "pr" else "issue",
        labels=frozenset(work.labels_of(item)),
        holder=holder,
        offer_status=str(offer["status"]) if offer else None,
        offer_action=str(offer["action"]) if offer else None,
        claimed_age=claimed_age,
        rejected_age=rejected_age,
    )


def holder_from_lease(lease: Mapping[str, object] | None) -> Holder:
    """Decode a frontier lease row (operation ``external:actor/client``)."""
    if not lease:
        return NO_HOLDER
    operation = str(lease.get("operation") or "")
    if operation.startswith("external:"):
        actor, _, client = operation.removeprefix("external:").partition("/")
        return Holder("external", actor, client, str(lease.get("claim_id") or ""))
    return Holder("factory", str(lease.get("worker") or ""), "", str(lease.get("claim_id") or ""))
