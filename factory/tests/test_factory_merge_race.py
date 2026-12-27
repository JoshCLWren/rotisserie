"""First-ready ordering and exact-head/nonblocking candidate preparation."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import factory_merge_authority
import factory_merge_race as race
import factory_review_terminal
import yaml

MAIN = "a" * 40
OLD = race.Candidate(22, "b" * 40, ("factory:ready",))
NEW = race.Candidate(25, "c" * 40, ("factory:ready",))
REPAIR = race.Candidate(57, "d" * 40, ("factory:ready", "main-breakage"))
T0 = "2026-12-27T12:00:00Z"
T1 = "2026-12-27T12:30:00Z"
T2 = "2026-12-27T12:45:00Z"


def view(candidate: race.Candidate) -> dict:
    return {
        "state": "OPEN",
        "isDraft": False,
        "headRefOid": candidate.head,
        "baseRefName": "main",
        "mergeable": "MERGEABLE",
        "createdAt": T0 if candidate == OLD else T1,
        "labels": [{"name": label} for label in candidate.labels],
        "isCrossRepository": False,
    }


def gate(candidate: race.Candidate, at: str = T0) -> dict:
    return {
        "authorized": True,
        "decision": "pass",
        "head": candidate.head,
        "approval_state": {"submitted_at": at},
    }


def check(state: str = "SUCCESS", at: str = T1) -> dict:
    return {"name": "CI Summary", "state": state, "completedAt": at}


class TestRace(unittest.TestCase):
    def test_first_ready_beats_oldest_and_oldest_breaks_tie(self) -> None:
        older = race.Ready(OLD, race.stamp(T2), race.stamp(T0))
        newer = race.Ready(NEW, race.stamp(T1), race.stamp(T1))
        self.assertEqual(race.ordered([older, newer]), [NEW, OLD])
        older = race.Ready(OLD, race.stamp(T1), race.stamp(T0))
        self.assertEqual(race.ordered([newer, older]), [OLD, NEW])

    def test_pending_old_candidate_does_not_block_a_new_ready_one(self) -> None:
        with (
            patch.object(
                race, "read_json", side_effect=[view(OLD), [check("PENDING")], view(NEW), [check()]]
            ),
            patch.object(race, "head_contains_main", return_value=True),
            patch.object(race, "authorize", return_value=gate(NEW)) as auth,
        ):
            result = race.plan("owner/repo", MAIN, "green", [OLD, NEW])
        self.assertEqual([row["pr"] for row in result["direct"]], [NEW.pr])
        auth.assert_called_once_with(NEW.pr, NEW.head)

    def test_real_authorize_ready_public_contract_feeds_direct_and_sync(self) -> None:
        """Exercise the actual controller's public projection before ranking."""
        context = SimpleNamespace(factory_merge_authority=factory_merge_authority)
        candidates = [OLD, NEW, REPAIR]

        def authority(_context, pr, expected_head, **_kwargs):
            candidate = next(item for item in candidates if item.pr == pr)
            assert candidate.head == expected_head
            return {
                **gate(candidate, T2 if candidate == OLD else T0),
                "formal_approval": True,
                "approval_state": {
                    "approved": True,
                    "submitted_at": T2 if candidate == OLD else T0,
                    "reviewed_sha": "f" * 40,
                    "merge_sha": expected_head,
                },
                "mechanical": {"decision": "pass"},
            }

        def public_gate(pr, head):
            return factory_review_terminal.authorize_ready(context, pr, head, demote=False)

        with (
            patch.object(factory_merge_authority, "evaluate", side_effect=authority),
            patch.object(race, "authorize", side_effect=public_gate),
            patch.object(race, "head_contains_main", side_effect=[True, True, False]),
            patch.object(
                race,
                "read_json",
                side_effect=[view(OLD), [check()], view(NEW), [check()], view(REPAIR), [check()]],
            ),
        ):
            result = race.plan("owner/repo", MAIN, "green", candidates)

        self.assertEqual([row["pr"] for row in result["direct"]], [NEW.pr, OLD.pr])
        self.assertEqual([row["pr"] for row in result["sync"]], [REPAIR.pr])

    def test_readiness_includes_the_latest_approval(self) -> None:
        with (
            patch.object(race, "read_json", side_effect=[view(NEW), [check(at=T1)]]),
            patch.object(race, "head_contains_main", return_value=True),
            patch.object(race, "authorize", return_value=gate(NEW, T2)),
        ):
            result, action = race.eligible("owner/repo", NEW, MAIN, "green")
        self.assertEqual(action, "direct")
        self.assertIsNotNone(result)
        assert result
        self.assertEqual(result.ready_at, race.stamp(T2))

    def test_mechanical_rejection_never_enters_the_race(self) -> None:
        for reason in (
            "no independent approval",
            "required checks failed",
            "migration slot held",
            "dependency open",
        ):
            with (
                patch.object(race, "read_json", side_effect=[view(NEW), [check()]]),
                patch.object(race, "head_contains_main", return_value=True),
                patch.object(
                    race,
                    "authorize",
                    return_value={**gate(NEW), "decision": "deny", "reason": reason},
                ),
            ):
                self.assertEqual(race.eligible("owner/repo", NEW, MAIN, "green"), (None, "wait"))

    def test_stale_ready_heads_are_synced_not_merged_even_for_red_repair(self) -> None:
        for candidate, state in ((OLD, "green"), (REPAIR, "red")):
            with (
                patch.object(race, "read_json", side_effect=[view(candidate), [check()]]),
                patch.object(race, "head_contains_main", return_value=False),
                patch.object(race, "authorize", return_value=gate(candidate)),
            ):
                result = race.plan("owner/repo", MAIN, state, [candidate])
            self.assertEqual(result["direct"], [])
            self.assertEqual([row["head"] for row in result["sync"]], [candidate.head])

    def test_red_main_only_admits_current_repair_with_product_evidence(self) -> None:
        with patch.object(race, "read_json") as fetch:
            self.assertEqual(race.eligible("owner/repo", OLD, MAIN, "red"), (None, "wait"))
        fetch.assert_not_called()
        for product_state, expected in (
            ("pending", "wait"),
            ("unverified", "verify"),
            ("green", "direct"),
        ):
            with (
                patch.object(race, "read_json", side_effect=[view(REPAIR), [check()]]),
                patch.object(race, "head_contains_main", return_value=True),
                patch.object(race, "authorize", return_value=gate(REPAIR)),
                patch.object(
                    race.health,
                    "evaluate",
                    return_value={
                        "state": product_state,
                        "runs": [{"conclusion": "success"}],
                    },
                ),
                patch.object(race, "repaired_main_jobs", return_value=True),
            ):
                _, action = race.eligible("owner/repo", REPAIR, MAIN, "red")
            self.assertEqual(action, expected)

    def test_red_product_success_with_skipped_failing_job_is_not_enough(self) -> None:
        failed = {
            "id": 4,
            "name": "Rendered UI Audit",
            "status": "completed",
            "conclusion": "failure",
        }
        baseline = {
            "state": "red",
            "runs": [{"workflow": "ci.yml", "id": 11, "conclusion": "failure"}],
        }
        candidate = {
            "state": "green",
            "runs": [{"workflow": "ci.yml", "id": 12, "conclusion": "success"}],
        }
        for conclusion, expected in (("skipped", False), ("success", True)):
            with (
                patch.object(race.health, "evaluate", return_value=baseline),
                patch.object(
                    race.health,
                    "failed_jobs_page",
                    side_effect=[
                        {"total_count": 1, "jobs": [failed]},
                        {"total_count": 1, "jobs": [{**failed, "conclusion": conclusion}]},
                    ],
                ),
            ):
                self.assertEqual(race.repaired_main_jobs("owner/repo", MAIN, candidate), expected)

    def test_changed_main_never_prepares_a_stale_snapshot(self) -> None:
        with (
            patch.object(race.health, "evaluate", return_value={"sha": "e" * 40, "state": "green"}),
            patch.object(race, "eligible") as eligibility,
        ):
            result = race.prepare("owner/repo", OLD, MAIN, "green", "sync")
        self.assertEqual(result["action"], "wait")
        eligibility.assert_not_called()


