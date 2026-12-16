"""How long at the current pace to close every open issue, for ``baste burndown``.

Three bounded GitHub issue-search reads define the picture: open issues now,
issues closed inside the window (with their ``via:`` labels so closures can be
attributed to lanes), and issues created inside the window. Only closures from
providers and models that are active now -- not turned off with the fleet
switch, missing setup, excluded, or paused/retired -- count toward the pace.
Net pace is those closures minus new intake; a straight-line projection gives
the time to zero. Callers render the result; nothing here writes.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from urllib.parse import quote

from rotisserie.factory_console.github import (
    GitHub,
    GitHubError,
    integer,
    items,
    label_names,
    obj,
    string,
)
from rotisserie.factory_console.service import (
    fleet,
    model_exclusions,
    providers,
    reliability,
)

MAX_PROJECTION_DAYS = 365_250.0  # 1,000 years; beyond this no calendar date is shown
CLOSED_PAGE_SIZE = 100
MAX_CLOSED_PAGES = 10  # GitHub search returns at most 1,000 results


@dataclass(frozen=True)
class LaneStat:
    """Closures attributed to one ``via:<route>/<model>`` lane."""

    route: str
    model: str
    closures: int
    active: bool
    reason: str

    def to_dict(self) -> dict[str, object]:
        return {
            "route": self.route,
            "provider": "local" if self.route == "local" else self.route,
            "model": self.model,
            "closures": self.closures,
            "active": self.active,
            "reason": self.reason or None,
        }


@dataclass(frozen=True)
class LanePolicy:
    """Which provider/model lanes count as active right now."""

    active_providers: frozenset[str]
    disabled_providers: frozenset[str]
    blocked_models: frozenset[str]  # normalized model names turned off, excluded, paused or retired
    reason: str = ""

    def check(self, route: str, model: str) -> tuple[bool, str]:
        normalized = normalize_model(model)
        if route in self.disabled_providers:
            return False, "provider is turned off"
        if route != "local" and route not in self.active_providers:
            return False, "provider is not set up"
        if normalized in self.blocked_models:
            return False, "model is turned off, excluded, paused or retired"
        return True, ""

    def to_dict(self) -> dict[str, object]:
        return {
            "active_providers": sorted(self.active_providers),
            "disabled_providers": sorted(self.disabled_providers),
            "blocked_models": sorted(self.blocked_models),
            "note": self.reason or None,
        }


@dataclass(frozen=True)
class Burndown:
    window: str
    window_hours: float
    since: datetime
    now: datetime
    open_issues: int
    closed: int
    created: int
    active_closures: int
    inactive_closures: int
    unattributed_closures: int
    closures_per_day: float
    openings_per_day: float
    net_burn_per_day: float
    net_change: int
    status: str
    net_eta_days: float | None
    net_eta: datetime | None
    closure_only_eta_days: float | None
    closure_only_eta: datetime | None
    lanes: tuple[LaneStat, ...]
    policy: LanePolicy
    truncated: bool
    notes: tuple[str, ...]

    @property
    def active_lanes(self) -> tuple[LaneStat, ...]:
        return tuple(lane for lane in self.lanes if lane.active)

    @property
    def inactive_lanes(self) -> tuple[LaneStat, ...]:
        return tuple(lane for lane in self.lanes if not lane.active)

    def to_dict(self) -> dict[str, object]:
        return {
            "window": self.window,
            "window_hours": self.window_hours,
            "since": self.since.isoformat(),
            "now": self.now.isoformat(),
            "open_issues": self.open_issues,
            "closed_in_window": self.closed,
            "active_closures_in_window": self.active_closures,
            "inactive_closures_in_window": self.inactive_closures,
            "unattributed_closures_in_window": self.unattributed_closures,
            "created_in_window": self.created,
            "closures_per_day": self.closures_per_day,
            "openings_per_day": self.openings_per_day,
            "net_burn_per_day": self.net_burn_per_day,
            "net_change_in_window": self.net_change,
            "status": self.status,
            "net_eta_days": self.net_eta_days,
            "net_eta": self.net_eta.isoformat() if self.net_eta is not None else None,
            "closure_only_eta_days": self.closure_only_eta_days,
            "closure_only_eta": (
                self.closure_only_eta.isoformat() if self.closure_only_eta is not None else None
            ),
            "active_providers": sorted({lane.route for lane in self.active_lanes}),
            "active_models": sorted({normalize_model(lane.model) for lane in self.active_lanes}),
            "lanes": [lane.to_dict() for lane in self.lanes],
            "active_lane_policy": self.policy.to_dict(),
            "closed_listing_truncated": self.truncated,
            "notes": list(self.notes),
        }


def normalize_model(name: str) -> str:
    """A stable model key across provider prefixes and free suffixes."""
    base = name.rsplit("/", 1)[-1].split(":", 1)[0].lower()
    return base[:-5] if base.endswith("-free") else base


def lane_of(label: str) -> tuple[str, str] | None:
    """Parse one ``via:<route>/<model>`` label; the route keeps its provider source."""
    if not label.startswith("via:"):
        return None
    value = label[4:]
    if "/" not in value:
        return None
    route, model = value.split("/", 1)
    return (route, model) if route and model else None


def _project(now: datetime, days: float) -> datetime | None:
    if days > MAX_PROJECTION_DAYS:
        return None
    return now + timedelta(days=days)


def _lane_rows(
    closed_labels: list[tuple[str, ...]], policy: LanePolicy
) -> tuple[tuple[LaneStat, ...], int, int, int]:
    counts: dict[tuple[str, str], int] = {}
    unattributed = 0
    for labels in closed_labels:
        parsed = next(
            (found for label in sorted(labels) if (found := lane_of(label)) is not None), None
        )
        if parsed is None:
            unattributed += 1
            continue
        counts[parsed] = counts.get(parsed, 0) + 1
    rows = []
    active = inactive = 0
    for (route, model), closures in counts.items():
        ok, why = policy.check(route, model)
        if ok:
            active += closures
        else:
            inactive += closures
        rows.append(LaneStat(route, model, closures, ok, why))
    rows.sort(key=lambda row: (-row.closures, row.route, row.model))
    return tuple(rows), active, inactive, unattributed


def forecast(
    *,
    open_issues: int,
    closed_labels: list[tuple[str, ...]],
    closed_total: int | None = None,
    created: int,
    since: datetime,
    now: datetime,
    window: str,
    policy: LanePolicy,
    truncated: bool = False,
) -> Burndown:
    """Straight-line burn-down forecast from counts over one window."""
    span = (now - since).total_seconds()
    if span <= 0:
        raise ValueError("The burn-down window must start before now.")
    days = span / 86400
    hours = span / 3600
    closed = closed_total if closed_total is not None else len(closed_labels)
    lanes, active_closed, inactive_closed, unattributed = _lane_rows(closed_labels, policy)
    closures_per_day = active_closed / days
    openings_per_day = created / days
    net_burn_per_day = (active_closed - created) / days
    net_change = active_closed - created

    notes: list[str] = [
        "Pace counts only closures whose via: label is an active provider and model now; "
        "it subtracts issues opened in the window from those closures and projects straight "
        "through, not a forecast of future intake or capacity."
    ]
    if inactive_closed:
        notes.append(
            f"{inactive_closed} closure(s) came from lanes that are turned off, unready, "
            "excluded, paused or retired, and are left out of the pace."
        )
    if unattributed:
        notes.append(f"{unattributed} closure(s) had no via: label and are left out of the pace.")
    if truncated:
        notes.append(
            "The closed-issue search listed at most 1,000 results; later closures in the "
            "window may be missing from the lane breakdown."
        )
    if policy.reason:
        notes.append(policy.reason)

    if open_issues == 0:
        status = "empty"
        net_eta_days: float | None = 0.0
        net_eta: datetime | None = now
        closure_only_eta_days: float | None = 0.0
        closure_only_eta: datetime | None = now
    elif active_closed == 0:
        status = "no_active_closures"
        net_eta_days = None
        net_eta = None
        closure_only_eta_days = None
        closure_only_eta = None
        notes.append(
            "No issue closed by a currently active provider/model in the window, so there "
            "is no active closure pace to project."
        )
    else:
        if active_closed > created:
            status = "burning"
        elif active_closed < created:
            status = "growing"
            notes.append(
                "New issues opened faster than active lanes closed issues in the window, "
                "so the open count does not reach zero at this pace."
            )
        else:
            status = "flat"
            notes.append(
                "New issues opened as fast as active lanes closed issues in the window, "
                "so the open count does not reach zero at this pace."
            )
        net_eta_days = open_issues / net_burn_per_day if net_burn_per_day > 0 else None
        net_eta = _project(now, net_eta_days) if net_eta_days is not None else None
        closure_only_eta_days = open_issues / closures_per_day
        closure_only_eta = _project(now, closure_only_eta_days)
        if net_eta_days is not None and net_eta is None:
            notes.append(
                "The net projection is more than 1,000 years out, so no calendar date is shown."
            )
        if closure_only_eta_days is not None and closure_only_eta is None:
            notes.append(
                "The closure-only projection is more than 1,000 years out, so no date is shown."
            )

    return Burndown(
        window=window,
        window_hours=round(hours, 2),
        since=since.astimezone(UTC),
        now=now.astimezone(UTC),
        open_issues=open_issues,
        closed=closed,
        created=created,
        active_closures=active_closed,
        inactive_closures=inactive_closed,
        unattributed_closures=unattributed,
        closures_per_day=round(closures_per_day, 2),
        openings_per_day=round(openings_per_day, 2),
        net_burn_per_day=round(net_burn_per_day, 2),
        net_change=net_change,
        status=status,
        net_eta_days=round(net_eta_days, 2) if net_eta_days is not None else None,
        net_eta=net_eta,
        closure_only_eta_days=(
            round(closure_only_eta_days, 2) if closure_only_eta_days is not None else None
        ),
        closure_only_eta=closure_only_eta,
        lanes=lanes,
        policy=policy,
        truncated=truncated,
        notes=tuple(notes),
    )


def _count(github: GitHub, query: str) -> int:
    raw = obj(github.api(f"search/issues?q={quote(query)}&per_page=1"))
    total = integer(raw, "total_count")
    if total is None:
        raise GitHubError(f"GitHub search returned no total_count for: {query}")
    return total


def _closed_labels(
    github: GitHub, *, repo: str, since: datetime
) -> tuple[int, list[tuple[str, ...]], bool]:
    stamp = since.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    query = f"repo:{repo} is:issue is:closed closed:>={stamp}"
    labels: list[tuple[str, ...]] = []
    total = 0
    pages = 0
    while pages < MAX_CLOSED_PAGES:
        pages += 1
        raw = obj(
            github.api(f"search/issues?q={quote(query)}&per_page={CLOSED_PAGE_SIZE}&page={pages}")
        )
        if pages == 1:
            total = integer(raw, "total_count") or 0
        rows = items(raw, "items")
        for row in rows:
            labels.append(tuple(sorted(label_names(row))))
        if len(rows) < CLOSED_PAGE_SIZE or len(labels) >= total:
            break
    return total, labels, len(labels) < total


def _policy(github: GitHub, *, now: datetime) -> LanePolicy:
    variables = providers.repository_variables(github)
    switched = fleet.state(variables)
    disabled_providers = frozenset(switched.providers)
    blocked_models = {normalize_model(model) for _source, model in switched.models}
    active_providers: set[str] = set()
    try:
        setups = providers.provider_setup(github, variables)
    except GitHubError, ValueError:
        setups = []
    unknown_setup = bool(setups) and not any(setup.known for setup in setups)
    for setup in setups:
        if not setup.ready:
            continue
        active_providers.add(setup.provider.source)
        active_providers.add(setup.provider.key)
    notes: list[str] = []
    if unknown_setup:
        notes.append("Provider secrets could not be listed, so only local lanes could be active.")
    stats = None
    try:
        stats = reliability.load_stats(github)
    except GitHubError as exc:
        notes.append(f"Could not read the published model reliability snapshot ({exc}).")
    if stats is not None:
        excluded = model_exclusions.read(stats, now)
        if excluded is not None:
            for models in excluded.sources.values():
                blocked_models.update(normalize_model(model) for model in models)
        else:
            notes.append(
                "The published model exclusions are missing or stale; used fleet switches only."
            )
        for entry in items(stats, "models"):
            model = string(entry, "model")
            if not model:
                continue
            health = reliability.health_status(obj(entry.get("health")), now)
            if health in ("paused", "retired"):
                blocked_models.add(normalize_model(model))
    else:
        notes.append(
            "No published model reliability snapshot was read; active lanes use the fleet "
            "switches and provider setup only."
        )
    return LanePolicy(
        active_providers=frozenset(active_providers),
        disabled_providers=disabled_providers,
        blocked_models=frozenset(blocked_models),
        reason=" ".join(notes),
    )


def read(github: GitHub, *, now: datetime, since: datetime, window: str) -> Burndown:
    """Read issue counts and active lanes, then forecast the burn-down."""
    stamp = since.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    repo = github.repo
    open_issues = _count(github, f"repo:{repo} is:issue is:open")
    closed_total, closed_labels, truncated = _closed_labels(github, repo=repo, since=since)
    created = _count(github, f"repo:{repo} is:issue created:>={stamp}")
    policy = _policy(github, now=now)
    return forecast(
        open_issues=open_issues,
        closed_labels=closed_labels,
        closed_total=closed_total,
        created=created,
        since=since,
        now=now,
        window=window,
        policy=policy,
        truncated=truncated,
    )
