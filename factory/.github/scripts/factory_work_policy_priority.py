"""Priority and lane ranking for factory work candidates."""
from __future__ import annotations
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime

from factory_work_policy_base import _settings

# Set on work the repository owner picked (an accepted claim): it goes first.
OVERRIDE_LABEL = 'factory:override'
SPLIT_USER_BUG = 'factory:split-user-bug'

INFRA_LABELS = {'infrastructure', 'e2e-infrastructure', 'policy-change', 'docs', 'documentation', 'quality-control'}

# Work categories in default pick-up order; index == historical lane number.
_CATEGORIES = (
    'main-breakage', 'user-bug', 'user-bug-pr', 'normal', 'e2e', 'infrastructure',
)


@dataclass(frozen=True)
class Candidate:
    """A ranked unit of executable factory work."""
    kind: str
    number: int
    lane: int
    priority: int
    created_at: str
    linked_issue: int | None = None
    stage: str | None = None
    producer_worker: str | None = None
    conflicted: bool = False
    head_contributors: frozenset[str] = frozenset()
    head_author_models: frozenset[str] = frozenset()
    is_fork: bool = False
    override: bool = False
    incident: bool = False
    urgent_reserve_targets: tuple[int, ...] = ()

    def sort_key(self) -> tuple[int, int, int, int, float, int]:
        """Return the deterministic queue ordering key: incidents, owner picks, then oldest work."""
        return (0 if self.incident else 1, 0 if self.override else 1,
                configured_lane_rank(self.lane), -self.priority,
                parse_time(self.created_at), self.number)


def parse_time(value: str | None) -> float:
    """Parse an ISO timestamp into a sortable epoch value."""
    if not value:
        return 0.0
    try:
        return datetime.fromisoformat(value.replace('Z', '+00:00')).timestamp()
    except ValueError:
        return 0.0


# Legacy adapters use these exact aliases; adopters may extend them in config.
_PRIORITY_LABELS = {
    'ralph-priority:critical': 4, 'priority:P0': 4, 'priority: P0': 4,
    'ralph-priority:high': 3, 'priority:high': 3, 'priority: high': 3,
    'ralph-priority:medium': 2, 'ralph-priority:low': 1,
}


def _priority_labels(config: Mapping[str, object] | None = None) -> dict[str, int]:
    from factory_adopter import load_config

    selected = load_config() if config is None else config
    split = selected.get("split", {})
    if not isinstance(split, Mapping):
        raise ValueError("invalid [split] configuration")
    configured = split.get("priority_labels", {})
    if not isinstance(configured, dict) or any(
        not _safe_metadata(label) or type(rank) is not int or rank not in range(1, 5)
        for label, rank in configured.items()
    ):
        raise ValueError("invalid [split.priority_labels] configuration")
    return _PRIORITY_LABELS | configured


def _safe_metadata(label: str) -> bool:
    return bool(label.strip()) and not label.lower().startswith(
        ("factory", "agent:", "status", "stage", "owner", "lease", "claim", "ralph-status")
    ) and label.lower() not in {"user-reported", "epic", "prd", "tracking", "umbrella", "blocked", "manual-only"}


def priority_rank(
    labels: Iterable[str], *, config: Mapping[str, object] | None = None
) -> int:
    """Rank configured and historical scheduling labels identically for parents and children."""
    ranks = _priority_labels(config)
    return max((ranks.get(name, 0) for name in labels), default=0)


def split_labels(parent: Iterable[str]) -> list[str]:
    """Project the strongest priority and safe work classes, never the parent's claim or user provenance."""
    from factory_adopter import load_config

    label_set = set(parent)
    config = load_config().get("split", {})
    classes = config.get("class_labels", [])
    if not isinstance(classes, list) or not all(isinstance(x, str) and _safe_metadata(x) for x in classes):
        raise ValueError("invalid split.class_labels configuration")
    inherited = label_set & (set(classes) | INFRA_LABELS | {"bug"})
    ranks = _priority_labels()
    ranked = sorted((name for name in label_set if name in ranks), key=lambda name: (-ranks[name], name))
    if {"bug", "user-reported"} <= label_set:
        inherited.add(SPLIT_USER_BUG)
    if ranked:
        inherited.add(ranked[0])
    return ["factory", "factory:unowned", *sorted(inherited)]


def work_category(labels: set[str], *, pull_request: bool = False) -> str:
    """Name the operator-visible priority category for a label set."""
    if 'main-breakage' in labels or 'deploy-fix' in labels:
        return 'main-breakage'
    if 'bug' in labels and ('user-reported' in labels or SPLIT_USER_BUG in labels):
        return 'user-bug-pr' if pull_request else 'user-bug'
    if labels & INFRA_LABELS:
        return 'infrastructure'
    if 'e2e-discovered' in labels:
        return 'e2e'
    return 'normal'


def provenance_lane(labels: set[str], *, pull_request: bool = False) -> int:
    """Return the fixed semantic lane for a label set.

    Lane numbers keep their historical meaning (0 main-breakage, 1 user bug,
    2 user-bug PR, 3 normal, 4 e2e, 5 infrastructure) because other policy
    reads them. Pick-up *order* is configurable separately; see
    :func:`configured_lane_rank`.
    """
    return _CATEGORIES.index(work_category(labels, pull_request=pull_request))


def configured_lane_rank(lane: int) -> int:
    """Return the operator-configured pick-up rank for a semantic lane."""
    if _settings is None or not 0 <= lane < len(_CATEGORIES):
        return lane
    return _settings.priority_ranks()[_CATEGORIES[lane]]