class TestRaceWorkflow(unittest.TestCase):
    def run_race(self, claim_current: bool) -> str:
        workflow = (
            Path(__file__).resolve().parents[2] / ".github/workflows/factory-ready-merge-drain.yml"
        )
        steps = yaml.safe_load(workflow.read_text())["jobs"]["merge-ready"]["steps"]
        run = next(
            step["run"]
            for step in steps
            if step.get("name") == "Drain exact-head ready factory PRs"
        )
        start = run.index("batch_script=")
        end = run.index("# Eligibility first", start)
        controls = """
set -Eeuo pipefail
main_health=health
ready_prs=("22"$'\t'"$OLD_HEAD"$'\t'"factory:ready" "25"$'\t'"$NEW_HEAD"$'\t'"factory:ready")
merge_method=squash
python3() {
  case "$1 $2" in
    *factory_merge_race.py*) printf '%s' "$RACE_PLAN";;
    'health gate') printf '{"allow":true,"main":{"sha":"%s","state":"green"}}' "$MAIN";;
    'health release') printf 'released\n';;
    *factory_merge_guard.py*) printf '{"contains":true}\n';;
    *factory_merge_batch.py*) printf '{"allow":%s}\n' "$CLAIM_CURRENT";;
    *) return 1;;
  esac
}
check_ready_candidate() { [[ "$1" == 25 && "$2" == "$NEW_HEAD" ]]; }
factory_prepare_merge_message() { :; }
factory_reconcile_auto_merge() { :; }
recheck_holds_before_merge() { :; }
attempt_exact_head_merge() { printf 'merged %s %s %s\n' "$1" "$2" "$3"; }
finish_merge() { printf 'finished %s\n' "$1"; }
"""
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "factory-main-health.json").write_text(
                json.dumps({"main": {"sha": MAIN}}),
                encoding="utf-8",
            )
            env = {
                **os.environ,
                "CURRENT_HEAD_RACE": "true",
                "MAIN_STATE": "green",
                "GITHUB_REPOSITORY": "owner/repo",
                "RUNNER_TEMP": tmp,
                "MAIN": MAIN,
                "OLD_HEAD": OLD.head,
                "NEW_HEAD": NEW.head,
                "CLAIM_CURRENT": json.dumps(claim_current),
                "RACE_PLAN": json.dumps(
                    {
                        "direct": [{"pr": NEW.pr, "head": NEW.head, "labels": list(NEW.labels)}],
                        "verify": [],
                        "sync": [],
                    }
                ),
            }
            result = subprocess.run(
                ["bash", "-c", controls + run[start:end]],
                env=env,
                text=True,
                capture_output=True,
                check=False,
            )
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def test_only_first_winner_lands(self) -> None:
        self.assertIn(f"merged {NEW.pr} {NEW.head} squash", self.run_race(True))

    def test_moved_main_releases_claim_and_refuses_even_a_green_winner(self) -> None:
        report = self.run_race(False)
        self.assertIn("released", report)
        self.assertNotIn("merged ", report)


if __name__ == "__main__":
    unittest.main()
