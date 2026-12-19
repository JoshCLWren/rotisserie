"""Efficiency ranking math for ``baste stats``.

The published reliability snapshot carries per-model counts only, so the
caller builds :class:`ModelMetrics` from one snapshot window (plus current
health) and :func:`rank_models` orders them. Nothing here does I/O: no
network, no store, no clock read. Rates are always paired with the counts
they came from, because a percentage without its sample is not evidence.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

# Outcome classes the factory treats as provider capacity refusals.
# Evidence in this tree:
# * factory/.github/scripts/factory_turso_availability.py:
#       CAPACITY = ("provider_quota", "provider_throttle")
# * factory/.github/scripts/generate_factory_status_dashboard.py maps both
#   ``provider_quota`` and ``provider_throttle`` to "rate_limited".
# ``no_capacity`` is a different class (the fleet had no model capacity for
# another reason), so it stays with the other failures rather than being
# invented as throttle.
THROTTLE_QUOTA = frozenset({"provider_quota", "provider_throttle"})

# A headline rank needs a real sample. Same reasoning as
# factory_model_track_record.MIN_TRIALS: one lucky run is not a track record.
WORKHORSE_MIN_RUNS = 20
ACTION_MIN_ATTEMPTS = 10

IMPLEMENTER = "implementer"
REVIEWER = "reviewer"
WORKHORSE = "workhorse"
RANK_LABELS = {
    IMPLEMENTER: "best implementer",
    REVIEWER: "best reviewer",
    WORKHORSE: "best overall workhorse",
}
RANK_ORDER = (IMPLEMENTER, REVIEWER, WORKHORSE)

# A model in one of these states may not run now, so it never headlines a
# live ranking. ``health_status`` in reliability.py turns a cooling cooldown
# into ``paused``; ``cooling`` is kept here for callers passing raw status.
FLAGGED_HEALTH = frozenset({"paused", "cooling", "retired"})


@dataclass(frozen=True)
class ActionMetrics:
    """One action kind's success count out of the runs recorded for it."""

    action: str
    succeeded: int
    attempts: int

    @property
    def rate(self) -> float:
        return self.succeeded / self.attempts if self.attempts else 0.0


@dataclass(frozen=True)
class ModelMetrics:
    """One model's snapshot-window counts, action split and current health."""

    source: str
    model: str
    runs: int
    delivered: int
    completed: int
    failed: int
    throttle_failures: int = 0
    other_failures: int = 0
    by_action: tuple[ActionMetrics, ...] = ()
    health: str = "unknown"
    kept_hot: bool = False

    @property
    def pr_yield(self) -> float:
        """Delivered pull requests per run."""
        return self.delivered / self.runs if self.runs else 0.0

    @property
    def finished(self) -> int:
        """Runs that did not fail.

        The snapshot producer (factory_state_operations_reliability.py) adds
        every terminal worker event to ``runs`` and only non-completed,
        non-idle ones to ``failed``, so ``runs - failed`` is completed + idle.
        """
        return max(self.runs - self.failed, 0)

    @property
    def finish_rate(self) -> float:
        return self.finished / self.runs if self.runs else 0.0

    @property
    def throttle_rate(self) -> float:
        """Share of runs that ended on a throttle/quota refusal."""
        return self.throttle_failures / self.runs if self.runs else 0.0

    @property
    def other_failure_rate(self) -> float:
        """Share of runs that failed for a reason other than throttle/quota."""
        return self.other_failures / self.runs if self.runs else 0.0

    @property
    def flagged(self) -> bool:
        """May not run now, per the current health evidence."""
        return self.health in FLAGGED_HEALTH

    def action(self, name: str) -> ActionMetrics | None:
        for found in self.by_action:
            if found.action == name:
                return found
        return None


