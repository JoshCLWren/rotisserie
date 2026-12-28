"""Board reconciliation consumes verified outside approvals, not URL guesses."""
from dataclasses import dataclass
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

import factory_formal_post as formal_post
import factory_outside_approval as outside
import factory_serial_review as serial

PR = 42
HEAD, OLD, REPAIRED = "a" * 40, "b" * 40, "c" * 40
REPO = "acme/widgets"
OLDER, NEWER = "2026-12-26T20:00:00Z", "2026-12-26T21:00:00Z"
DIFF = "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-old\n+new\n"


@dataclass
class Gate:
    eligible: bool = False
    status: str = "not-approved"


def verdict(head=HEAD, stamp=NEWER, *, extras=""):
    return {
        "id": 99, "user": {"login": "acme", "type": "User"},
        "author_association": "OWNER", "created_at": stamp, "updated_at": stamp,
        "html_url": f"https://github.com/{REPO}/pull/{PR}#issuecomment-99",
        "body": f"Reviewed {head}\n{extras}\nModel: gpt-6-luna\nVerdict: approve",
    }


def reject(head=OLD):
    return {
        "id": 10, "user": {"login": "RotisserieOven", "type": "User"},
        "author_association": "COLLABORATOR", "submitted_at": OLDER,
        "state": "CHANGES_REQUESTED", "commit_id": head, "body": "Fix bug",
    }


def fetcher(approval, rejection=None, model="gpt-6.2-sol"):
    rows = {
        f"pulls/{PR}": {"state": "open", "draft": False, "head": {"sha": HEAD},
                        "base": {"ref": "main"}, "commits": 1,
                        "user": {"login": "acme"}},
        f"pulls/{PR}/reviews": ([rejection] if rejection else [])
        + ([approval] if "submitted_at" in approval else []),
        f"issues/{PR}/comments": [] if "submitted_at" in approval else [approval],
        f"pulls/{PR}/commits": [{"sha": HEAD, "commit": {"message": f"Fix\nModel: {model}"}}],
        f"commits/{HEAD}": {"sha": HEAD, "parents": [{"sha": OLD}],
                            "commit": {"message": f"Fix\nModel: {model}"}},
    }

    def read(path):
        return [] if "page=" in path and not path.endswith("page=1") else rows.get(path.split("?")[0])

    return read


def accepted(approval, rejection=None, model="gpt-6.2-sol", diff=DIFF):
    read = fetcher(approval, rejection, model)
    standing = ({"approved": False, "reviewed_sha": rejection["commit_id"],
                 "submitted_at": OLDER, "review_id": 10} if rejection else {})
    with patch.object(outside, "_diff", return_value=lambda _: diff), patch.object(
        outside, "record", return_value=True
    ):
        # Exercise actual outside.authorization; only the remote reads/store are fake.
        return serial.board_approval(outside, REPO, PR, HEAD, read, False, set(), Gate(), standing)[0]


class TestBoardApprovalReceipts(TestCase):
    def test_current_independent_approval_comment_after_previous_rejection(self):
        self.assertTrue(accepted(verdict(), reject()))

    def test_stale_earlier_equal_edited_self_and_same_head_remain_blocked(self):
        for row, rejection, model in [
            (verdict(stamp=OLDER), reject(), "gpt-6.2-sol"),
            (verdict(stamp="2026-12-26T19:00:00Z"), reject(), "gpt-6.2-sol"),
            (verdict(head=OLD), reject(), "gpt-6.2-sol"),
            ({**verdict(), "updated_at": "2026-12-26T22:00:00Z"}, reject(), "gpt-6.2-sol"),
            ({**verdict(), "performed_via_github_app": {"slug": "untrusted-worker"}}, reject(), "gpt-6.2-sol"),
            (verdict(), reject(), "gpt-6-luna"),
            (verdict(), reject(HEAD), "gpt-6.2-sol"),
        ]:
            with self.subTest(row=row, rejection=rejection, model=model):
                self.assertFalse(accepted(row, rejection, model))

    def test_validated_clean_maintenance_carry_without_standing_rejection(self):
        identity = outside.patch_identity(DIFF)
        self.assertIsNotNone(identity)
        assert identity is not None
        row = verdict(head=OLD, extras=outside.patch_lines(identity))
        self.assertTrue(accepted(row))
        self.assertFalse(accepted(row, reject()))


    def test_standing_approval_never_lifts_a_rejection(self):
        row = verdict(head=REPAIRED)
        self.assertTrue(accepted(row))
        self.assertFalse(accepted(row, reject()))

    def test_carried_approval_after_rejection_on_third_revision(self):
        identity = outside.patch_identity(DIFF)
        assert identity is not None
        row = verdict(head=REPAIRED, extras=outside.patch_lines(identity))
        self.assertTrue(accepted(row, reject()))
        review = {
            **row,
            "id": 100,
            "state": "COMMENTED",
            "commit_id": REPAIRED,
            "submitted_at": NEWER,
            "html_url": f"https://github.com/{REPO}/pull/{PR}#pullrequestreview-100",
        }
        self.assertTrue(accepted(review, reject()))

        for candidate, rejection, model, diff in [
            (verdict(head=REPAIRED, stamp=OLDER, extras=outside.patch_lines(identity)), reject(), "gpt-6.2-sol", DIFF),
            ({**review, "submitted_at": OLDER}, reject(), "gpt-6.2-sol", DIFF),
            ({**row, "created_at": ""}, reject(), "gpt-6.2-sol", DIFF),
            ({**row, "updated_at": "2026-12-26T22:00:00Z"}, reject(), "gpt-6.2-sol", DIFF),
            ({**row, "performed_via_github_app": {"slug": "untrusted-worker"}}, reject(), "gpt-6.2-sol", DIFF),
            (row, reject(), "gpt-6-luna", DIFF),
            (row, reject(), "gpt-6.2-sol", DIFF.replace("+new", "+changed")),
            (row, reject(HEAD), "gpt-6.2-sol", DIFF),
            (row, reject(REPAIRED), "gpt-6.2-sol", DIFF),
            ({**review, "commit_id": OLD}, reject(), "gpt-6.2-sol", DIFF),
        ]:
            with self.subTest(candidate=candidate, rejection=rejection, model=model, diff=diff):
                self.assertFalse(accepted(candidate, rejection, model, diff))


