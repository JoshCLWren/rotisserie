"""Ask a provider when a model is usable again, locally or through the trusted workflow.

The probe is the same one-request function the factory already runs after a
capacity refusal (``factory_quota_probe``). A local key file gives an operator
an answer without a workflow run; ``--via github`` uses the adopter's installed
workflow and its masked Actions secrets. Results are persisted by the same
trusted runtime when a store is configured.
"""

from __future__ import annotations

import os
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from rotisserie.factory_console import runtime
from rotisserie.factory_console.github import GitHub
from rotisserie.factory_console.service import bridge, sync
from rotisserie.factory_console.tracker import Clock

WORKFLOW = "factory-model-availability.yml"
ARTIFACT = "factory-model-availability"
TIMEOUT = 300.0
KEY_FILES = {
    "OPENCODE_API_KEY": Path("~/.config/opencode/go-key"),
    "OPENROUTER_API_KEY": Path("~/.config/opencode/openrouter-key"),
}


class AvailabilityError(RuntimeError):
    """The probe could not run, or the answer could not be read."""


def key_file_env(env: Mapping[str, str] | None = None) -> dict[str, str]:
    """Environment with a local key file filled in when the variable is unset."""
    found = dict(os.environ if env is None else env)
    if not found.get("OPENCODE_API_KEY") and found.get("OPENCODE_ZEN_API_KEY"):
        found["OPENCODE_API_KEY"] = found["OPENCODE_ZEN_API_KEY"]
    for name, path in KEY_FILES.items():
        if found.get(name):
            continue
        expanded = path.expanduser()
        try:
            key = expanded.read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if key:
            found[name] = key
    return found


def probe_direct(repo: str, models: Sequence[str], cache: Path | None = None) -> dict[str, Any]:
    """Probe from this machine, persisting through the trusted runtime when connected."""
    module = runtime.module("factory_model_availability")
    try:
        pairs = module.targets(list(models), [])
        answers = module.observe(pairs, env=key_file_env(), cache=cache)
    except ValueError as exc:
        raise AvailabilityError(str(exc)) from None
    stored: dict[str, int] = {}
    if sync.store_configured():
        stored = module.persist(repo, answers)
    return {
        "schema_version": 1,
        "mode": "direct",
        "models": [answer.to_dict() for answer in answers],
        "stored": stored,
    }


def probe_via_github(
    github: GitHub,
    clock: Clock,
    models: Sequence[str],
    *,
    started: dict[str, object] | None = None,
) -> dict[str, Any]:
    """Run the adopter's availability workflow and return its artifact."""
    result = bridge.run(
        github,
        clock,
        WORKFLOW,
        {"models": ",".join(models)},
        artifact=ARTIFACT,
        timeout=TIMEOUT,
        started=started,
    )
    return {**result.data, "mode": "github", "bridge": result.summary()}