@dataclass(frozen=True)
class Rank:
    """A headline winner, always carrying the counts that earned it."""

    metric: str
    source: str
    model: str
    succeeded: int
    attempts: int

    @property
    def rate(self) -> float:
        return self.succeeded / self.attempts if self.attempts else 0.0

    @property
    def sample(self) -> str:
        return f"{self.succeeded}/{self.attempts}"


@dataclass(frozen=True)
class Ranking:
    """Headline ranks, the full ordered table, and whether health was live."""

    historical: bool
    ranks: tuple[Rank, ...]
    models: tuple[ModelMetrics, ...]

    def rank(self, metric: str) -> Rank | None:
        for found in self.ranks:
            if found.metric == metric:
                return found
        return None


def rate_text(succeeded: int, attempts: int) -> str:
    """A rate is never shown without its sample: ``12/34 (35%)``."""
    if not attempts:
        return "0/0"
    return f"{succeeded}/{attempts} ({succeeded / attempts:.0%})"


def rank_models(records: Sequence[ModelMetrics], *, historical: bool) -> Ranking:
    """Rank efficiency from records already built from the snapshot.

    ``historical`` means no live health was read: the result says so, and
    nothing is demoted for health. With live health, a paused/cooling or
    retired model is flagged and cannot headline a rank, though it stays in
    the full table.

    Deterministic tie-breaks, after the named measure:
    * best implementer: implement success, then PR yield, then delivered
      count, then source and model name;
    * best reviewer: review success, then review attempts, then source and
      model name;
    * best overall workhorse: PR yield, then finish rate, then delivered
      count, then source and model name.

    Guards keep tiny samples out of the headline: a workhorse needs
    ``WORKHORSE_MIN_RUNS`` runs, and an action best needs
    ``ACTION_MIN_ATTEMPTS`` attempts of that action. Guarded-out models still
    appear in ``models``.
    """
    candidates = [record for record in records if historical or not record.flagged]
    found = (
        _implementer(candidates),
        _reviewer(candidates),
        _workhorse(candidates),
    )
    return Ranking(
        historical=historical,
        ranks=tuple(rank for rank in found if rank is not None),
        models=tuple(sorted(records, key=_table_order)),
    )


def _pick(candidates: Sequence[tuple[tuple[object, ...], Rank]]) -> Rank | None:
    return min(candidates, key=lambda row: row[0])[1] if candidates else None


def _implementer(records: Sequence[ModelMetrics]) -> Rank | None:
    candidates = []
    for record in records:
        action = record.action("implement")
        if action is None or action.attempts < ACTION_MIN_ATTEMPTS:
            continue
        key = (-action.rate, -record.pr_yield, -record.delivered, record.source, record.model)
        candidates.append(
            (key, Rank(IMPLEMENTER, record.source, record.model, action.succeeded, action.attempts))
        )
    return _pick(candidates)


def _reviewer(records: Sequence[ModelMetrics]) -> Rank | None:
    candidates = []
    for record in records:
        action = record.action("review")
        if action is None or action.attempts < ACTION_MIN_ATTEMPTS:
            continue
        key = (-action.rate, -action.attempts, record.source, record.model)
        candidates.append(
            (key, Rank(REVIEWER, record.source, record.model, action.succeeded, action.attempts))
        )
    return _pick(candidates)


def _workhorse(records: Sequence[ModelMetrics]) -> Rank | None:
    candidates = []
    for record in records:
        if record.runs < WORKHORSE_MIN_RUNS:
            continue
        key = (
            -record.pr_yield,
            -record.finish_rate,
            -record.delivered,
            record.source,
            record.model,
        )
        candidates.append(
            (key, Rank(WORKHORSE, record.source, record.model, record.delivered, record.runs))
        )
    return _pick(candidates)


def _table_order(record: ModelMetrics) -> tuple[object, ...]:
    """Full table: healthy before flagged, then PR yield, deliveries, runs, name."""
    return (
        record.flagged,
        -record.pr_yield,
        -record.delivered,
        -record.runs,
        record.source,
        record.model,
    )
