"""Which control-room control serves each ``baste`` command.

``tests/test_control_parity.py`` reads the CLI parser and fails unless every
subcommand is listed here once: mapped to reads and writes of the shared
contract (served by both the local web UI and the hosted control room), or
listed in ``CLI_ONLY`` with the reason it has no browser control.
"""

from __future__ import annotations

CONTROLS: dict[str, tuple[str, ...]] = {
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
    "board": ("read:board",),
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
CLI_ONLY: dict[str, str] = {
    "lint": (
        "pre-filing diagnostics on a body file on the operator's computer; "
        "a browser must not be able to request arbitrary local file reads. "
        "The existing why control remains the filed issue's live eligibility view."
    ),
    "checkpoint-cleanup": "read-only checkpoint inventory for handoff to repository maintainers",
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
    "epic": "read-only, explicit issue-body and link preview; no browser write control",
    "cache-trim": "deletes files on the operator's own disk; the hosted control room never may",
    "use": "saves this machine's default repository; each control room serves one repository",
    "glossary": (
        "static reference text: it prints fixed plain-English definitions and reads no "
        "live factory state, so there is nothing for a control room to fetch; live "
        "label data is already under the labels control in both control rooms"
    ),
    "park-plan": (
        "preflight-only label and store snapshot for a future operator park command; "
        "no browser mutation or durable transition is implemented. The existing labels "
        "and leases controls show the live evidence in either control room."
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
    "re-age": (
        "moves a pull request to a new one and closes the old one under a store lease, "
        "which the hosted control room cannot take; the scheduled stale check already "
        "does it without an operator"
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
