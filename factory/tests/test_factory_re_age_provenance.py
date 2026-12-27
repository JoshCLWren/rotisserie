"""A prior re-age must not erase the actual conflict resolver's model."""

from copy import deepcopy
from dataclasses import dataclass
import json
import os
import re
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

import factory_outside_approval as outside
import factory_external_review as external
import factory_review_policy as policy
from factory_merge_authority import evaluate as authorize_merge
from factory_re_age_provenance import IncompleteHistory, predecessor_models, roster_candidates
from factory_review_history import formal_pr_approval, pr_source_review_state, review_state_snapshot
from factory_review_model_guard import self_review


REPO = "JoshCLWren/comic-pile"
OLD_SHA = "d9cbaccd1cc5f252792e671f11cd69c284c3c08b"
HEAD = "b6c3f6e86f8281c14da466cdfe0f7bbc78941689"
AUTHOR = "opencode-go/iceman-contributor-free"


@dataclass(frozen=True)
class Candidate:
    kind: str
    number: int
    stage: str
    head_author_models: frozenset[str] = frozenset()


def side(ref, sha=""):
    return {"ref": ref, "sha": sha, "repo": {"full_name": REPO}}


class TestReAgeProvenance(TestCase):
    def setUp(self):
        self.current = {
            "number": 8153, "state": "open", "merged": False, "draft": False,
            "head": side("factory/re-age-8081-" + OLD_SHA[:12], HEAD),
            "base": side("main"), "commits": 1, "user": {"login": "JoshCLWren"},
        }
        self.old = {
            "number": 8081, "state": "closed", "merged": False,
            "head": side("old", OLD_SHA), "base": side("main"), "commits": 2,
        }
        self.closure = {
            "body": "<!-- rotisserie-re-age-v1:to-8153 -->\nRe-aged as #8153",
            "user": {"login": "JoshCLWren", "type": "User"}, "author_association": "OWNER",
            "created_at": "2026-12-26T23:00:00Z", "updated_at": "2026-12-26T23:00:00Z",
        }
        self.source = {
            "id": 6518124993, "user": {"login": "JoshCLWren", "type": "User"},
            "author_association": "OWNER", "state": "COMMENTED",
            "commit_id": HEAD, "submitted_at": "2026-12-26T23:41:00Z",
            "body": f"Reviewed {HEAD}\nModel: {AUTHOR}\nVerdict: approve",
        }
        current_commit = {
            "sha": HEAD, "parents": [{"sha": "c" * 40}],
            "commit": {"message": "Squashed\n\nModel: claude-opus-5-5"},
        }
        self.rows = {
            "pulls/8153": self.current,
            "pulls/8153/reviews": [self.source],
            "issues/8153/comments": [],
            "pulls/8153/commits": [current_commit],
            f"commits/{HEAD}": current_commit,
            "pulls/8081": self.old,
            "issues/8081/comments": [self.closure],
            "pulls/8081/commits": [
                {"sha": "a" * 40, "commit": {"message": "original\n\nModel: claude-opus-5-5"}},
                {"sha": OLD_SHA, "parents": [{"sha": "a" * 40}, {"sha": "b" * 40}],
                 "commit": {"message": "Resolve conflicts\n\nModel: " + AUTHOR}},
            ],
        }

    def read(self, path):
        return self.rows.get(path.split("?")[0])

    def test_outside_evaluator_blocks_predecessor_conflict_resolver(self):
        with patch.object(outside.exclusion, "predecessor_models", return_value=()):
            prior = outside.evaluate(self.read, 8153, owner="JoshCLWren", repo=REPO)
        self.assertTrue(prior.approved)
        actual = outside.evaluate(self.read, 8153, owner="JoshCLWren", repo=REPO)
        self.assertFalse(actual.approved)
        self.assertIn(AUTHOR, actual.reason)
        self.source["body"] = f"Reviewed {HEAD}\nModel: gpt-6.2-terra\nVerdict: approve"
        self.assertTrue(outside.evaluate(self.read, 8153, owner="JoshCLWren", repo=REPO).approved)

    def test_bad_lineage_fails_closed(self):
        for bad in ("wrong head", "merged", "fork", "untrusted close", "edited close",
                    "wrong target", "incomplete commit count", "conflicting markers"):
            with self.subTest(bad=bad):
                rows = deepcopy(self.rows)
                old, closure = self.rows["pulls/8081"], self.rows["issues/8081/comments"][0]
                if bad == "wrong head":
                    old["head"]["sha"] = "e" * 40
                elif bad == "merged":
                    old["merged"] = True
                elif bad == "fork":
                    old["head"]["repo"]["full_name"] = "attacker/comic-pile"
                elif bad == "untrusted close":
                    closure["performed_via_github_app"] = {"slug": "untrusted-agent"}
                elif bad == "edited close":
                    closure["updated_at"] = "2026-12-26T23:10:00Z"
                elif bad == "wrong target":
                    closure["body"] = "<!-- rotisserie-re-age-v1:to-8888 -->"
                elif bad == "incomplete commit count":
                    old["commits"] = 3
                elif bad == "conflicting markers":
                    self.rows["issues/8081/comments"].append({
                        **closure, "body": "<!-- rotisserie-re-age-v1:to-8154 -->",
                    })
                with self.assertRaises(IncompleteHistory):
                    predecessor_models(self.read, 8153, self.current)
                actual = outside.evaluate(self.read, 8153, owner="JoshCLWren", repo=REPO)
                self.assertFalse(actual.approved)
                self.assertIn("history incomplete", actual.reason)
                self.rows = rows

    def test_body_link_on_ordinary_pr_cannot_trigger_reads(self):
        current = {
            **self.current,
            "body": "<!-- rotisserie-re-age-v1:from-8081:opened-invented:count-1 -->",
            "head": side("regular-pr", HEAD),
        }
        self.assertEqual((), predecessor_models(lambda path: self.fail(path), 8153, current))
        row = Candidate("pr", 8153, "factory:review")
        self.assertEqual([row], roster_candidates([row], [
            {"number": 8153, "headRefName": "regular-pr", "headRefOid": HEAD}
        ], lambda path: self.fail(path)))

    def native(self, model=None, *, mirror=False):
        body = f"Model: {model}\nVerdict: approve" if model else "approved"
        if mirror:
            body = (
                f"Independent factory review ({AUTHOR}) approved {HEAD} "
                "and the required checks pass.\n\nVerdict: approve"
            )
        row = {
            "id": 6518153535, "user": {"login": "RotisserieOven", "type": "User"},
            "author_association": "COLLABORATOR", "state": "APPROVED",
            "commit_id": HEAD, "submitted_at": "2026-12-26T23:45:00Z", "body": body,
        }
        self.rows["pulls/8153/reviews"] = [self.source, row]
        return row

    def test_native_state_and_projection_reject_known_predecessor(self):
        self.native(AUTHOR)
        state = formal_pr_approval(REPO, 8153, self.read)
        self.assertFalse(state["approved"])
        self.assertEqual("not_independent", state["status"])
        self.assertFalse(outside.evaluate(self.read, 8153, owner="JoshCLWren", repo=REPO).approved)
        projected = outside.native_promotion(REPO, 8153, self.read, later_veto=outside.change_request)
        self.assertFalse(projected["approved"])
        self.native("gpt-6.2-terra")
        self.assertTrue(formal_pr_approval(REPO, 8153, self.read)["approved"])

    def test_legacy_native_mirror_only_binds_exact_source(self):
        self.native(mirror=True)
        state = formal_pr_approval(REPO, 8153, self.read)
        self.assertEqual("not_independent", state["status"])
        self.assertFalse(state["approved"])
        self.assertIsNone(state["model"])  # Do not invent model attestation.
        self.source["submitted_at"] = "2026-12-26T23:46:00Z"
        state = formal_pr_approval(REPO, 8153, self.read)
        self.assertEqual("unproven_re_age_source", state["status"])
        self.assertFalse(state["approved"])
        self.native()
        self.assertTrue(formal_pr_approval(REPO, 8153, self.read)["approved"])

    def test_incomplete_lineage_blocks_formal_state_and_roster(self):
        self.native("gpt-6.2-terra")
        candidate = Candidate(kind="pr", number=8153, stage="factory:review")
        inventory = [{"number": 8153, "headRefName": self.current["head"]["ref"], "headRefOid": HEAD}]
        roster = roster_candidates([candidate], inventory, self.read)
        self.assertEqual(len(roster), 1)
        self.assertTrue(self_review(AUTHOR, roster[0].head_author_models))
        self.assertFalse(self_review("gpt-6.2-terra", roster[0].head_author_models))
        self.old["state"] = "open"
        self.assertEqual((False, None), review_state_snapshot(REPO, 8153, self.read))
        self.assertIsNone(formal_pr_approval(REPO, 8153, self.read))
        self.assertEqual([], roster_candidates([candidate], inventory, self.read))

    def test_real_merge_authority_denies_known_predecessor_before_mechanical_gate(self):
        self.native(AUTHOR)
        mechanical = []
        controller = SimpleNamespace(
            REPO=REPO,
            repo_fetch=self.read,
            pr_json=lambda _: {"state": "OPEN", "headRefOid": HEAD,
                               "headRefName": self.current["head"]["ref"]},
            labels_of=lambda _: {"factory:ready", "factory:unowned"},
            factory_merge_guard=SimpleNamespace(hold_labels=lambda _: []),
            HEAD_RE=re.compile("[a-f0-9]{40}"),
            outside_claim=lambda *_: None,
            producer_worker_from_pr=lambda **_: None,
            review_comment_bodies=lambda _: [],
            model_comment_bodies=lambda _: [],
            _carry=SimpleNamespace(approval=lambda *_a, **_k: ({AUTHOR}, None)),
            exact_head_provenance=lambda **_: (set(), True),
            review_eligibility=lambda *_a, **_k: SimpleNamespace(eligible=True, cleared_agents=set()),
            head_has_authorized_approval=lambda **_: True,
            mechanical_merge_gate=lambda *_a, **_k: mechanical.append(True) or {"decision": "pass", "reason": "green"},
        )
        result = authorize_merge(controller, 8153, HEAD)
        self.assertFalse(result["authorized"])
        self.assertFalse(mechanical)
        self.native("gpt-6.2-terra")
        self.assertTrue(authorize_merge(controller, 8153, HEAD)["authorized"])
        self.assertEqual([True], mechanical)
        self.old["state"] = "open"
        result = authorize_merge(controller, 8153, HEAD)
        self.assertFalse(result["authorized"])
        self.assertEqual([True], mechanical)

    def test_multi_re_age_walk_uses_each_verified_predecessor(self):
        earlier_sha = "e" * 40
        self.old["head"]["ref"] = "factory/re-age-8000-" + earlier_sha[:12]
        self.rows["pulls/8000"] = {
            "number": 8000, "state": "closed", "merged": False,
            "head": side("original", earlier_sha), "base": side("main"), "commits": 1,
        }
        self.rows["issues/8000/comments"] = [{
            **self.closure, "body": "<!-- rotisserie-re-age-v1:to-8081 -->",
        }]
        self.rows["pulls/8000/commits"] = [{
            "sha": earlier_sha, "commit": {"message": "original\n\nModel: gpt-6.2-terra"},
        }]
        models = predecessor_models(self.read, 8153, self.current)
        self.assertIn("gpt-6.2-terra", models)
        self.assertIn(AUTHOR, models)
        self.rows["pulls/8000"]["head"]["ref"] = "factory/re-age-8153-" + HEAD[:12]
        with self.assertRaises(IncompleteHistory):
            predecessor_models(self.read, 8153, self.current)

    def test_ordinary_unnamed_native_approval_does_not_read_commit_history(self):
        self.native()
        self.current["head"]["ref"] = "ordinary"
        del self.current["commits"]
        reads = []

        def read(path):
            reads.append(path)
            return self.read(path)

        self.assertTrue(outside.evaluate(read, 8153, owner="JoshCLWren", repo=REPO).approved)
        self.assertFalse(any("/commits" in path or "/8081" in path for path in reads), reads)

    def graphql(self):
        return {
            "state": "OPEN", "isDraft": False, "headRefName": self.current["head"]["ref"],
            "headRefOid": HEAD, "baseRefName": "main", "labels": [],
        }

    def reaged_controller(self):
        # An unknown current squash author must not erase the known predecessor.
        self.rows[f"commits/{HEAD}"]["commit"]["message"] = "Unknown squashed author"
        writes = []
        ctrl = SimpleNamespace(
            _review_policy=policy, _review_exclusion=outside.exclusion, REPO=REPO,
            pr_json=lambda _: self.graphql(), repo_fetch=self.read, labels_of=lambda _: set(),
            active_factory_owner=lambda _: None, model_comment_bodies=lambda _: [],
            review_comment_bodies=lambda _: [], head_contributor_provenance=lambda *_a, **_k: (set(), False),
            reconcile_provenance=lambda **_k: writes.append("provenance") or {"status": "released-unattested"},
            persist_repair_handoff=lambda **kw: writes.append(kw),
            linked_issue_mode_for_pr=lambda *_: (7359, False),
            target_json=lambda _: {"body": "issue acceptance"},
            issue_acceptance=SimpleNamespace(
                report_from_text=lambda _: object(), validate=lambda *_a, **_k: [],
                marker=lambda *_: "<!-- acceptance -->", deferred_note=lambda _: "",
            ),
            implementation_delivery_gate=lambda *_: {"decision": "pass"},
            json_object=lambda obj: obj if isinstance(obj, dict) else None,
            gh_json=lambda *_a, **_k: {"event": "workflow_dispatch", "head_branch": "main",
                "actor": {"login": "JoshCLWren"}, "path": ".github/workflows/factory-local-review.yml"},
            run_gh=lambda args: (writes.append(args) if args[:2] == ["issue", "comment"] else None)
                or SimpleNamespace(stdout="changed.py\n"),
            redact_review_text=lambda text: text,
            replace_factory_labels=lambda *args: writes.append(args),
        )
        return ctrl, writes

    def test_actual_external_handoff_rejects_predecessor_even_if_current_author_unknown(self):
        ctrl, writes = self.reaged_controller()
        review = {"user": {"login": "alice"}, "commit_id": HEAD,
                  "state": "APPROVED", "body": f"Review\nModel: {AUTHOR}"}
        with patch.object(external, "_controller", ctrl):
            for state in ("APPROVED", "CHANGES_REQUESTED"):
                with self.assertRaisesRegex(ValueError, "authored"):
                    external.record(pr_number=8153, head=HEAD, actor="alice",
                                    review={**review, "state": state},
                                    environment={"GITHUB_ACTIONS": "true"})
                self.assertFalse(writes)
            independent = {**review, "state": "CHANGES_REQUESTED", "body": "Model: gpt-6.2-terra"}
            result = external.record(pr_number=8153, head=HEAD, actor="alice",
                                     review=independent, environment={"GITHUB_ACTIONS": "true"})
            self.assertEqual("repair", result["verdict"])
            self.assertEqual(1, len(writes))
            result = external.record(pr_number=8153, head=HEAD, actor="alice",
                                     review={**independent, "state": "APPROVED"},
                                     environment={"GITHUB_ACTIONS": "true"})
            self.assertEqual("approve", result["verdict"])
            self.assertEqual((8153, "factory:unowned", "factory:ci"), writes[-1])

    def test_actual_local_handoff_rejects_predecessor_before_receipts(self):
        import factory_local_review as local

        ctrl, writes = self.reaged_controller()
        payload = {
            "pr": 8153, "head": HEAD, "issue": 7359, "contributors": ["local-other-author"],
            "acceptance_reviewer": "local-codex-reviewer", "acceptance": {},
            "lanes": [
                {"identity": "local-alpha-reviewer", "head": HEAD, "verdict": "approve",
                 "kind": "alpha-acp", "model": "openrouter/stealth/crouton-alpha",
                 "state": "complete", "model_confirmed": True, "session": "actual-acp-session",
                 "report": "Independent review found no actionable findings. " * 3 + "FACTORY_GATE_READY"},
                {"identity": "local-codex-reviewer", "head": HEAD, "verdict": "approve",
                 "kind": "codex", "state": "complete", "model": AUTHOR,
                 "report": "Independent review found no actionable findings. " * 3},
            ],
        }
        env = {"GITHUB_ACTIONS": "true", "GITHUB_RUN_ID": "42"}
        with patch.object(local, "controller", ctrl), patch.object(local, "policy", policy):
            with patch.dict(os.environ, {**env, "LOCAL_REVIEW_EVIDENCE": json.dumps(payload)}):
                with self.assertRaisesRegex(ValueError, "verified predecessor"):
                    local.main()
                self.assertEqual([], writes)
            payload["lanes"][1]["model"] = "gpt-6.2-terra"
            with patch.dict(os.environ, {**env, "LOCAL_REVIEW_EVIDENCE": json.dumps(payload)}):
                local.main()
                self.assertEqual((8153, "factory:unowned", "factory:ci"), writes[-1])

    def test_graphql_lineage_normalization_requires_current_rest_head_and_branch(self):
        self.assertIn(AUTHOR, predecessor_models(self.read, 8153, self.graphql(), expected_head=HEAD))
        for field, value in (("sha", "f" * 40), ("ref", "different")):
            with self.subTest(field=field):
                flat = self.graphql()
                before = self.current["head"][field]
                self.current["head"][field] = value
                with self.assertRaises(IncompleteHistory):
                    predecessor_models(self.read, 8153, flat, expected_head=HEAD)
                self.current["head"][field] = before
        ordinary = {**self.graphql(), "headRefName": "not-re-aged"}
        self.assertEqual((), predecessor_models(lambda path: self.fail(path), 8153, ordinary))

    @staticmethod
    def controller_receipt(body, ident, stamp="2026-12-26T23:41:00Z"):
        return {
            "id": ident, "body": body, "user": {"login": "github-actions[bot]", "type": "Bot"},
            "created_at": stamp, "updated_at": stamp, "author_association": "NONE",
        }

    def controller_approval(self, model, *, legacy=False):
        identity = "external-source-reviewer"
        receipt = policy.review_marker(
            pr=8153, head=HEAD, reviewer=identity, producer=None, verdict="approve"
        )
        if legacy:
            attestation = policy.agent_model_review_marker(
                pr=8153, head=HEAD, reviewer_model=model, reviewer_agent=identity,
                author_model="unknown", author_agent="42",
            )
        else:
            attestation = policy.reviewer_model_marker(
                pr=8153, head=HEAD, reviewer_model=model, reviewer_agent=identity,
            )
        self.rows["issues/8153/comments"] = [
            self.controller_receipt(receipt, 101),
            self.controller_receipt(attestation, 102, "2026-12-26T23:42:00Z"),
        ]
        return pr_source_review_state(REPO, 8153, self.read)

    def test_trailer_only_predecessor_excludes_actual_v2_source_record(self):
        self.assertIsNone(self.controller_approval(AUTHOR))
        self.assertTrue(self.controller_approval("other-provider/iceman-contributor-free")["approved"])
        self.assertTrue(self.controller_approval("gpt-6.2-terra")["approved"])
        # The hyphen spelling is an exact known legacy identity only for a real
        # v1 record. A v2 record of that literal bare model is not guessed to
        # mean the provider/model pair.
        self.assertIsNone(self.controller_approval(AUTHOR, legacy=True))
        bare = policy.marker_model_token(AUTHOR)
        self.assertTrue(self.controller_approval(bare)["approved"])

    def test_marker_only_predecessor_excludes_explicit_native_pair(self):
        self.rows["pulls/8081/commits"][1]["commit"]["message"] = "Conflict resolution without trailer"
        self.rows["issues/8081/comments"].append(self.controller_receipt(
            policy.agent_model_author_marker(pr=8081, head=OLD_SHA, model=AUTHOR, agent="43"),
            103, "2026-12-26T22:30:00Z",
        ))
        self.native(AUTHOR)
        same = formal_pr_approval(REPO, 8153, self.read)
        self.assertFalse(same["approved"])
        self.assertEqual("not_independent", same["status"])
        self.assertFalse(outside.evaluate(self.read, 8153, owner="JoshCLWren", repo=REPO).approved)
        self.assertFalse(outside.native_promotion(REPO, 8153, self.read, later_veto=outside.change_request)["approved"])
        self.rows["pulls/8153/reviews"] = []
        self.assertIsNone(self.controller_approval(AUTHOR))
        self.native("other-provider/iceman-contributor-free")
        self.assertTrue(formal_pr_approval(REPO, 8153, self.read)["approved"])
        self.assertTrue(outside.evaluate(self.read, 8153, owner="JoshCLWren", repo=REPO).approved)
        self.native()
        self.assertTrue(formal_pr_approval(REPO, 8153, self.read)["approved"])
