"""The three cheap checks an agent runs before trusting this console's first read.

Full ``baste doctor`` scans the whole factory. An agent at session start needs
a fast, local answer to one question: is this console itself trustworthy right
now? That is install provenance (is the code current and clean), the GitHub
credential (does a real authenticated call work), and the factory store (is a
configured store answerable, or is this a normal machine without one). Each is
one line, bounded, and none dispatches a workflow or scans history.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

from rotisserie.factory_console import provenance
from rotisserie.factory_console.github import GitHub, GitHubAuthError, GitHubError
from rotisserie.factory_console.service import install_provenance, sync
from rotisserie.factory_console.service.doctor_published import Finding

CREDENTIAL = "GitHub credential"
STORE = "factory store"
STORE_UNCONFIGURED = (
    "not configured here; normal for an operator laptop, because the trusted factory jobs "
    "hold the store"
)
Credential = Callable[[GitHub], str]
Store = Callable[[GitHub], str | None]


def probe_credential(github: GitHub) -> str:
    """One cheap authenticated call: the login name proves the credential works."""
    return github.whoami()


def probe_store(github: GitHub) -> str | None:
    """None when this machine has no store, else a reachable answer or an exception."""
    if not sync.store_configured():
        return None
    ledger, why = sync.load_ledger()
    if ledger is None:
        raise RuntimeError(why)
    # A real read proves both the connection and the schema, not just configuration.
    ledger.list_leases(github.repo)
    return "reachable"


@dataclass(frozen=True)
class Report:
    findings: tuple[Finding, ...]
    trusted: bool

    def to_dict(self) -> dict[str, object]:
        return {"trusted": self.trusted, "findings": [item.to_dict() for item in self.findings]}


def _credential(github: GitHub, probe: Credential) -> Finding:
    try:
        login = probe(github)
    except GitHubAuthError as exc:
        return Finding(CREDENTIAL, "fail", str(exc), "gh auth login")
    except (GitHubError, OSError) as exc:
        return Finding(CREDENTIAL, "fail", f"could not verify it: {exc}", "gh auth status")
    if not login:
        return Finding(CREDENTIAL, "fail", "it returned no login", "gh auth login")
    return Finding(CREDENTIAL, "ok", f"logged in as {login}")


def _store(github: GitHub, probe: Store) -> tuple[Finding, bool]:
    """The store line and whether it blocks trust (unconfigured does not)."""
    try:
        status = probe(github)
    except Exception as exc:  # noqa: BLE001 - any probe failure means it cannot be used
        return (
            Finding(STORE, "fail", f"configured but not answerable: {exc}", "baste store selftest"),
            True,
        )
    if status is None:
        return Finding(STORE, "warn", STORE_UNCONFIGURED), False
    return Finding(STORE, "ok", f"configured and answerable ({status})"), False


def run(
    github: GitHub,
    *,
    now: datetime,
    git: install_provenance.Git | None = None,
    credential: Credential | None = None,
    store: Store | None = None,
) -> Report:
    """Run the three preflight checks, with injectable probes for deterministic tests."""
    source = install_provenance.check(provenance.load(), now, git=git, strict=True)
    auth = _credential(github, credential or probe_credential)
    stored, store_blocks = _store(github, store or probe_store)
    trusted = source.status == "ok" and auth.status == "ok" and not store_blocks
    return Report(findings=(source, auth, stored), trusted=trusted)


def next_step(report: Report) -> str:
    """The single actionable hint for the first check that blocks trust."""
    for item in report.findings:
        if item.status != "ok" and item.hint:
            return item.hint
    return "baste doctor shows the full factory health"
