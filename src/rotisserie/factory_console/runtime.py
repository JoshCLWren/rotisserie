"""Read provider, worker and settings metadata from the factory runtime itself.

The operator console never keeps its own provider list, worker roster or
settings table. It loads the same modules the dispatcher overlays into adopter
repositories (``factory/.github/scripts``). Wheels carry a copy of those files
under ``rotisserie/factory_console/factory_runtime``; a source checkout reads
them in place. The dispatcher still validates everything at execution time.
"""

from __future__ import annotations

import functools
import importlib
import json
import os
import subprocess
import sys
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType

from rotisserie.factory_console.runtime_manifest import (
    RUNTIME_DEPENDENCIES as RUNTIME_DEPENDENCIES,
)
from rotisserie.factory_console.runtime_manifest import RUNTIME_MODULES as RUNTIME_MODULES
from rotisserie.factory_console.runtime_manifest import RUNTIME_SOURCES as RUNTIME_SOURCES

# Factory provider keys that the GitHub dispatch accepts under another name.
PROVIDER_ALIASES = {"opencode-go": "opencode-free", "opencode-free": "opencode-free"}


class RuntimeUnavailableError(RuntimeError):
    """The packaged factory runtime metadata could not be loaded."""


def runtime_directory() -> Path:
    packaged = Path(__file__).with_name("factory_runtime")
    if (packaged / "factory_worker_slots.py").is_file():
        return packaged
    checkout = Path(__file__).resolve().parents[3] / "factory" / ".github" / "scripts"
    if (checkout / "factory_worker_slots.py").is_file():
        return checkout
    raise RuntimeUnavailableError(
        "This Rotisserie installation is missing its factory runtime files; reinstall it."
    )


_BOUND_PREFIX: dict[str, str] = {}


def bind_repository(repository: str) -> None:
    """Derive the runtime modules' comment-marker prefix from the target repository.

    An operator's own FACTORY_MARKER_PREFIX wins, as it does in a workflow.
    """
    current = os.environ.get("FACTORY_MARKER_PREFIX")
    if current is not None and current != _BOUND_PREFIX.get("value"):
        return
    prefix = str(module("factory_adopter").marker_prefix(repository))
    if prefix == current:
        return
    os.environ["FACTORY_MARKER_PREFIX"] = _BOUND_PREFIX["value"] = prefix
    module.cache_clear()
    for name in RUNTIME_SOURCES:
        sys.modules.pop(name, None)


@functools.cache
def module(name: str) -> ModuleType:
    if name not in RUNTIME_MODULES:
        raise RuntimeUnavailableError(f"{name} is not a factory runtime module")
    # The directory stays on sys.path: the runtime modules import siblings inside
    # function bodies, long after this import returns.
    directory = str(runtime_directory())
    if directory not in sys.path:
        sys.path.insert(0, directory)
    try:
        return importlib.import_module(name)
    except ImportError as exc:  # pragma: no cover - packaging defect
        raise RuntimeUnavailableError(f"factory runtime module {name} failed to load") from exc


@dataclass(frozen=True)
class Provider:
    """One factory provider integration, in operator vocabulary."""

    key: str  # what the operator types and the dispatcher accepts
    source: str  # the factory's internal source key (worker identities, the store)
    name: str
    model_prefix: str  # the primary exact-model prefix, shown to operators
    secrets: tuple[str, ...]  # GitHub secret names it needs; empty means none
    needs_variable: str = ""  # an Actions variable that must be enabled
    model_prefixes: tuple[str, ...] = ()  # every exact-model prefix accepted

    def __post_init__(self) -> None:
        if not self.model_prefixes and self.model_prefix:
            object.__setattr__(self, "model_prefixes", (self.model_prefix,))
        if not self.model_prefix and self.model_prefixes:
            object.__setattr__(self, "model_prefix", self.model_prefixes[0])

    @property
    def prefixes(self) -> tuple[str, ...]:
        """Every exact-model prefix, with the legacy single-prefix fallback."""
        if self.model_prefixes:
            return self.model_prefixes
        return (self.model_prefix,) if self.model_prefix else ()


def _string(value: object) -> str:
    return value if isinstance(value, str) else ""


