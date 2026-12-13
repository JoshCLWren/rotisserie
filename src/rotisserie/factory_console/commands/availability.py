"""``baste models availability``: when will this free model run again?"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from rotisserie.factory_console.commands._shared import EXIT_OK, Outcome
from rotisserie.factory_console.context import Context, UsageError
from rotisserie.factory_console.service import availability, bridge
from rotisserie.factory_console.tracker import Result
from rotisserie.factory_console.ui import duration, local_time

HELP = """\
Ask the provider when a free model is usable again.

  baste models availability opencode-go/subq-savant-1.4-free
  baste models availability opencode/hy4-flash-free --via github

Names are exact provider/model ids. With no names, the configured free-promo
boosts (FACTORY_BOOSTED_MODELS) are probed. The direct path uses a local key
file such as ~/.config/opencode/go-key; --via github runs the adopter's
availability workflow with its masked Actions secrets.

Each model gets one request. The table shows the stored boundary (relative and
local time) and the basis: retry-after, x-ratelimit-reset, or unknown. Free-tier
allowances are undocumented upstream, so unknown is a legitimate answer; no
duration is invented. A timed answer is written to the same model-health
cooldown the scheduler reads, so later dispatch needs no probe.
"""


def _when(value: object, now: datetime) -> str:
    if not value:
        return "unknown"
    try:
        until = datetime.fromisoformat(str(value))
    except ValueError:
        return "unknown"
    if until <= now:
        return "now"
    return f"in {duration((until - now).total_seconds())} ({local_time(until)})"


def _show(context: Context, data: dict[str, Any], now: datetime) -> None:
    rows = [
        [
            str(item.get("model") or ""),
            str(item.get("source") or ""),
            str(item.get("status") or "unknown"),
            _when(item.get("available_after"), now),
            str(item.get("basis") or "unknown"),
        ]
        for item in data.get("models", [])
        if isinstance(item, dict)
    ]
    context.console.heading("Model availability")
    if not rows:
        context.console.line("  No model was probed.")
        return
    context.console.table(["Model", "Source", "Status", "Available", "Basis"], rows)
    context.console.note(
        "Each model was asked once. A timed answer is stored as a capacity cooldown; "
        "unknown means the provider gave no duration."
    )


def cmd_availability(context: Context, words: list[str], via: str) -> Outcome:
    started: dict[str, object] = {}
    try:
        if via == "github":
            data = availability.probe_via_github(
                context.github, context.clock, words, started=started
            )
        else:
            data = availability.probe_direct(context.github.repo, words)
    except (availability.AvailabilityError, bridge.BridgeError) as exc:
        raise UsageError(str(exc)) from None
    _show(context, data, context.clock.now().astimezone(UTC))
    if via == "github":
        context.console.note(
            f"Run {data.get('bridge', {}).get('url', '')} "
            f"({data.get('bridge', {}).get('conclusion', 'unknown')})"
        )
    return Outcome(Result.COMPLETED, EXIT_OK, data)
