#!/usr/bin/env python3
"""Ask free-model providers when a model is usable again, and record the answer.

Free-tier allowances are not published upstream. The only authoritative signal
is a provider refusal's Retry-After header (or ``X-RateLimit-Reset``). This
module runs the existing one-request probe (``factory_quota_probe``) for an
explicit model list, prints a compact table, and records the boundary in the
existing ``factory_model_health`` cooldown, so the scheduler needs no probe.
A refusal without a duration is recorded as ``unknown``: no duration is guessed.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from factory_model_boost import worker_targets
from factory_quota_probe import BASIS_UNKNOWN, ProbeResult, probe_once

SOURCE_ALIASES = {"opencode-go": "opencode-free", "opencode": "opencode-free"}


@dataclass(frozen=True)
class Availability:
    source: str
    model: str
    status: str
    available_after: datetime | None
    basis: str
    kind: str = ""
    http_status: int | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "source": self.source,
            "model": self.model,
            "status": self.status,
            "available_after": self.available_after.isoformat() if self.available_after else None,
            "basis": self.basis,
            "kind": self.kind,
            "http_status": self.http_status,
        }


def _target(token: str, default_source: str = "") -> tuple[str, str]:
    """A factory source and its recorded model id from ``provider/model`` or a bare id."""
    token = token.strip()
    if not token:
        raise ValueError("empty model id")
    if "/" in token:
        prefix, _, model = token.partition("/")
        if not model:
            raise ValueError(f"missing model after {prefix}/")
        source = SOURCE_ALIASES.get(prefix, prefix)
        if source == "opencode-free":
            return source, token
        return source, model
    if not default_source:
        raise ValueError(f"{token!r} needs a provider (use provider/model)")
    return SOURCE_ALIASES.get(default_source, default_source), token


def _split(values: Iterable[str] | str) -> list[str]:
    if isinstance(values, str):
        values = values.replace("\n", ",").split(",")
    return [item.strip() for item in values if item and item.strip()]


def targets(
    models: Sequence[str] | str = (), providers: Sequence[str] | str = ()
) -> list[tuple[str, str]]:
    """Explicit pairs, else the models an active boost names, optionally per provider."""
    names = _split(models)
    wanted = {SOURCE_ALIASES.get(item, item) for item in _split(providers)}
    if names:
        found = {_target(name) for name in names}
        return sorted(found)
    configured = {
        (boost.source, boost.model)
        for boost in worker_targets().values()
        if not wanted or boost.source in wanted
    }
    if not configured:
        raise ValueError(
            "name provider/model ids, or configure a free-promo boost (FACTORY_BOOSTED_MODELS)"
        )
    return sorted(configured)


def observe(
    pairs: Iterable[tuple[str, str]],
    observed: datetime | None = None,
    *,
    env: Mapping[str, str] | None = None,
    opener: Any | None = None,
    cache: Path | None = None,
) -> list[Availability]:
    """Probe each pair once and return the parsed answers."""
    at = observed or datetime.now(UTC)
    answers: list[Availability] = []
    for source, model in pairs:
        result: ProbeResult = probe_once(
            source, model, at, env=env, opener=opener, cache=cache
        )
        answers.append(
            Availability(
                source=source,
                model=model,
                status=result.status,
                available_after=result.reset.until if result.reset else None,
                basis=result.basis or BASIS_UNKNOWN,
                kind=result.reset.kind if result.reset else "",
                http_status=result.http_status,
            )
        )
    return answers


def persist(repo: str, answers: Sequence[Availability]) -> dict[str, int]:
    """Write each answer through the existing health/cooldown machinery."""
    from factory_turso_backoff import record_availability

    return record_availability(repo, [answer.to_dict() for answer in answers])


def _table(answers: Sequence[Availability]) -> str:
    lines = [
        "| model | source | status | available_after | basis |",
        "| --- | --- | --- | --- | --- |",
    ]
    for answer in answers:
        when = answer.available_after.isoformat() if answer.available_after else "unknown"
        lines.append(
            f"| {answer.model} | {answer.source} | {answer.status} | {when} | {answer.basis} |"
        )
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", nargs="?", default="observe", choices=("observe",))
    parser.add_argument("--models", default="", help="comma-separated provider/model ids")
    parser.add_argument("--providers", default="", help="only these factory sources")
    parser.add_argument("--repo", default="", help="store repository (default: adopter config)")
    parser.add_argument("--json", type=Path, help="write the machine-readable result here")
    parser.add_argument("--cache", type=Path, help="probe cache file (one answer per model)")
    parser.add_argument("--no-persist", action="store_true", help="print only; write no store row")
    args = parser.parse_args()
    try:
        pairs = targets(args.models, args.providers)
    except ValueError as exc:
        print(f"[factory-model-availability] {exc}", file=sys.stderr)
        return 2
    answers = observe(pairs, cache=args.cache)
    stores: dict[str, int] = {}
    if not args.no_persist:
        from factory_adopter import repository
        from factory_turso_core import enabled

        if enabled():
            stores = persist(args.repo or repository(), answers)
    payload = {
        "schema_version": 1,
        "observed_at": datetime.now(UTC).isoformat(),
        "models": [answer.to_dict() for answer in answers],
        "stored": stores,
    }
    if args.json is not None:
        args.json.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(_table(answers))
    if stores:
        print(
            "stored "
            + ", ".join(f"{name}={value}" for name, value in sorted(stores.items()))
        )
    return 0


if __name__ == "__main__":
    with __import__("contextlib").suppress(ImportError):
        __import__("factory_crash").install()
    raise SystemExit(main())