def providers() -> list[Provider]:
    """Every provider the factory runtime integrates, discovered not listed."""
    slots = module("factory_worker_slots")
    registry = module("factory_provider_registry")
    credentials = module("factory_dispatch_credential_filter")
    manual = module("factory_manual_model")
    sources: tuple[str, ...] = tuple(str(item) for item in slots.sources())
    specs = registry.PROVIDERS
    result: list[Provider] = []
    for source in sources:
        key = "opencode-go" if source == "opencode-free" else source
        spec = specs.get(source)
        name = _string(getattr(spec, "name", "")) or _NATIVE_NAMES.get(source, source)
        prefixes = _model_prefixes(manual, source)
        prefix = prefixes[0] if prefixes else ""
        requirements = credentials.source_requirements(source)
        secrets: list[str] = []
        variable = ""
        if source not in credentials.ANONYMOUS and requirements is not None:
            for flag in requirements:
                flag_name = str(flag)
                if flag_name == "FACTORY_OMNIROUTE_ENABLED":
                    variable = flag_name
                elif flag_name.startswith("FACTORY_HAS_"):
                    secrets.append(flag_name.removeprefix("FACTORY_HAS_"))
        result.append(Provider(key, source, name, prefix, tuple(secrets), variable, prefixes))
    return sorted(result, key=lambda item: item.key)


# Display names for OpenCode-native integrations that have no registry entry.
_NATIVE_NAMES = {
    "opencode-free": "OpenCode Go",
    "openrouter-free": "OpenRouter free models",
    "kilo-auto": "Kilo",
    "omniroute-free": "OmniRoute",
}


def _model_prefixes(manual: ModuleType, source: str) -> tuple[str, ...]:
    """The prefixes the runtime's model validator accepts; () means automatic choice only."""
    spec = module("factory_provider_registry").PROVIDERS.get(source)
    candidates = [
        "opencode-go",
        "opencode",
        "openrouter",
        "kilo",
        _string(getattr(spec, "provider", "")),
    ]
    suffix = ":free" if source == "openrouter-free" else ""
    found: list[str] = []
    for candidate in filter(None, candidates):
        try:
            manual.validate_model_syntax(source, f"{candidate}/probe{suffix}")
        except ValueError:
            continue
        prefix = candidate + "/"
        if prefix not in found:
            found.append(prefix)
    return tuple(found)


def resolve_provider(value: str) -> Provider:
    wanted = PROVIDER_ALIASES.get(value, value)
    for provider in providers():
        if provider.key == value or provider.source == wanted:
            return provider
    known = ", ".join(provider.key for provider in providers())
    raise ValueError(f"Unknown provider {value!r}. Available: {known}")


def _provider_named(head: str) -> Provider | None:
    """The provider a key, source, or exact-model prefix head names, if any."""
    wanted = PROVIDER_ALIASES.get(head, head)
    for provider in providers():
        if provider.key == head or provider.source == wanted or head + "/" in provider.prefixes:
            return provider
    return None


def _exact_unsupported(provider: Provider) -> str:
    return (
        f"{provider.key} does not accept an exact model; use 'auto' (baste run {provider.key} auto)"
    )


def validate_model(provider: Provider, model: str) -> None:
    """The dispatcher's exact-model rule, restated in operator vocabulary."""
    if model == "auto":
        return
    try:
        module("factory_manual_model").validate_model_syntax(provider.source, model)
    except ValueError as exc:
        if not provider.prefixes:
            raise ValueError(_exact_unsupported(provider)) from exc
        suffix = ":free" if provider.source == "openrouter-free" else ""
        expected = " or ".join(f"{prefix}<model>{suffix}" for prefix in provider.prefixes)
        if str(exc).startswith("Model does not belong"):
            detail = (
                f"Model {model!r} does not belong to provider {provider.key!r}; expected {expected}"
            )
        else:
            detail = f"{exc} for {provider.key!r}; expected an exact model as {expected}"
        raise ValueError(detail) from exc


def qualify_model(provider: Provider, model: str) -> str:
    """Exact model ID for ``provider``: a local ID gets its prefix; ``auto`` passes through."""
    if model == "auto":
        return model
    if not provider.prefixes:
        raise ValueError(_exact_unsupported(provider))
    head = model.split("/", 1)[0]
    if not any(model.startswith(prefix) for prefix in provider.prefixes) and (
        "/" not in model or _provider_named(head) is None
    ):
        model = provider.prefixes[0] + model
    validate_model(provider, model)
    return model


