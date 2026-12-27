"""Outside approvals retain known source identities in native review receipts."""

from __future__ import annotations

from dataclasses import dataclass
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

import factory_formal_post as formal
import factory_merge_independence as independence
import factory_review_history as history
import factory_serial_review as serial

HEAD = "a" * 40
REPO = "acme/widgets"
PR = 42
MODEL = "opencode-go/iceman-contributor-free"
URL = f"https://github.com/{REPO}/pull/{PR}#issuecomment-123"


@dataclass(frozen=True)
class Gate:
    eligible: bool = False
    status: str = "not-approved"


def authorized(model: str, url: str = URL):
    outside = SimpleNamespace(authorization=lambda *_a, **_k: {"approved": True, "model": model, "url": url})
    allowed, receipt, gate = serial.board_approval(
        outside, REPO, PR, HEAD, lambda _: None, False, set(), Gate(), {}
    )
    assert allowed and gate.eligible
    return receipt


def publisher():
    result = Mock(return_value={"id": 1})
    ctl = SimpleNamespace(
        REPO=REPO, repo_fetch=None, pr_json=lambda _: {"author": {"login": "acme"}, "headRefOid": HEAD},
        json_object=lambda value: value, gh_json=result,
        factory_approval=SimpleNamespace(formal_pr_approval=lambda *_a: None),
    )
    return ctl, result


class TestNativeModelReceipt(TestCase):
    def test_source_model_survives_native_publication_and_pr_level_read(self):
        ctl, posted = publisher()
        with patch.dict("os.environ", {"FACTORY_REVIEWER_TOKEN": "fake", "FACTORY_FORMAL_REVIEWER": "oven"}):
            self.assertTrue(formal.submit(ctl, PR, HEAD, authorized(MODEL)))
            payload = posted.call_args.kwargs["input_json"]
            self.assertEqual(payload["commit_id"], HEAD)
            self.assertIn(f"Source review: {URL}\nModel: {MODEL}\nVerdict: approve", payload["body"])
            row = {**payload, "state": "APPROVED", "user": {"login": "oven"}, "id": 1,
                   "submitted_at": "2026-12-27T00:00:00Z"}

            def fetch(path):
                if path == f"pulls/{PR}":
                    return {"user": {"login": "acme"}}
                if path == f"commits/{HEAD}":
                    return {"commit": {"message": f"Repair\n\nModel: {MODEL}"}}
                return [row] if path.endswith("page=1") else []

            approved = history.formal_pr_approval(REPO, PR, fetch, contributor_models=["different-model"])
            assert approved is not None
            self.assertTrue(approved["approved"])
            self.assertEqual(approved["model"], "iceman-contributor-free")
            self.assertEqual(approved["provider"], "opencode-go")
            self.assertIsNone(history.formal_pr_approval(REPO, PR, fetch, contributor_models=[MODEL]))
            self.assertTrue(independence.approved_by_author_model(
                SimpleNamespace(repo_fetch=fetch), PR, approved, []
            ))
            self.assertFalse(independence.approved_by_author_model(
                SimpleNamespace(repo_fetch=lambda _: {"commit": {"message": "Fix\n\nModel: gpt-6-luna"}}),
                PR, approved, [],
            ))

    def test_unknown_or_untyped_approvers_remain_unknown(self):
        for evidence in [authorized(""), authorized("unknown"), authorized("unknown-model"), authorized("tool (model unavailable)"), {"worker-1"}, {MODEL}]:
            with self.subTest(evidence=evidence):
                ctl, posted = publisher()
                with patch.dict("os.environ", {"FACTORY_REVIEWER_TOKEN": "fake", "FACTORY_FORMAL_REVIEWER": "oven"}):
                    self.assertTrue(formal.submit(ctl, PR, HEAD, evidence))
                body = posted.call_args.kwargs["input_json"]["body"]
                self.assertNotIn("\nModel:", body)
                self.assertTrue(body.endswith("Verdict: approve"))

    def test_unrelated_source_url_not_linked_and_existing_native_not_reposted(self):
        ctl, posted = publisher()
        ctl.formal_head_approval = Mock(return_value=True)
        receipt = authorized(MODEL, "https://github.com/acme/widgets/pull/1#issuecomment-123")
        self.assertEqual(receipt.receipt_lines(REPO, PR), [f"Model: {MODEL}"])
        self.assertTrue(formal.ensure(ctl, PR, HEAD, receipt))
        posted.assert_not_called()
