"""``baste`` (also ``rotisserie factory``): the operator console for the software factory.

Every command reads real factory state. Only ``estimate`` predicts, and it
shows the past items behind each figure. Human output is the default.
``--json`` prints one machine-readable document. Exit codes:

  0  success (request accepted / worker started / work finished)
  2  the command was used incorrectly
  3  no work was assigned (nothing eligible, or the item is held by another worker)
  4  something failed (the scheduler, the worker, or the model)
  5  GitHub could not be reached, or the login lacks access
  6  the outcome could not be confirmed
  10  turning --follow: the factory is Burning (no worker starts while work waits)
  11  turning --follow: the factory is Slowing (control workflow failures)
  130  you stopped watching (the factory keeps working)
"""

from __future__ import annotations

import argparse
import re
from dataclasses import dataclass, field
from typing import Any

from rotisserie.factory_console.context import UsageError
from rotisserie.factory_console.service import catalog, dispatch
from rotisserie.factory_console.service.report import OUTCOME_WORDS as OUTCOME_WORDS
from rotisserie.factory_console.tracker import Result

EXIT_OK = 0
EXIT_USAGE = 2
EXIT_INTERRUPTED = 130
TARGET = re.compile(r"^(issue|pr):([1-9][0-9]*)$")
ACTIONS = ("advance", "implement", "merge-conflict", "ci-repair", "review-findings", "review")
ACTION_WORDS = {
    "implement": "write the change",
    "review": "review the pull request",
    "review-findings": "address review feedback",
    "ci-repair": "fix failing checks",
    "merge-conflict": "resolve merge conflicts",
    "advance": "do whatever the item needs next",
}
STATS_BRANCH = "factory-status-live"
PRIORITY_LABELS = (
    "ralph-priority:critical",
    "ralph-priority:high",
    "ralph-priority:medium",
    "ralph-priority:low",
)
TAKE_OVER_ATTEMPTS = 2
FORCE_EXPLANATION = (
    "Ignores the factory's own limits (open-PR and review limits, cooldowns, "
    "health history, budgets, pauses, worker counts). It still cannot take "
    "work another worker holds; stop or take over that worker instead."
)


@dataclass
class Outcome:
    result: Result
    exit_code: int
    data: dict[str, object] = field(default_factory=dict)


Request = dispatch.Request


def _split_target(target: str) -> tuple[str, int]:
    match = TARGET.match(target)
    if match is None:
        raise UsageError("Targets look like issue:123 or pr:123.")
    return match.group(1), int(match.group(2))


def _rows(value: object) -> list[dict[str, object]]:
    return [row for row in value if isinstance(row, dict)] if isinstance(value, list) else []


discover_models = catalog.discover_models

PROVIDERS_HELP = """\
List providers, or turn one off or on for the whole fleet.

  baste providers
  baste providers disable local-ollama --reason "fans too loud"
  baste providers enable local-ollama
  baste providers audit
  baste providers audit --window 24h --min-runs 5
  baste providers audit --apply --reason "0 delivered in 7d"

A turned-off provider is skipped by every lane on the next dispatcher tick:
roster offers, automatic targets, unstick, cross-provider failover, the local
Ollama review offer and PR-Agent advisory review. Only a run that names the
provider explicitly ('baste run PROVIDER ...') may still use it.
Work already running is not cancelled; stop it with
'baste cancel issue:N' (or pr:N).

'baste providers audit' lists providers that ran at least --min-runs times and
delivered no PR in --window (24h or 7d), worst waste first. A zero-delivery
provider is still eligible for work: a free offer can turn hot at any time.
The audit changes nothing unless you pass --apply, which turns each one off
with the given --reason. Turning one off is a hard stop, not a tune-up.

Adding a provider is a Rotisserie code change, not a switch: add its entry to
factory/.github/scripts/factory_provider_registry.py, add a FACTORY_HAS_<SECRET>
line to both dispatch steps in .github/workflows/fixed-model-factory-dispatch.yml,
pass the secret through the adopter's caller workflows, and set the secret in
the adopter repository. See docs/factory-console.md.
"""
MODELS_HELP = """\
List a provider's models, or turn one model off or on for the whole fleet.

  baste models opencode-go
  baste models availability opencode-go/subq-savant-1.4-free
  baste models orcarouter --billing factory-fleet-catalogs.json
  baste models disable opencode-go opencode-go/hy4-flash-free --reason "loops"
  baste models enable opencode-go opencode-go/hy4-flash-free
  baste models boost opencode-go opencode-go/subq-savant-1.4-free --until 72h --reason "free promo"
  baste models unboost opencode-go opencode-go/subq-savant-1.4-free

MODEL is the ID the listing shows. Automatic model choice, failover and
unstick never pick a turned-off model; a run that names that exact model may.

Boost keeps the named free provider/model pair busy despite ordinary factory
provider/model cooldowns. The attempt uses that exact free route or skips: no
substitute model or paid fallback. Operator switches, confirmed quota/access
limits, and concurrent reservation limits still apply. Redlining requires a
future --until: set it to the end of the free window. An entry without expiry
does not redline. After expiry normal selection resumes. A listed boost does
not prove that a worker ran the model.

--billing groups the catalog into paid-credit, free and unknown-price models,
the rule a worker uses to stop trying paid models after an out-of-credits
refusal. Give it a saved provider catalog or worker fleet snapshot when the
provider has no public catalog.

availability asks the provider once per named model and shows the stored
boundary (relative and local time) plus its basis: retry-after,
x-ratelimit-reset, or unknown. Free-tier allowances are undocumented upstream,
so unknown is a legitimate answer and no duration is invented. Use --via
github to run the adopter's workflow with its masked Actions secrets; the
direct path reads a local key such as ~/.config/opencode/go-key.
"""
VIA_HELP = (
    "direct: use this machine's claim store connection (default); github: run the "
    "repository's installed workflow and wait for its result (no store connection needed here)"
)
BILLING_OPTION: dict[str, Any] = {
    "nargs": "?",
    "const": "",
    "metavar": "CATALOG",
    "help": "group by paid, free and unknown price (optional saved catalog file)",
}


def add_provider_audit_arguments(parser: argparse.ArgumentParser) -> None:
    """The flags for ``baste providers audit``."""
    parser.add_argument(
        "--apply", action="store_true", help="audit: turn every no-delivery provider off"
    )
    parser.add_argument(
        "--window",
        choices=("24h", "7d"),
        default="7d",
        help="audit: delivery window (default 7d)",
    )
    parser.add_argument("--min-runs", type=int, default=10, help="audit: minimum runs (default 10)")


def add_model_boost_arguments(parser: argparse.ArgumentParser) -> None:
    """The expiry flag for ``baste models boost``."""
    parser.add_argument(
        "--until",
        default="",
        help="boost: expiry (72h, 3d, an ISO date, or a timestamp; required to redline)",
    )


def add_model_arguments(parser: argparse.ArgumentParser) -> None:
    """The optional flags for ``baste models``."""
    parser.add_argument("--billing", **BILLING_OPTION)
    parser.add_argument(
        "--via",
        choices=("direct", "github"),
        default="direct",
        help="availability: local key file or the trusted workflow",
    )
    add_model_boost_arguments(parser)
