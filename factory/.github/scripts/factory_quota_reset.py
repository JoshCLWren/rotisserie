#!/usr/bin/env python3
"""When a provider refusal lets the factory try again.

A quota, throttle or empty-balance refusal is provider capacity, not a model
fault, so it never grows a Fibonacci streak. Each one sets one cooldown that
ends when the capacity returns:

- daily quota: the provider's next daily reset (next UTC midnight unless the
  provider documents another time);
- monthly quota: the first instant of the next UTC month;
- empty credit balance: a recheck after NEEDS_CREDITS_SECONDS, for the paid
  models of that source only;
- throttle or an unspecified quota: the provider's own wait hint, else a
  pair-scoped THROTTLE_DEFAULT_SECONDS recheck (never an account-wide reset).

A hint from the provider (refusal text, a Retry-After or X-RateLimit-Reset
header, or the OpenRouter key endpoint) wins over the policy default, clamped
to [now, now + a per-kind ceiling]. A free lane with no published allowance and
no duration is ``unknown`` and gets no cooldown. An oversized request (input
larger than a per-minute token limit) is not a quota and sets no cooldown.
The reset_source describes the reset period, not whether the refusal class
was attested: fallback means the bounded default period was used.
"""

from __future__ import annotations

import argparse
import math
import re
import sys
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from classify_fixed_model_patterns import provider_error_evidence, terminal_provider_retry_message

DAILY, MONTHLY, NEEDS_CREDITS, THROTTLE, OVERSIZE = (
    "daily", "monthly", "needs_credits", "throttle", "oversize",
)
KINDS = frozenset({DAILY, MONTHLY, NEEDS_CREDITS, THROTTLE, OVERSIZE})
CAPACITY_OUTCOMES = frozenset({"provider_quota", "provider_throttle"})
RESET_SOURCES = frozenset({"text", "header", "key_endpoint", "policy", "fallback", "unknown"})
THROTTLE_DEFAULT_SECONDS = 300
THROTTLE_MAX_SECONDS = 3600
NEEDS_CREDITS_SECONDS = 24 * 3600
MAX_RESET_SECONDS = 32 * 24 * 3600


@dataclass(frozen=True)
class ResetPolicy:
    """How one source's quota resets and what a refusal blocks."""

    period: str
    scope: str
    probe: str
    timezone: str = "UTC"


# scope "account": one refusal blocks the whole source until reset.
# scope "model": limits are per model, so only the refused pair cools.
# probe "key_endpoint" reads remaining requests without inference; "inference"
# sends one 1-token request; "none" means the request headers OpenCode sends
# are not known, so the factory never probes and uses the policy default.
DEFAULT_POLICY = ResetPolicy(DAILY, "account", "none")
RESET_POLICIES: dict[str, ResetPolicy] = {
    # openrouter.ai/docs/api-reference/limits: free-model requests count per UTC day.
    "openrouter-free": ResetPolicy(DAILY, "account", "key_endpoint"),
    # Groq and Gemini publish per-model requests-per-day limits.
    "groq-free": ResetPolicy(DAILY, "model", "inference"),
    # ai.google.dev/gemini-api/docs/rate-limits: daily quotas reset at midnight Pacific.
    "gemini-free": ResetPolicy(DAILY, "model", "inference", "America/Los_Angeles"),
    "mistral": ResetPolicy(MONTHLY, "account", "inference"),
    "ollama-cloud": ResetPolicy(MONTHLY, "account", "inference"),
    "nvidia": ResetPolicy(DAILY, "account", "inference"),
    "z-ai": ResetPolicy(DAILY, "account", "inference"),
    "vercel-ai-gateway": ResetPolicy(DAILY, "account", "inference"),
    "pollinations": ResetPolicy(DAILY, "account", "inference"),
    "orcarouter": ResetPolicy(DAILY, "account", "inference"),
    "aion-free": ResetPolicy(DAILY, "account", "inference"),
    "cohere-eval": ResetPolicy(MONTHLY, "account", "inference"),
    "typhoon-free": ResetPolicy(DAILY, "account", "inference"),
    # Experiential Free states a per-model daily free limit, reset at 00:00 UTC.
    "experiential-free": ResetPolicy(DAILY, "model", "inference"),
    # Runcrate's free allowance is weekly (Monday 00:00 UTC); cooling at the
    # next UTC midnight is conservative.
    "runcrate-free": ResetPolicy(DAILY, "account", "inference"),
    # Token Harbor's free allowance is a rolling 7-day window; the same
    # conservative daily cooling applies.
    "tokenharbor-free": ResetPolicy(DAILY, "account", "inference"),
    # Routeway publishes only :free ids as free; no daily cap is published.
    "routeway-free": ResetPolicy(DAILY, "account", "inference"),
    # Requesty's free tier is 200 requests/day on zero-price models.
    "requesty-free": ResetPolicy(DAILY, "account", "inference"),
    # CheapLLM is free during its beta, then an hourly per-account free tier.
    "cheapllm-free": ResetPolicy(DAILY, "account", "inference"),
    # Meta (Muse Ember promo): one shared team rate/spend ceiling for the
    # account, so a refusal cools the whole source. When the promo spend
    # cap stops calls the provider refusal drives provider_quota/throttle;
    # the lane fails closed, never substitutes another model.
    "meta": ResetPolicy(DAILY, "account", "inference"),
    "cloudflare-workers-ai": ResetPolicy(DAILY, "account", "inference"),
    # OpenCode Go publishes per-model limits; one model's daily quota must not
    # cool its siblings for the rest of the UTC day.
    "opencode-free": ResetPolicy(DAILY, "model", "none"),
    "kilo-auto": DEFAULT_POLICY,
    "omniroute-free": DEFAULT_POLICY,
}

