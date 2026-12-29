"""Owner-invoked self-host command validates pins before constructing its controller."""
from __future__ import annotations

import importlib.util
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

PATH = Path(__file__).resolve().parents[1] / "install/self_host_reconcile.py"
spec = importlib.util.spec_from_file_location("self_host_entry", PATH)
assert spec is not None and spec.loader is not None
entry = importlib.util.module_from_spec(spec)
spec.loader.exec_module(entry)

REPO = "example/factory"
PIN = "a" * 40
RECOVERY = "b" * 40
HEAD = "c" * 40


class Entrypoint(unittest.TestCase):
    def kwargs(self, **changes):
        health = SimpleNamespace(
            main_sha=Mock(return_value=PIN),
            evaluate=Mock(side_effect=lambda repo, sha, workflows:
                          {"state": "green", "sha": sha}),
        )
        return {
            "root": Path("/fixture"), "repo": REPO, "runtime": PIN, "recovery": RECOVERY,
            "configured_repo": REPO, "health": health, "pr": 45, "head": HEAD,
            "execute": False, "checkout": Mock(), "controller": Mock(), **changes,
        }

    def test_default_does_not_construct_or_invoke_controller(self):
        args = self.kwargs()
        result = entry.run(**args)
        self.assertFalse(result["execution_requested"])
        self.assertFalse(result["merge_requested"])
        self.assertEqual(result["ready_drain"],
                         f"{REPO}/.github/workflows/factory-ready-merge-drain.yml@{PIN}")
        args["controller"].assert_not_called()

    def test_exact_verified_plan_invokes_only_canonical_owned_reconcile(self):
        canonical = SimpleNamespace(REPO=REPO,
            reconcile_ci_pr_under_operation=Mock(return_value={"pr":45,"status":"ready"}))
        args = self.kwargs(execute=True, controller=Mock(return_value=canonical))
        result = entry.run(**args)
        self.assertEqual(result["reconciliation"]["status"], "ready")
        self.assertFalse(result["merge_requested"])
        canonical.reconcile_ci_pr_under_operation.assert_called_once_with(
            45, HEAD, expected_repo=REPO)

    def test_wrong_repo_or_moved_main_prevents_controller_loading(self):
        for args in (self.kwargs(configured_repo="other/repo"), self.kwargs()):
            if args["configured_repo"] == REPO:
                args["health"].main_sha.return_value = "d" * 40
            with self.assertRaises(ValueError):
                entry.run(**args)
            args["controller"].assert_not_called()

    def test_current_and_recovery_green_exact_ci_required(self):
        for bad_pin in (PIN, RECOVERY):
            args = self.kwargs(execute=True)
            args["health"].evaluate.side_effect=lambda repo, sha, workflows: {
                "state":"pending" if sha == bad_pin else "green", "sha":sha}
            with self.assertRaises(ValueError):
                entry.run(**args)
            args["controller"].assert_not_called()

    def test_controller_must_match_verified_repository(self):
        module = SimpleNamespace(REPO="other/repo", reconcile_ci_pr_under_operation=Mock())
        with self.assertRaises(ValueError):
            entry.run(**self.kwargs(execute=True, controller=Mock(return_value=module)))
        module.reconcile_ci_pr_under_operation.assert_not_called()

    def test_actual_checkout_recovery_history_and_dirty_tree(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            def git(*args):
                return subprocess.check_output(["git","-C",str(root),*args],text=True).strip()
            git("init","-q")
            git("config","user.name","fixture")
            git("config","user.email","fixture@example.invalid")
            git("commit","--allow-empty","-qm","prior")
            recovery=git("rev-parse","HEAD")
            git("commit","--allow-empty","-qm","runtime")
            pin=git("rev-parse","HEAD")
            entry.verify_checkout(root,pin,recovery)
            with self.assertRaises(ValueError):
                entry.verify_checkout(root,recovery,pin)
            (root/"unexpected.txt").write_text("unverified source")
            with self.assertRaises(ValueError):
                entry.verify_checkout(root,pin,recovery)


if __name__ == "__main__":
    unittest.main(verbosity=2)
