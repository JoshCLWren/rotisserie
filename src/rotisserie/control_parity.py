"""Which control-room control serves each ``baste`` command.

``tests/test_control_parity.py`` reads the CLI parser and fails unless every
primary subcommand is classified once: mapped to reads and writes of the shared
contract (served by both the local web UI and the hosted control room), or
listed in ``CLI_ONLY`` with the reason it has no browser control. New command
modules declare ``CONTROLS`` or ``CLI_ONLY`` beside their ``COMMANDS``.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from types import ModuleType

from rotisserie.factory_console.commands import _registry

_LEGACY_CONTROLS: dict[str, tuple[str, ...]] = {
    "run": ("write:run",),
    "watch": ("read:watch",),
    "status": ("read:status",),
    "cancel": ("write:cancel",),
    "report": ("read:report",),
    "recap": ("read:recap",),
    "scorecard": ("read:scorecard",),
    "burndown": ("read:burndown",),
    "turning": ("read:turning",),
    "heal": ("read:heal",),
    "alerts": ("read:alerts",),
    "attempts": ("read:attempts",),
    "splits": ("read:splits",),
    "stats": ("read:stats",),
    "settings": ("read:settings", "write:settings"),
    "prioritize": ("write:prioritize",),
    "why": ("read:why",),
    "ready": ("read:ready",),
    "claim": ("write:claim",),
    "finish": ("write:finish",),
    "runs": ("read:runs",),
    "ci-stats": ("read:ci-stats",),
    "history": ("read:history",),
    "estimate": ("read:estimate", "write:estimate_neon"),
    "follow": ("read:follow",),
    "unstick": ("read:unstick", "write:unstick"),
    "outcomes": ("read:outcomes",),
    "parks": ("read:parks",),
    "close": ("write:close",),
    "reopen": ("write:reopen",),
    "approve": ("write:approve",),
    "doctor": ("read:doctor", "write:doctor_fix"),
    "limits": ("read:limits",),
    "failures": ("read:failures",),
    "backoffs": ("read:backoffs", "write:backoffs_reset"),
    "db-usage": ("read:db-usage",),
    "migrations": ("read:migrations",),
    "crashes": ("read:crashes", "read:crash-trace"),
    "schema": ("read:schema", "write:schema_apply"),
    "store": ("read:store", "write:store_selftest", "write:store_export", "write:store_migrate"),
    "labels": ("read:labels", "write:labels"),
    "conflicts": ("read:conflicts",),
    "sync": ("write:sync",),
    "leases": ("read:leases", "write:release_expired"),
    "checks": ("read:checks",),
    "prs": ("read:prs",),
    "review": ("read:review",),
    "allow-self-review": ("write:allow_self_review",),
    "providers": ("read:providers", "write:provider_switch"),
    "models": ("read:models", "write:model_switch"),
    "incident": ("read:incident", "write:incident_start", "write:incident_stop"),
    "assign": ("write:assign",),
    "assigned": ("read:assigned",),
    "health": ("write:health_reset",),
    "outcome": ("read:outcome",),
}

_AGENT = (
    "outside-agent claim protocol: the agent's own identity must hold the fenced "
    "claim, so an operator in a browser uses claim and finish instead"
)
_PAUSE = (
    "owner decision: pausing turns factory workflows off and writes a repository "
    "variable, which needs the owner's own gh login with the workflow scope; the "
    "operator workflow's Actions token can do neither"
)
_LEGACY_CLI_ONLY: dict[str, str] = {
    "answer": (
        "answers claim comments as the local GitHub login from that person's own computer; "
        "the label-claim job answers them everywhere else"
    ),
    "pause": _PAUSE,
    "resume": _PAUSE,
    "label-event": "handles one GitHub label event; only trusted Actions may run it",
    "estimate-history": (
        "publishes store history inside the label claim workflow; only trusted Actions "
        "may run it, and Exact estimate (store) starts that workflow"
    ),
    "cache-trim": "deletes files on the operator's own disk; the hosted control room never may",
    "use": "saves this machine's default repository; each control room serves one repository",
    "glossary": (
        "static reference text: it prints fixed plain-English definitions and reads no "
        "live factory state, so there is nothing for a control room to fetch; live "
        "label data is already under the labels control in both control rooms"
    ),
    "disposition": (
        "one-sentence summary of one item's labels (or of labels typed on the command "
        "line); the labels and why controls already show the same item's labels and "
        "next step in both control rooms, so a separate sentence control adds no data"
    ),
    "next": _AGENT,
    "refill": (
        "coordinator loop view: composes the PR backlog, local claims and main "
        "verification into a dispatch plan; each read it shows has its own control"
    ),
    "refresh": (
        "local maintenance: trial-merges main into approved branches in a temporary "
        "clone and --execute pushes to those branches with the operator's own git "
        "credentials, which the hosted control room does not have or may not do"
    ),
    "drain": (
        "batch arming over every open PR: it rewrites labels and attaches auto-merge "
        "across the whole backlog from one decision, while the control room acts on "
        "one selected PR at a time"
    ),
    "ci-watchdog": (
        "fleet-wide scan over every reviewed PR's CI Summary plus an explicit "
        "--retrigger dispatch for many heads at once; the control room acts on one "
        "selected PR at a time and each PR it reports has its own review/checks controls"
    ),
    "wait-for-work": _AGENT,
    "reserve-next": _AGENT,
    "renew": _AGENT,
    "release": _AGENT,
    "handoff": _AGENT,
    "revoke": (
        "deferred: removes an outside agent's claim in the store, which the write "
        "operator workflow cannot reach yet"
    ),
    "groom": (
        "deferred: a two-step backlog edit whose apply step takes a reviewed plan file, "
        "which a single browser control cannot hold"
    ),
}


def collect_parity(
    modules: Iterable[ModuleType],
    legacy_controls: Mapping[str, tuple[str, ...]],
    legacy_cli_only: Mapping[str, str],
) -> tuple[dict[str, tuple[str, ...]], dict[str, str]]:
    """Collect co-located declarations without overriding other command owners."""
    controls, cli_only = dict(legacy_controls), dict(legacy_cli_only)
    for module in modules:
        owned = {command.name for command in module.COMMANDS}
        exposed: dict[str, tuple[str, ...]] = getattr(module, "CONTROLS", {})
        excluded: dict[str, str] = getattr(module, "CLI_ONLY", {})
        for name in exposed.keys() | excluded.keys():
            if name not in owned:
                raise ValueError(f"{module.__name__} does not own {name!r}")
            if name in controls or name in cli_only or (name in exposed and name in excluded):
                raise ValueError(f"duplicate parity for {name!r} in {module.__name__}")
        controls.update(exposed)
        cli_only.update(excluded)
    return controls, cli_only


CONTROLS, CLI_ONLY = collect_parity(_registry.command_modules(), _LEGACY_CONTROLS, _LEGACY_CLI_ONLY)
