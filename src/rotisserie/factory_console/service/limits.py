"""Read-only GitHub API budgets and retry guidance for factory operators.

The authenticated `gh` credentials are the source of truth, not the
factory worker installations' separate tokens. The rate_limit endpoint does
not consume primary REST quota, and errors must never produce guessed ETAs.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta

from rotisserie.factory_console.conditional import HourBucket, hourly_figures, read_hourly_buckets
from rotisserie.factory_console.github import (
    GitHub,
    GitHubError,
    GitHubRateLimitError,
    integer,
    obj,
)

BUCKETS = ("core", "graphql", "search")


@dataclass(frozen=True)
class Bucket:
    limit: int
    remaining: int
    used: int
    reset: int

    def reset_at(self) -> datetime:
        return datetime.fromtimestamp(self.reset, UTC)

    def used_percent(self) -> float | None:
        """Share of this window's limit already used, from the same response.

        ``None`` when the response carries no usable limit. Clamped to
        [0, 100] so an internally inconsistent payload (used beyond the
        limit) still reads as a share of the window. Nothing here assumes
        a window length: the cumulative conditional counters carry no
        timestamps, so no hourly burn rate is derived from them (hourly
        bucket figures are reported separately, from bounded history).
        """
        if self.limit <= 0:
            return None
        return min(100.0, max(0.0, round(100 * self.used / self.limit, 1)))

    def reset_in_seconds(self, now: datetime) -> int:
        return max(0, int((self.reset_at() - now).total_seconds()))

    def to_dict(self, now: datetime | None = None) -> dict[str, int | float | str | None]:
        moment = now or datetime.now(UTC)
        return {
            **asdict(self),
            "reset_at": self.reset_at().isoformat(),
            "used_percent": self.used_percent(),
            "reset_in_seconds": self.reset_in_seconds(moment),
        }


@dataclass(frozen=True)
class RateLimits:
    resources: dict[str, Bucket]
    conditional_requests: int = 0
    conditional_hits: int = 0
    conditional_buckets: tuple[HourBucket, ...] = ()

    def conditional_figures(self, now: datetime) -> dict[str, object]:
        """Hourly conditional figures derived from the recorded buckets."""
        return hourly_figures(self.conditional_buckets, now)

    def to_dict(self, now: datetime | None = None) -> dict[str, object]:
        moment = now or datetime.now(UTC)
        data: dict[str, object] = {
            name: bucket.to_dict(moment) for name, bucket in self.resources.items()
        }
        data["conditional"] = {
            "requests": self.conditional_requests,
            "hits": self.conditional_hits,
            **self.conditional_figures(moment),
        }
        return data


def read(github: GitHub, now: datetime | None = None) -> RateLimits:
    """Query the REST rate-limit endpoint using this CLI's actual credentials."""
    resources = obj(obj(github.api("rate_limit")).get("resources"))
    buckets: dict[str, Bucket] = {}
    for name in BUCKETS:
        item = obj(resources.get(name))
        limit = integer(item, "limit")
        remaining = integer(item, "remaining")
        used = integer(item, "used")
        reset = integer(item, "reset")
        if None in (limit, remaining, used, reset):
            continue
        assert limit is not None and remaining is not None
        assert used is not None and reset is not None
        if min(limit, remaining, used, reset) < 0:
            continue
        buckets[name] = Bucket(limit, remaining, used, reset)
    if not buckets:
        raise GitHubError("GitHub did not return usable API quota information.")
    counts = {"requests": 0, "hits": 0}
    hourly: tuple[HourBucket, ...] = ()
    if github.cache is not None:
        counts = github.cache.conditional_counts()
        hourly = tuple(read_hourly_buckets(github.cache.directory, now or datetime.now(UTC)))
    return RateLimits(
        buckets,
        conditional_requests=counts["requests"],
        conditional_hits=counts["hits"],
        conditional_buckets=hourly,
    )


def retry_at(
    report: RateLimits | None, error: GitHubRateLimitError, now: datetime
) -> tuple[datetime | None, str]:
    """Return a defensible retry bound, not a guarantee GitHub will accept it."""
    if error.retry_after_seconds is not None:
        return now + timedelta(seconds=error.retry_after_seconds), "GitHub Retry-After"
    if error.secondary:
        return None, "secondary rate limit; GitHub provided no Retry-After"
    core = report.resources.get("core") if report is not None else None
    if core is not None and core.remaining == 0 and core.reset_at() > now:
        return core.reset_at(), "REST core quota reset"
    return None, "no confirmed retry time (quota may be secondary or another bucket)"


def local_deadline(moment: datetime) -> str:
    return moment.astimezone().strftime("%a %b %d, %I:%M:%S %p %Z").replace(" 0", " ")


def countdown(moment: datetime, now: datetime) -> str:
    seconds = max(0, int((moment - now).total_seconds()))
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m {seconds % 60:02d}s"
    return f"{seconds // 3600}h {(seconds % 3600) // 60:02d}m"
