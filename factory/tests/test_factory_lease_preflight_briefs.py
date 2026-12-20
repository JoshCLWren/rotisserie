"""Every review and merge brief demands a lease verdict before it acts.

The in-repo briefs are the independent review mission, the local heartbeat
that may merge, and the outside-agent dispatch task. Coordinator lane briefs
(``acp-dispatch --lane review|merge``) are composed outside this repository;
they must invoke the same factory command, ``baste leases <target> --via
github --verdict``, and carry its one verdict line. Empty owner labels are not
proof of no lease (issue #709).
"""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

BRIEFS = {
    "review-mission": ROOT / "factory" / ".github" / "scripts" / "factory-review-mission.sh",
    "merge-heartbeat": (
        ROOT / "factory" / "scripts" / "opencode-factory-heartbeat" / "05-prompt.sh"
    ),
    "outside-agent-dispatch": (
        ROOT / "src" / "rotisserie" / "factory_console" / "service" / "assign_task.py"
    ),
}

REQUIRED = (
    "baste leases",
    "--via github --verdict",
    "LEASE_VERDICT=",
    "NOT proof",
)


def test_every_review_and_merge_brief_requires_a_lease_verdict() -> None:
    for kind, path in BRIEFS.items():
        text = path.read_text(encoding="utf-8")
        for marker in REQUIRED:
            assert marker in text, (kind, marker)


def test_a_merge_brief_routes_an_unavailable_verdict_to_the_canonical_drain() -> None:
    text = BRIEFS["merge-heartbeat"].read_text(encoding="utf-8")
    assert "unavailable-with-evidence" in text
    assert "canonical ready-merge drain" in text


def test_a_review_brief_never_approves_on_an_unavailable_verdict() -> None:
    text = BRIEFS["review-mission"].read_text(encoding="utf-8")
    assert "unavailable-with-evidence" in text
    assert "do not approve" in text
