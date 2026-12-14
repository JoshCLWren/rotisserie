"""Share caps, share floor, and integer cycle slots for weighted rotation.

``factory_model_track_record.pick`` advances one cycle position per tick for
a fixed worker. A floating-point share interval narrower than one position
can fall between integer positions and never be picked, so weighted picks
are quantized here to integer slots: when the names fit in the weighted
positions, every tried name owns at least one slot in every cycle, so its
wait is at most one rotation cycle however small its Thompson share
estimate. When there are more names than weighted positions, the one-slot
floor window rotates by ``positions`` names per cycle, bounding the wait
by ``ceil(len(names) / positions)`` cycles. ``max_gap_bound`` states that
bound in ticks; starvation-freedom holds either way, but the plain
one-cycle bound is pigeonhole-impossible when names outnumber positions.
"""

from __future__ import annotations

from collections.abc import Mapping


def _floored(result: dict[str, float], floor: float) -> dict[str, float]:
    """Raise every share below ``floor`` to it, funded by shares above it."""
    if len(result) < 2 or floor <= 0:
        return result
    floor = min(floor, 1.0 / len(result))
    below = [name for name in result if result[name] < floor]
    if not below:
        return result
    deficit = sum(floor - result[name] for name in below)
    donors = [name for name in result if result[name] > floor]
    excess = sum(result[name] - floor for name in donors)
    if excess <= 0:
        return result
    for name in below:
        result[name] = floor
    for name in donors:
        result[name] -= deficit * (result[name] - floor) / excess
    return result


def capped_shares(
    result: dict[str, float], caps: Mapping[str, float], floor: float
) -> dict[str, float]:
    """Cap shares at ``caps``, redistributing excess, then apply ``floor``.

    The floor is applied last so no model is left at the zero share a finite
    Thompson draw count can estimate for a tried-but-weak model.
    """
    names = sorted(result)
    capped: set[str] = set()
    while True:
        over = [n for n in names if n not in capped and result[n] > caps[n] + 1e-12]
        if not over:
            break
        exhausted = False
        for name in over:
            capped.add(name)
            excess = result[name] - caps[name]
            result[name] = caps[name]
            rest = [n for n in names if n not in capped]
            if not rest:
                exhausted = True
                break
            total = sum(result[n] for n in rest)
            for other in rest:
                result[other] += excess * (result[other] / total if total else 1 / len(rest))
        if exhausted:
            break
    return _floored(result, floor)


def cycle_slots(
    weights: Mapping[str, float], positions: int, cycle_index: int = 0
) -> dict[str, int]:
    """Allocate exactly ``positions`` integer slots proportional to weights.

    When the names fit, every name gets at least one slot (taken from the
    largest allocations when the minimums overflow the quota floors),
    remaining slots go by largest remainder, and a zero weight still gets
    its one slot. With more names than positions, only the rotating
    window's names get a slot (one each) in a given cycle; see
    ``max_gap_bound`` for the resulting wait.
    """
    names = sorted(weights)
    if positions <= 0:
        return dict.fromkeys(names, 0)
    if len(names) > positions:
        start = (cycle_index * positions) % len(names)
        recipients = {names[(start + i) % len(names)] for i in range(positions)}
        return {name: int(name in recipients) for name in names}
    quotas = {name: max(0.0, weights[name]) * positions for name in names}
    slots = {name: max(1, int(quotas[name])) for name in names}
    excess = sum(slots.values()) - positions
    while excess > 0:
        donor = max(names, key=lambda name: (slots[name], name))
        take = min(excess, slots[donor] - 1)
        slots[donor] -= take
        excess -= take
    remaining = positions - sum(slots.values())
    if remaining > 0:
        order = sorted(names, key=lambda name: (-(quotas[name] - int(quotas[name])), name))
        index = 0
        while remaining:
            slots[order[index % len(order)]] += 1
            remaining -= 1
            index += 1
    return slots


def max_gap_bound(names_count: int, weighted_positions: int, rotation_cycle: int) -> int:
    """First-pick and max-gap bound, in ticks, for a fixed worker.

    ``ceil(names_count / weighted_positions)`` rotation cycles: one cycle
    when every name fits in the weighted positions, otherwise as many
    whole cycles as the rotating one-slot window needs to reach every
    name. Tight as a uniform bound: ``names_count == k *
    weighted_positions`` repeats a one-slot name exactly every ``k``
    cycles. (A plain one-cycle bound cannot hold when names outnumber
    weighted positions: a cycle has fewer weighted slots than names.)
    """
    if names_count < 0:
        raise ValueError(f"names_count must be non-negative, got {names_count}")
    if weighted_positions <= 0:
        raise ValueError(f"weighted_positions must be positive, got {weighted_positions}")
    if rotation_cycle <= 0:
        raise ValueError(f"rotation_cycle must be positive, got {rotation_cycle}")
    return -(-names_count // weighted_positions) * rotation_cycle