def worker_sources() -> dict[str, str]:
    """Every valid worker identity (regular and operator overflow) to its source."""
    identities = module("factory_worker_slots").all_identities()
    return {str(worker): str(source) for worker, source in identities.items()}


def provider_for_worker(worker: str) -> Provider | None:
    source = worker_sources().get(worker)
    if source is None:
        return None
    return next((item for item in providers() if item.source == source), None)


def provider_for_source(source: str) -> str:
    """Display name for a factory source key."""
    found = next((item for item in providers() if item.source == source), None)
    return found.name if found else source


def regular_slot_count() -> int:
    return int(module("factory_worker_slots").slot_count({}))


def worker_slot_number(worker: str) -> int | None:
    """One-based slot number for display, or None for an unknown identity."""
    try:
        slot = module("factory_worker_slots").resolve(worker, {})
    except ValueError:
        return None
    return int(slot.index) + 1


@dataclass(frozen=True)
class SettingInfo:
    name: str
    default: str
    title: str
    description: str
    unit: str
    minimum: int
    maximum: int
    group: str


def settings() -> list[SettingInfo]:
    registry = module("factory_settings")
    return [
        SettingInfo(
            str(item.name),
            str(item.default),
            str(item.title),
            str(item.description),
            str(item.unit),
            int(item.minimum),
            int(item.maximum),
            str(item.group),
        )
        for item in registry.SETTINGS
    ]


def validate_setting(name: str, value: str) -> str:
    registry = module("factory_settings")
    if name not in registry.BY_NAME:
        raise ValueError(f"Unknown setting {name}")
    return str(registry.validate(registry.BY_NAME[name], value))


def published_models(provider: Provider) -> list[str]:
    """Models a provider publicly lists, when it has a public catalog."""
    catalog = module("factory_published_model_catalog")
    if provider.source not in catalog.PUBLIC_CATALOGS:
        return []
    payload = catalog.published_catalog(provider.source, timeout=10)
    return [str(item) for item in catalog.catalog_model_ids(provider.source, payload)]


# Queue eligibility ("why") -------------------------------------------------------

type Row = Mapping[str, object]


def setting_integer(name: str, variables: Mapping[str, str]) -> int:
    """A numeric setting as the factory workflows see it (repository variables only)."""
    registry = module("factory_settings")
    env = {registry.REPO_VARS_ENV: json.dumps(dict(variables))}
    return int(registry.integer(name, env=env))


@contextmanager
def _adopter_repository(repository: str) -> Iterator[None]:
    """The adopter modules name their repository from GITHUB_REPOSITORY, as in a workflow."""
    previous = os.environ.get("GITHUB_REPOSITORY")
    os.environ["GITHUB_REPOSITORY"] = repository
    try:
        yield
    finally:
        if previous is None:
            os.environ.pop("GITHUB_REPOSITORY", None)
        else:
            os.environ["GITHUB_REPOSITORY"] = previous


def stale_report(repository: str) -> dict[str, object]:
    """The age check the dispatcher runs, read only: which open pull requests are too old."""
    with _adopter_repository(repository):
        return {"results": module("stale_pr_decay").process_stale_prs(dry_run=True)}


# The failures the controller treats as "intake unavailable; hold fresh issues".
INTAKE_ERRORS: tuple[type[Exception], ...] = (
    KeyError,
    OSError,
    RuntimeError,
    ValueError,
    json.JSONDecodeError,
    subprocess.SubprocessError,
)


def intake_verdicts(
    control: object,
    issues: list[Row],
    prs: list[Row],
    *,
    repository: str,
    revision: str,
    now: int,
    pr_wip_limit: int,
    review_backlog_limit: int,
) -> dict[int, tuple[bool, tuple[str, ...]]] | None:
    """Rotisserie's issue-intake verdicts, computed exactly as the controller does.

    Returns None while the adopter lane is legacy (no intake restriction). Raises one of
    ``INTAKE_ERRORS`` when undecidable; the controller then admits no fresh issue.
    """
    adopter = module("factory_rotisserie_adopter")
    with _adopter_repository(repository):
        raw = adopter.intake_verdicts(
            control,
            [dict(row) for row in issues],
            [dict(row) for row in prs],
            revision=revision,
            now=now,
            command=[sys.executable, "-m", "rotisserie"],
            pr_wip_limit=pr_wip_limit,
            review_backlog_limit=review_backlog_limit,
        )
    if raw is None:
        return None
    return {
        int(number): (bool(eligible), tuple(str(reason) for reason in reasons))
        for number, (eligible, reasons) in raw.items()
    }