class TestDismissedApprovalRecovery(TestCase):
    """Use real outside authorization and native-history selection around a fake REST API."""

    DISMISSED_AT = "2026-12-26T20:30:00Z"

    def event(self, **updates):
        return {
            "id": 1001, "event": "review_dismissed",
            "actor": {"login": "acme", "type": "User"},
            "created_at": self.DISMISSED_AT,
            "dismissed_review": {"review_id": 10, "state": "approved"},
            **updates,
        }

    def reconcile(self, events, *, review="DISMISSED", source=None, model="gpt-6.2-sol", extra=()):
        source = verdict() if source is None else source
        native = {**reject(HEAD), "state": review}
        base = fetcher(source, native, model)
        calls = []

        def fetch(path):
            if path.startswith(f"issues/{PR}/events?"):
                calls.append(path)
                return events
            result = base(path)
            if path.startswith(f"pulls/{PR}/reviews?") and path.endswith("page=1"):
                return [*extra, *result]
            return result

        with patch.object(outside, "_diff", return_value=lambda _: DIFF), patch.object(
            outside, "record", return_value=True
        ):
            allowed, _, _ = serial.board_approval(
                outside, REPO, PR, HEAD, fetch, False, set(), Gate(), None
            )
        return allowed, calls

    def test_later_independent_verdict_can_replace_owner_dismissed_approval(self):
        allowed, calls = self.reconcile([self.event()])
        self.assertTrue(allowed)
        self.assertEqual(calls, [f"issues/{PR}/events?per_page=100&page=1"])

    def test_missing_ambiguous_or_untrusted_event_never_reopens_same_head(self):
        for events in [
            None, [], [self.event(), self.event(id=1002)], [self.event(event="commented")],
            [self.event(dismissed_review={"review_id": 11, "state": "approved"})],
            [self.event(dismissed_review={"review_id": 10, "state": "changes_requested"})],
            [self.event(dismissed_review={"review_id": 10})],
            [self.event(actor={"login": "other", "type": "User"})],
            [self.event(actor={"login": "acme", "type": "Bot"})],
            [self.event(performed_via_github_app={"slug": "worker"})],
            [self.event(created_at="2026-12-26T19:30:00Z")],
            [self.event(created_at="not-a-time")],
        ]:
            with self.subTest(events=events):
                self.assertFalse(self.reconcile(events)[0])

    def test_replacement_must_be_newer_independent_current_head_and_not_rejected(self):
        for src in [verdict(stamp=self.DISMISSED_AT), verdict(stamp=OLDER),
                    verdict(head=OLD), {**verdict(), "updated_at": NEWER + "edited"}]:
            with self.subTest(src=src):
                self.assertFalse(self.reconcile([self.event()], source=src)[0])
        self.assertFalse(self.reconcile([self.event()], model="gpt-6-luna")[0])
        prior_reject = {**reject(HEAD), "id": 5, "submitted_at": "2026-12-26T19:00:00Z"}
        self.assertFalse(self.reconcile([self.event()], extra=[prior_reject])[0])
        note = {**prior_reject, "state": "COMMENTED", "body": "Model: reviewer\nVerdict: repair"}
        self.assertFalse(self.reconcile([self.event()], extra=[note])[0])

    def test_real_rejection_and_normal_approval_do_not_read_dismissal_events(self):
        self.assertEqual(self.reconcile([self.event()], review="CHANGES_REQUESTED"), (False, []))
        self.assertEqual(self.reconcile([], review="COMMENTED"), (True, []))

    def test_formal_submit_rechecks_scope_and_live_native_veto_before_post(self):
        recovery = formal_post.BoardApprovers("gpt-6-luna", "", (REPO, PR, HEAD, 10))
        veto = {"reviewed_sha": HEAD, "review_id": 10, "approved": False,
                "native_review_state": "DISMISSED"}
        for state, expected in [
            (veto, True), (None, False), ({**veto, "review_id": 11}, False),
            ({**veto, "native_review_state": "CHANGES_REQUESTED"}, False),
            ({**veto, "reviewed_sha": OLD}, False),
        ]:
            calls = []
            ctl = SimpleNamespace(
                REPO=REPO, repo_fetch=None, json_object=lambda value: value,
                pr_json=lambda _: {"author": {"login": "acme"}, "headRefOid": HEAD},
                factory_approval=SimpleNamespace(formal_pr_approval=lambda *_: state),
                gh_json=lambda *_, **kw: calls.append(kw["input_json"]) or {"id": 101},
            )
            with self.subTest(state=state), patch.dict("os.environ", {"FACTORY_REVIEWER_TOKEN": "test"}):
                self.assertEqual(formal_post.submit(ctl, PR, HEAD, recovery), expected)
                self.assertEqual([c["event"] for c in calls], ["APPROVE"] if expected else [])
