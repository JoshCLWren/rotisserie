"""Canonical owned reconciliation with fixture-only GitHub/store adapters."""
from __future__ import annotations

import importlib
import json
import os
import re
import subprocess
import sys
import unittest
import uuid
from types import SimpleNamespace
from unittest.mock import Mock, patch

import factory_formal_post as formal
import factory_reconcile_operation as op
from factory_state_ledger_core import _target_key
from tests.ci_reconciliation_support import load_review_controller

REPO = "JoshCLWren/rotisserie"
PR, ISSUE = 976, 682
HEAD = "a" * 40
OTHER = "b" * 40


class Ledger:
    def __init__(self):
        self.rows = {}
        self.releases = []
        self.acquire = []
        self.unavailable = False

    def enabled(self):
        return not self.unavailable

    def target_lease(self, repo, number):
        return self.rows.get((repo, number))

    def acquire_operation_lease(self, repo, operation, number, ttl):
        self.acquire.append((repo, number))
        key = repo, number
        if key in self.rows:
            return None
        token = str(uuid.uuid4())
        self.rows[key] = {"key": _target_key(repo, number), "claim_id": token,
                          "operation": operation, "worker": "", "active": True,
                          "targets": [number], "remaining_seconds": ttl}
        return token

    def release_operation_lease(self, repo, number, token, reason):
        self.releases.append((repo, number, token))
        key = repo, number
        if self.rows.get(key, {}).get("claim_id") == token:
            del self.rows[key]
        return True