@dataclass(frozen=True)
class Explanation:
    """Why one issue is or is not queue-eligible, from the dispatcher's own rules."""

    issue: int
    eligible: bool
    reasons: tuple[str, ...]
    labels: tuple[str, ...]
    owning_prs: tuple[int, ...]
    pr_wip: int
    pr_wip_limit: int
    review_backlog: int
    review_backlog_limit: int
    bypasses_wip_limit: bool
    bypasses_saturated_review_backlog: bool
    intake: str  # legacy-unrestricted | authorized | not-authorized
    open_blocker: bool | None
    incident_pause: bool = False
    parked: int = 0
    parked_limit: int = 0
    refused: tuple[Row, ...] = ()  # the ranking gates that dropped it


def explain_issue(
    number: int,
    payload: Row,
    *,
    issues: list[Row],
    prs: list[Row],
    intake: set[int] | None,
    open_blocker: bool | None,
    pr_wip_limit: int,
    review_backlog_limit: int,
    incidents: Mapping[int, int] | None = None,
    external_wip: int = 0,
    wip_limits: Mapping[str, int] | None = None,
    ranking: object = None,  # ``board_ranking`` of the same board
) -> Explanation:
    report = module("factory_work_policy").explain_issue_report(
        number,
        dict(payload),
        issues=[dict(row) for row in issues],
        prs=[dict(row) for row in prs],
        no_diff_attempts={},  # no-diff retries never gate intake (#90)
        intake=intake,
        open_blocker=open_blocker,
        pr_wip_limit=pr_wip_limit,
        review_backlog_limit=review_backlog_limit,
        incidents=incidents,
        external_wip=external_wip,
        wip_limits=wip_limits,
        ranking=ranking,
    )
    gates = report["dynamic_gates"]
    blocker = gates.get("open_dependency_blocker")
    return Explanation(
        issue=int(report["issue"]),
        eligible=bool(report["eligible"]),
        reasons=tuple(str(item) for item in report["reasons"]),
        labels=tuple(str(item) for item in report["labels"]),
        owning_prs=tuple(int(item) for item in report["open_canonical_prs"]),
        pr_wip=int(gates["factory_pr_wip"]) + external_wip,
        pr_wip_limit=int(gates["factory_pr_wip_limit"]),
        review_backlog=int(gates["review_backlog"]),
        review_backlog_limit=int(gates["review_backlog_limit"]),
        bypasses_wip_limit=bool(gates["bypasses_wip_limit"]),
        bypasses_saturated_review_backlog=bool(gates["bypasses_saturated_review_backlog"]),
        intake=str(gates["rotisserie_intake"]),
        open_blocker=None if blocker is None else bool(blocker),
        incident_pause=bool(gates.get("incident_intake_pause")),
        parked=int(gates.get("parked_prs", 0)),
        parked_limit=int(gates.get("parked_pr_limit", 0)),
        refused=tuple(dict(gate) for gate in report.get("refused", ())),
    )


@dataclass(frozen=True)
class BacklogPR:
    """A PR counted toward FACTORY_REVIEW_BACKLOG_LIMIT, with the action it needs."""

    number: int
    title: str
    stage: str
    owner: str  # factory owner label; "factory:unowned" when a worker may take it
    conflicted: bool
    action: str  # merge-conflict | ci-repair | review-findings | review

    @property
    def free(self) -> bool:
        return self.owner in ("", "factory:unowned")


def completion_backlog(prs: list[Row]) -> list[BacklogPR]:
    rows = module("factory_work_policy").completion_backlog([dict(row) for row in prs])
    return [
        BacklogPR(
            int(row["number"]),
            str(row["title"]),
            str(row["stage"] or ""),
            str(row["owner"] or ""),
            bool(row["conflicted"]),
            str(row["action"] or "review"),
        )
        for row in rows
    ]


def pr_wip_count(prs: list[Row]) -> int:
    """Factory PRs holding a worker lease; live outside claims count on top of these."""
    return int(module("factory_work_policy").factory_pr_wip_count([dict(row) for row in prs]))


def linked_issue(pr: Row) -> int | None:
    """The issue a PR delivers (branch name, closing keyword, or ``Fix #N`` title)."""
    found = module("factory_work_policy").linked_issue_from_pr(dict(pr))
    return None if found is None else int(found)
