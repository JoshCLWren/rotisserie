"""Locate factory workflows: reusable logic in Rotisserie, thin callers for adopters."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

REUSABLE = Path(__file__).resolve().parents[2] / ".github" / "workflows"
CALLERS = Path(__file__).resolve().parents[1] / "install" / "callers"
RUNTIME_STEPS = frozenset(
    {
        "Set up factory Python",
        "Check out Rotisserie factory runtime",
        "Bootstrap factory runtime",
        "Overlay Rotisserie factory runtime",
    }
)


def own_steps(job: dict[str, Any]) -> list[dict[str, Any]]:
    """The job's steps without the Python setup and runtime overlay every job shares."""
    return [step for step in job.get("steps") or [] if step.get("name") not in RUNTIME_STEPS]


def read_only(job: dict[str, Any]) -> bool:
    """Whether a job is granted only read scopes, so it cannot write leases or deliver."""
    permissions = job.get("permissions")
    return isinstance(permissions, dict) and "write" not in permissions.values()


def _sections(text: str) -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    for line in text.splitlines(keepends=True):
        if line[:1].isalpha() and ":" in line:
            found.append((line.split(":", 1)[0], line))
        elif found:
            found[-1] = (found[-1][0], found[-1][1] + line)
        else:
            found.append(("", line))
    return found


def adopter_view(name: str) -> str:
    """The workflow as it runs in an adopter: caller triggers around the reusable jobs."""
    reusable = (REUSABLE / name).read_text(encoding="utf-8")
    caller = CALLERS / name
    if not caller.exists():
        return reusable
    triggers = "".join(
        body
        for key, body in _sections(caller.read_text(encoding="utf-8"))
        if key in ("run-name", "on", "concurrency")
    )
    return "".join(
        triggers if key == "on" else body
        for key, body in _sections(reusable)
        if key not in ("run-name", "concurrency")
    )


def resolved_group(
    expression: str, inputs: dict[str, str], *, github: dict[str, str] | None = None
) -> str:
    """Evaluate a concurrency group for one set of caller inputs.

    Supports the subset the factory uses: ``inputs.x``, ``github.x``, string
    literals, ``format``, ``!``, ``&&`` and ``||``. GitHub's operators return
    their operands and treat an empty string as false, exactly like Python's.
    ``github`` defaults to run 0 so run-unique groups resolve deterministically;
    pass distinct ``run_id`` values to prove two runs land in different groups.
    """
    body = str(expression).strip()
    if not (body.startswith("${{") and body.endswith("}}")):
        return body
    body = body[3:-2]
    body = re.sub(r"inputs\.(\w+)", r"inputs.get('\1', '')", body)
    body = re.sub(r"github\.(\w+)", r"github.get('\1', '')", body)
    body = re.sub(r"!(?!=)", " not ", body).replace("&&", " and ").replace("||", " or ")

    def fmt(template: str, *args: str) -> str:
        return template.format(*args)

    context = {"run_id": "0", "event_name": "", **(github or {})}
    return str(eval(body, {"__builtins__": {}}, {"inputs": inputs, "github": context, "format": fmt}))  # noqa: S307