class Candidate(unittest.TestCase):
    def setUp(self):
        self.ledger = Ledger()
        self.p = {"state": "OPEN", "headRefOid": HEAD, "headRefName": "fix/self",
                  "labels": ["factory", "factory:review", "factory:unowned"],
                  "body": "Part of #682", "author": {"login": "JoshCLWren"}}
        self.issue = {"labels": ["factory", "factory:unowned"], "body": ""}
        self.posts = []
        self.after_post = lambda: None
        self.passed = {"decision": "pass", "reason": "fixture green exact head"}
        self.model_gate = SimpleNamespace(eligible=True, cleared_agents={"dot"}, status="review", reason="")
        def fake_run(command, **kwargs):
            self.posts.append(command)
            if command[1:4] == ["api", "--method", "POST"]:
                self.after_post()
                return subprocess.CompletedProcess(command, 0, '{"id":1}', "")
            return subprocess.CompletedProcess(command, 0, "", "")
        def gh_retry(_, call, **kwargs):
            return call()
        self.env = {
            "REPO": REPO, "importlib": importlib,
            "os": os, "sys": sys, "re": re, "json": json, "subprocess": SimpleNamespace(
                run=fake_run, CompletedProcess=subprocess.CompletedProcess,
                TimeoutExpired=subprocess.TimeoutExpired),
            "_operation": op, "factory_formal_post": formal, "SimpleNamespace": SimpleNamespace,
            "_COMMENT_SCOPE": [], "_COMMENT_RECORDS": {}, "GH_TIMEOUT_SECONDS": 120,
            "_READ_ONLY_COMMANDS": {("pr","view"),("issue","view")}, "_READ_ONLY_FLAGS": set(),
            "HEAD_RE": re.compile(r"[0-9a-f]{40}"), "OWNER_RE": re.compile(r"^factory:(?:unowned|local|[1-9][0-9]*)$"),
            "STAGE_LABELS": {"factory:review","factory:ci","factory:ready","factory:changes-requested"},
            "factory_crash": SimpleNamespace(gh_with_retry=gh_retry),
            "factory_approval": SimpleNamespace(formal_pr_approval=lambda *_: None),
            "formal_head_approval": lambda *_: any(c[1:4] == ["api","--method","POST"] for c in self.posts),
            "pr_json": lambda _: self.p, "target_json": lambda n: self.p if n == PR else self.issue,
            "linked_issue_mode_for_pr": lambda n,b,body=None: (ISSUE if "Part of #682" in self.p["body"] else 683, True),
            "linked_issue_for_pr": lambda n,b: ISSUE,
            "required_checks_gate": Mock(return_value=self.passed), "FULL_RUN_OWED_REASONS": set(),
            "producer_worker_from_pr": lambda **_: "producer",
            "review_comment_bodies": lambda _: [], "model_comment_bodies": lambda _: [],
            "_carry": SimpleNamespace(approval=lambda *_a,**_k: ({"dot"}, [])),
            "exact_head_provenance": lambda **_: ({"producer"}, True),
            "review_eligibility": lambda *_a,**_k: self.model_gate,
            "head_has_authorized_approval": lambda **_: True,
            "_serial": SimpleNamespace(board_approval=lambda *_: (True, {"dot"}, self.model_gate)),
            "_outside_approval": object(), "repo_fetch": lambda _: {},
            "mechanical_merge_gate": Mock(return_value=self.passed),
            "classify_ci_reconciliation": lambda **_: "ready",
            "eligibility": SimpleNamespace(is_manual_only=lambda _: False),
            "persist_repair_handoff": Mock(),
            "time": SimpleNamespace(sleep=lambda _: None),
        }
        self.addCleanup(patch.stopall)
        patch.dict(os.environ, {"GITHUB_REPOSITORY":REPO, "FACTORY_STATE_REQUIRED":"true",
                                "FACTORY_REVIEWER_TOKEN":"fixture-only"}, clear=True).start()
        module = load_review_controller()
        self.env.pop("eligibility")
        module.__dict__.update(self.env)
        self.env = module.__dict__
        patch.dict(sys.modules, {"factory_state_ledger":self.ledger}).start()

    def owned(self, head=HEAD, repo=REPO):
        return self.env["reconcile_ci_pr_under_operation"](PR, head, expected_repo=repo)

    def assert_no_writes(self):
        self.assertEqual(self.posts, [])

    def test_exact_operation_reaches_real_native_publisher_and_label_choke_point(self):
        self.assertEqual(self.owned()["status"], "ready")
        self.assertEqual(self.ledger.acquire, [(REPO, ISSUE),(REPO, PR)])
        self.assertEqual([c[3] for c in self.posts], ["POST", "PUT"])
        self.assertEqual([n for _,n,_ in self.ledger.releases], [PR,ISSUE])
        self.assertEqual(self.ledger.rows, {})

    def test_regular_dispatcher_still_blocks_foreign_claim_and_acquires_none(self):
        self.ledger.acquire_operation_lease(REPO,"foreign",PR,900)
        self.ledger.acquire.clear()
        self.assertEqual(self.env["reconcile_ci_pr"](PR)["status"],"owned")
        self.assertEqual(self.ledger.acquire,[])
        self.assert_no_writes()

    def test_regular_unowned_dispatcher_still_publishes_without_own_lease(self):
        self.assertEqual(self.env["reconcile_ci_pr"](PR)["status"],"ready")
        self.assertEqual(self.ledger.acquire,[])
        self.assertEqual([c[3] for c in self.posts],["POST","PUT"])

    def test_partial_acquisition_never_releases_other_owner(self):
        foreign=self.ledger.acquire_operation_lease(REPO,"foreign",PR,900)
        self.assertEqual(self.owned()["status"],"owned")
        self.assertEqual(self.ledger.rows[(REPO,PR)]["claim_id"],foreign)
        self.assertEqual([n for _,n,_ in self.ledger.releases],[ISSUE])
        self.assert_no_writes()

    def test_wrong_repo_head_or_unavailable_store_never_writes(self):
        with self.assertRaises(ValueError):
            self.owned(repo="JoshCLWren/comic-pile")
        self.assertEqual(self.owned(head=OTHER)["status"],"owned")
        self.ledger.unavailable=True
        self.assertEqual(self.owned()["status"],"owned")
        self.assert_no_writes()
        self.assertEqual(self.ledger.acquire, [])

    def test_expired_replaced_or_wrong_lease_metadata_before_native_publish(self):
        original=formal.ensure
        for changes in ({"remaining_seconds":3},{"claim_id":str(uuid.uuid4())},
                        {"worker":"77"},{"operation":"foreign"},
                        {"key":_target_key("other/repo",ISSUE)}, {"targets":[PR]}):
            with self.subTest(changes=changes):
                self.ledger.rows.clear()
                def change(*args,**kwargs):
                    self.ledger.rows[(REPO,ISSUE)].update(changes)
                    return original(*args,**kwargs)
                with patch.object(formal,"ensure",side_effect=change):
                    self.assertEqual(self.owned()["status"],"owned")
                self.assert_no_writes()

    def test_head_or_link_movement_before_native_publish(self):
        original=formal.ensure
        def change(*args,**kwargs):
            self.p["body"]="Part of #683"
            return original(*args,**kwargs)
        with patch.object(formal,"ensure",side_effect=change):
            self.assertEqual(self.owned()["status"],"owned")
        self.assert_no_writes()

    def test_foreign_replacement_after_native_post_blocks_label_and_preserves_foreign(self):
        foreign=str(uuid.uuid4())
        self.after_post=lambda: self.ledger.rows[(REPO,PR)].update(claim_id=foreign,operation="foreign")
        self.assertEqual(self.owned()["status"],"owned")
        self.assertEqual([c[3] for c in self.posts],["POST"])
        self.assertEqual(self.ledger.rows[(REPO,PR)]["claim_id"],foreign)
        self.assertNotIn((REPO,ISSUE),self.ledger.rows)

    def test_linked_issue_agent_label_stops_even_before_acquisition(self):
        self.issue["labels"].append("agent:dot-1")
        self.assertEqual(self.owned()["status"],"owned")
        self.assertEqual(self.ledger.acquire,[])
        self.assert_no_writes()

    def test_retry_checks_lease_again_before_second_actual_write(self):
        def retry(command, call, **kwargs):
            result=call()
            if command[1:4] == ["api","--method","PUT"]:
                self.ledger.rows[(REPO,PR)]["remaining_seconds"]=1
                return call()
            return result
        self.env["factory_crash"].gh_with_retry=retry
        self.assertEqual(self.owned()["status"],"owned")
        self.assertEqual([c[3] for c in self.posts],["POST","PUT"])

    def test_store_read_raises_before_publish(self):
        original=formal.ensure
        def change(*args,**kwargs):
            self.ledger.target_lease=Mock(side_effect=OSError("fake unavailable"))
            return original(*args,**kwargs)
        with patch.object(formal,"ensure",side_effect=change):
            self.assertEqual(self.owned()["status"],"owned")
        self.assert_no_writes()

    def test_head_change_before_publish(self):
        original=formal.ensure
        def change(*args,**kwargs):
            self.p["headRefOid"]=OTHER
            return original(*args,**kwargs)
        with patch.object(formal,"ensure",side_effect=change):
            self.assertEqual(self.owned()["status"],"owned")
        self.assert_no_writes()

    def test_deadline_prevents_next_actual_write(self):
        original=formal.ensure
        elapsed=[100.]
        def change(*args,**kwargs):
            elapsed[0]=701.
            return original(*args,**kwargs)
        with patch.object(op.time,"monotonic",side_effect=lambda: elapsed[0]), \
             patch.object(formal,"ensure",side_effect=change):
            self.assertEqual(self.owned()["status"],"owned")
        self.assert_no_writes()

    def test_canonical_owner_hold_or_manual_only_before_acquisition(self):
        for target in (self.p,self.issue):
            for kind in ("label","manual","claim"):
                hold_label="factory:claimed" if kind=="claim" else "factory:blocked"
                with self.subTest(target=target["body"],kind=kind):
                    self.posts.clear()
                    self.ledger.acquire.clear()
                    self.ledger.releases.clear()
                    old_body=target["body"]
                    if kind!="manual":
                        target["labels"].append(hold_label)
                    else:
                        target["body"] += "\n\n<!-- factory-execution:manual-only -->"
                    try:
                        self.assertEqual(self.owned()["status"],"owned")
                        self.assertEqual(self.ledger.acquire,[])
                        self.assert_no_writes()
                    finally:
                        if kind!="manual": target["labels"].remove(hold_label)
                        target["body"]=old_body

    def test_late_hold_or_manual_only_before_native_publish(self):
        original=formal.ensure
        for target in (self.p,self.issue):
            for kind in ("label","manual","claim"):
                hold_label="factory:claimed" if kind=="claim" else "factory:blocked"
                with self.subTest(target=target["body"],kind=kind):
                    self.posts.clear()
                    self.ledger.acquire.clear()
                    self.ledger.releases.clear()
                    old_body=target["body"]
                    def change(*args,**kwargs):
                        if kind!="manual":
                            target["labels"].append(hold_label)
                        else:
                            target["body"] += "\n\n<!-- factory-execution:manual-only -->"
                        return original(*args,**kwargs)
                    try:
                        with patch.object(formal,"ensure",side_effect=change):
                            self.assertEqual(self.owned()["status"],"owned")
                        self.assert_no_writes()
                        self.assertEqual(self.ledger.rows,{})
                        if kind!="manual": self.assertIn(hold_label,target["labels"])
                        else: self.assertIn("manual-only",target["body"])
                    finally:
                        if kind!="manual": target["labels"].remove(hold_label)
                        target["body"]=old_body

    def test_late_owner_hold_between_native_post_and_label_put(self):
        for target in (self.p,self.issue):
            for kind in ("label","manual","claim"):
                hold_label="factory:claimed" if kind=="claim" else "factory:blocked"
                with self.subTest(target=target["body"],kind=kind):
                    self.posts.clear()
                    old_body=target["body"]
                    def add_hold():
                        if kind!="manual":
                            target["labels"].append(hold_label)
                        else:
                            target["body"] += "\n\n<!-- factory-execution:manual-only -->"
                    self.after_post=add_hold
                    try:
                        self.assertEqual(self.owned()["status"],"owned")
                        self.assertEqual([c[3] for c in self.posts],["POST"])
                        if kind!="manual": self.assertIn(hold_label,target["labels"])
                        else: self.assertIn("manual-only",target["body"])
                        self.assertEqual(self.ledger.rows,{})
                    finally:
                        if kind!="manual": target["labels"].remove(hold_label)
                        target["body"]=old_body

    def test_late_hold_prevents_second_actual_write_attempt(self):
        for target in (self.p,self.issue):
            for hold_label in ("security-review","factory:claimed"):
                with self.subTest(target=target["body"],hold=hold_label):
                    self.posts.clear()
                    def retry(command,call,**kwargs):
                        result=call()
                        if command[1:4]==["api","--method","PUT"]:
                            target["labels"].append(hold_label)
                            return call()
                        return result
                    self.env["factory_crash"].gh_with_retry=retry
                    try:
                        self.assertEqual(self.owned()["status"],"owned")
                        self.assertEqual([c[3] for c in self.posts],["POST","PUT"])
                        self.assertIn(hold_label,target["labels"])
                        self.assertEqual(self.ledger.rows,{})
                    finally:
                        target["labels"].remove(hold_label)

    def test_release_failure_is_explicit(self):
        self.ledger.release_operation_lease=Mock(return_value=False)
        with self.assertRaisesRegex(op.Refused,"release not confirmed"):
            self.owned()
        self.assertEqual(self.ledger.release_operation_lease.call_count,2)