CREDITS_RE = re.compile(
    r"insufficient balance|no resource package|please recharge|add usage credits|"
    r"add credit\b|more than your (?:free )?balance|out of credits|balance is too low|"
    r"credits? (?:depleted|exhausted)",
    re.I,
)
OVERSIZE_RE = re.compile(
    r"per minute \((?:ITPM|TPM)\): Limit (\d+), (?:Used \d+, )?Requested (\d+)",
    re.I,
)
DAILY_RE = re.compile(
    r"per[ -]day|\(RPD\)|free-models-per-day|(?:daily|free) (?:usage )?(?:limit|quota)|used today|"
    r"FreeUsageLimitError",
    re.I,
)
MONTHLY_RE = re.compile(r"monthly (?:usage )?limit|per month", re.I)
WAIT_RE = re.compile(
    r"(?:try again|retry|resets?) in\s+(?:(\d+)h)?\s*(?:(\d+)m(?!s))?\s*(?:(\d+(?:\.\d+)?)s)?",
    re.I,
)
STATED_RESET_RE = re.compile(
    r"\bresets?\s+at\s+(\d{1,2}):(\d{2})(?::(\d{2}))?\s*UTC\s+on\s+"
    r"([A-Za-z]{3,9})\.?\s+(\d{1,2})(?:,?\s+(\d{4}))?\b", re.I
)
MONTHS = {m: i for i, m in enumerate("jan feb mar apr may jun jul aug sep oct nov dec".split(), 1)}
# A refusal may relay the provider's own Retry-After. The OpenCode audit plugin
# prints retry_after_ms; JSON error events may carry a retry-after header.
RETRY_AFTER_MS_RE = re.compile(
    r"retry[-_ ]?after[-_ ]?ms[\"']?\s*[:=]\s*[\"']?(\d+(?:\.\d+)?)", re.I
)
RETRY_AFTER_RE = re.compile(
    r"retry[-_ ]?after(?![-_ ]?ms)[\"']?\s*[:=]\s*[\"']?(-?\d+(?:\.\d+)?)", re.I
)
RETRY_AFTER_DATE_RE = re.compile(
    r"retry[-_ ]?after[\"']?\s*[:=]\s*[\"']?([A-Z][a-z]{2},[^\n\"',}]{10,60})", re.I
)
RATE_LIMIT_RESET_RE = re.compile(
    r"x[-_]?ratelimit[-_]?reset[\"']?\s*[:=]\s*[\"']?(\d+(?:\.\d+)?)", re.I
)


def policy(source: str) -> ResetPolicy:
    return RESET_POLICIES.get(source, DEFAULT_POLICY)


def next_daily_reset(observed: datetime, zone: str = "UTC") -> datetime:
    local = observed.astimezone(ZoneInfo(zone))
    midnight = (local + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return midnight.astimezone(UTC)


def next_monthly_reset(observed: datetime) -> datetime:
    observed = observed.astimezone(UTC)
    year = observed.year + (observed.month == 12)
    return datetime(year, observed.month % 12 + 1, 1, tzinfo=UTC)


def policy_reset(source: str, kind: str, observed: datetime) -> datetime:
    """The documented reset for one refusal kind, without a provider hint."""
    rule = policy(source)
    if kind == THROTTLE:
        return observed + timedelta(seconds=THROTTLE_DEFAULT_SECONDS)
    if kind == NEEDS_CREDITS:
        return observed + timedelta(seconds=NEEDS_CREDITS_SECONDS)
    if kind == MONTHLY or (kind != DAILY and rule.period == MONTHLY):
        return next_monthly_reset(observed)
    return next_daily_reset(observed, rule.timezone)


CEILINGS = {THROTTLE: THROTTLE_MAX_SECONDS, DAILY: 2 * 24 * 3600, NEEDS_CREDITS: 7 * 24 * 3600}


def clamp(observed: datetime, reset: datetime, kind: str) -> datetime:
    ceiling = CEILINGS.get(kind, MAX_RESET_SECONDS)
    return min(max(reset, observed), observed + timedelta(seconds=ceiling))


def refusal_evidence(log: str) -> str:
    """Use the same trusted diagnostic boundary as terminal classification."""
    evidence = provider_error_evidence(log).splitlines()
    if retry := terminal_provider_retry_message(log):
        evidence.append(retry)
    return "\n".join([line for line in evidence if len(line) <= 600][-20:])


def wait_seconds(text: str) -> float | None:
    """Seconds from "try again in 1m26.4s"-style refusal text.

    Bound before conversion with the same 32-day window as a header: a
    non-finite, negative or absurd wait is not evidence. Never raises.
    """
    for match in WAIT_RE.finditer(text):
        hours, minutes, seconds = match.groups()
        if hours is None and minutes is None and seconds is None:
            continue
        try:
            total = int(hours or 0) * 3600 + int(minutes or 0) * 60 + float(seconds or 0)
        except (OverflowError, ValueError):
            return None
        if not math.isfinite(total) or not 0 <= total <= MAX_RESET_SECONDS:
            return None
        return total
    return None


def _sane_reset(observed: datetime, until: datetime) -> datetime | None:
    """A provider time inside the factory's bound; anything else is not evidence."""
    seconds = (until - observed).total_seconds()
    if not 0 <= seconds <= MAX_RESET_SECONDS:
        return None
    return until


EPOCH_MAX_SECONDS = 253402300799  # 9999-12-31T23:59:59Z: the last representable date


def finite_number(text: str) -> float | None:
    """A finite float from a provider field, or None; never raises."""
    try:
        value = float(text)
    except (OverflowError, ValueError):
        return None
    return value if math.isfinite(value) else None


def epoch_hint(number: float, observed: datetime) -> datetime | None:
    """A provider epoch (microseconds, milliseconds or seconds) or a delta.

    The magnitude tier is chosen only after the raw number is finite and
    non-negative. Every converted value is range-checked before it reaches
    ``datetime``/``timedelta``, so a hostile value returns None instead of
    raising. A microsecond epoch is accepted unambiguously at >1e15 (divide by
    1e6); a value that lands outside the plausible window is unknown. Known
    limitation: a millisecond-valued delta at <=1e9 (60000 meaning 60s) is read
    as a 60000s delta; magnitude dispatch cannot distinguish it.
    """
    if not math.isfinite(number) or number < 0:
        return None
    if number > 1e15:
        seconds = number / 1_000_000
    elif number > 1e12:
        seconds = number / 1_000
    elif number > 1e9:
        seconds = number
    else:
        if number > MAX_RESET_SECONDS:
            return None
        return observed + timedelta(seconds=number)
    if not 1 <= seconds <= EPOCH_MAX_SECONDS:
        return None
    try:
        until = datetime.fromtimestamp(seconds, UTC)
    except (OverflowError, OSError, ValueError):
        return None
    return _sane_reset(observed, until)


def header_hint(text: str, observed: datetime) -> tuple[datetime | None, str]:
    """The provider time a refusal line relays, or no evidence.

    Accepts the OpenCode audit plugin's ``retry_after_ms``, a header-style
    ``retry-after`` (seconds or HTTP date), and ``x-ratelimit-reset`` (epoch
    microseconds, milliseconds, seconds or a delta). A negative, non-finite or
    absurd value is not evidence: the caller stores ``unknown`` rather than
    guessing a duration. No input raises.
    """
    if match := RETRY_AFTER_MS_RE.search(text):
        value = finite_number(match.group(1))
        if value is None or value > MAX_RESET_SECONDS * 1000:
            return None, ""
        return _sane_reset(observed, observed + timedelta(seconds=value / 1000)), "header"
    if match := RETRY_AFTER_RE.search(text):
        value = finite_number(match.group(1))
        if value is None or not 0 <= value <= MAX_RESET_SECONDS:
            return None, ""
        return _sane_reset(observed, observed + timedelta(seconds=value)), "header"
    if match := RETRY_AFTER_DATE_RE.search(text):
        try:
            until = parsedate_to_datetime(match.group(1).strip()).astimezone(UTC)
        except (OverflowError, TypeError, ValueError):
            return None, ""
        sane = _sane_reset(observed, until)
        return (sane, "header") if sane is not None else (None, "")
    if match := RATE_LIMIT_RESET_RE.search(text):
        value = finite_number(match.group(1))
        if value is None:
            return None, ""
        until = epoch_hint(value, observed)
        return (until, "header") if until is not None else (None, "")
    return None, ""


def refusal_kind(outcome: str, text: str) -> str:
    """Which capacity the refusal text says ran out."""
    oversize = OVERSIZE_RE.search(text)
    if oversize and int(oversize.group(2)) > int(oversize.group(1)):
        return OVERSIZE
    if CREDITS_RE.search(text):
        return NEEDS_CREDITS
    if outcome == "provider_throttle" and not DAILY_RE.search(text):
        return THROTTLE
    if MONTHLY_RE.search(text):
        return MONTHLY
    if DAILY_RE.search(text):
        return DAILY
    return THROTTLE if outcome == "provider_throttle" else ""


@dataclass(frozen=True)
class Reset:
    kind: str
    until: datetime | None
    reset_source: str

    def fields(self) -> str:
        epoch = int(self.until.timestamp()) if self.until else 0
        return f"kind={self.kind} reset_at={epoch} reset_source={self.reset_source}"


UNDOCUMENTED_SOURCES = frozenset({"opencode-free"})
"""Free lanes whose allowance is not published, so a refusal without a duration is unknown."""


def kind_for_hint(source: str, kind: str, seconds: float) -> str:
    """The period whose ceiling can hold the provider's own duration.

    A duration longer than a throttle's ceiling cannot be a throttle recheck.
    It uses the source's published period when that is daily or monthly; the
    duration itself still comes only from the provider.
    """
    if kind == THROTTLE and seconds > THROTTLE_MAX_SECONDS:
        return MONTHLY if policy(source).period == MONTHLY else DAILY
    return kind


def stated_reset(text: str, observed: datetime) -> datetime | None:
    """The future reset a provider states in its refusal text, if any."""
    for m in STATED_RESET_RE.finditer(text):
        try:
            year = int(m.group(6) or observed.year)
            reset = datetime(year, MONTHS[m.group(4)[:3].lower()], int(m.group(5)),
                             int(m.group(1)), int(m.group(2)), int(m.group(3) or 0), tzinfo=UTC)
            if not m.group(6) and reset <= observed:
                reset = reset.replace(year=year + 1)
        except (KeyError, ValueError):
            continue
        if 0 < (reset - observed).total_seconds() <= MAX_RESET_SECONDS:
            return reset
    return None


def from_text(source: str, outcome: str, text: str, observed: datetime) -> Reset:
    """The cooldown a refusal's own text or relayed headers support."""
    kind = refusal_kind(outcome, text) or THROTTLE
    if kind == OVERSIZE:
        return Reset(OVERSIZE, None, "text")
    if kind in {DAILY, MONTHLY} and (stated := stated_reset(text, observed)) is not None:
        return Reset(kind, clamp(observed, stated, kind), "text")
    hinted, _basis = header_hint(text, observed)
    if hinted is not None and kind in {THROTTLE, DAILY, MONTHLY}:
        seconds = (hinted - observed).total_seconds()
        kind = kind_for_hint(source, kind, seconds)
        return Reset(kind, clamp(observed, hinted, kind), "header")
    wait = wait_seconds(text)
    if wait is not None and kind in {THROTTLE, DAILY}:
        return Reset(kind, clamp(observed, observed + timedelta(seconds=wait), kind), "text")
    if wait is None and WAIT_RE.search(text) and kind in {THROTTLE, DAILY, MONTHLY}:
        # A stated wait that is non-finite, negative or beyond the bound is not
        # evidence; the refusal proves capacity is gone, not when it returns.
        return Reset(kind, None, "unknown")
    if source in UNDOCUMENTED_SOURCES and kind in {THROTTLE, DAILY}:
        # The refusal proves capacity is gone; it does not prove when it returns.
        return Reset(kind, None, "unknown")
    reset_source = "fallback" if kind == THROTTLE else "policy"
    return Reset(kind, policy_reset(source, kind, observed), reset_source)


def resolve(source: str, outcome: str, hint: dict[str, object] | None, observed: datetime) -> Reset:
    """Trusted cooldown for one capacity refusal from a validated marker."""
    if hint:
        kind = str(hint.get("kind") or "")
        reset_source = str(hint.get("reset_source") or "policy")
        epoch = hint.get("reset_at")
        if kind == OVERSIZE:
            return Reset(OVERSIZE, None, reset_source)
        if reset_source == "unknown" and kind in KINDS:
            return Reset(kind, None, "unknown")
        if kind in KINDS and isinstance(epoch, int) and epoch > 0:
            until = datetime.fromtimestamp(epoch, UTC)
            return Reset(kind, clamp(observed, until, kind), reset_source)
    # A class alone is not evidence of the provider's reset period or scope.
    return Reset(THROTTLE, policy_reset(source, THROTTLE, observed), "fallback")


def scope(source: str, kind: str) -> str:
    """account, model or pool: what this refusal blocks."""
    if kind == NEEDS_CREDITS:
        return "pool"
    if kind == THROTTLE:
        # Owner rule: a rate-limited model never cools its siblings.
        return "model"
    return policy(source).scope


MARKER_RE = re.compile(
    r"FACTORY_QUOTA_RESET: source=(?P<source>[a-z][a-z0-9-]*) model=(?P<model>[\w./:-]{1,180}) "
    r"outcome=(?P<outcome>provider_quota|provider_throttle) kind=(?P<kind>[a-z_]+) "
    r"reset_at=(?P<reset_at>\d{1,12}) reset_source=(?P<reset_source>[a-z_]+)\s*$"
)


def parse_marker(message: str) -> dict[str, object] | None:
    match = MARKER_RE.search(message)
    if not match or match["kind"] not in KINDS or match["reset_source"] not in RESET_SOURCES:
        return None
    return {**match.groupdict(), "reset_at": int(match["reset_at"])}


LABELS = {"openrouter-free": "OpenRouter"}
CENTRAL = ZoneInfo("America/Chicago")


def capacity_sentence(source: str, kind: str, until: datetime) -> str:
    """The one-line reason an account quota ended same-run failover."""
    label = LABELS.get(source, source)
    noun = "free allowance" if source.endswith("-free") else "quota"
    local = until.astimezone(CENTRAL)
    when = f"{local:%b} {local.day}, {local.hour % 12 or 12}:{local:%M %p} CT"
    return f"{label} {kind} {noun} used up; resets at {when}"


def account_kind(source: str, outcome: str, log: str) -> str:
    """daily or monthly only when the refusal text itself says the account ran out.

    Unlike the cross-run hint, there is no policy fallback: a refusal without
    readable evidence, a credit refusal or a throttle keeps per-model failover.
    """
    kind = refusal_kind(outcome, refusal_evidence(log))
    return kind if kind in {DAILY, MONTHLY} and scope(source, kind) == "account" else ""


def account_exhaustion(source: str, kind: str, reset: Reset) -> str:
    """kind, reset epoch and sentence for the worker's same-run stop."""
    until = reset.until or policy_reset(source, kind, datetime.now(UTC))
    sentence = capacity_sentence(source, kind, until)
    return f"{kind}\t{int(until.timestamp())}\t{sentence}"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("hint", "account"))
    parser.add_argument("--source", required=True)
    parser.add_argument("--model", required=True)
    parser.add_argument("--outcome", required=True, choices=sorted(CAPACITY_OUTCOMES))
    parser.add_argument("--log", type=Path, required=True)
    parser.add_argument("--probe", action="store_true")
    parser.add_argument("--probe-cache", type=Path)
    args = parser.parse_args()
    observed = datetime.now(UTC)
    try:
        with args.log.open("rb") as handle:
            handle.seek(0, 2)
            handle.seek(max(0, handle.tell() - 65536))
            text = handle.read().decode("utf-8", "replace")
    except OSError:
        text = ""
    kind = account_kind(args.source, args.outcome, text) if args.command == "account" else ""
    if args.command == "account" and not kind:
        return 1
    reset = from_text(args.source, args.outcome, refusal_evidence(text), observed)
    if args.probe and reset.reset_source in {"policy", "fallback"} and reset.kind != NEEDS_CREDITS:
        from factory_quota_probe import probe_reset

        probed = probe_reset(args.source, args.model, reset.kind, observed, args.probe_cache)
        if probed is not None:
            reset = probed
    if kind:
        print(account_exhaustion(args.source, kind, reset))
        return 0
    print(f"source={args.source} model={args.model} outcome={args.outcome} {reset.fields()}")
    return 0


if __name__ == "__main__":
    with __import__("contextlib").suppress(ImportError):
        __import__("factory_crash").install()
    sys.exit(main())
