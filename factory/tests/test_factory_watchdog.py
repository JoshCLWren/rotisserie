"""Tests for the out-of-band factory watchdog decision logic."""

from __future__ import annotations

import importlib.util
import io
import subprocess
import sys
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest import mock

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "factory_watchdog.py"
spec = importlib.util.spec_from_file_location("factory_watchdog", SCRIPT)
assert spec is not None and spec.loader is not None
watchdog = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = watchdog
spec.loader.exec_module(watchdog)

NOW = datetime(2026, 12, 2, 23, 0, tzinfo=UTC)


def run_record(
    name: str,
    status: str = "completed",
    conclusion: str | None = "success",
    minutes_ago: float = 5,
    now: datetime = NOW,
) -> dict[str, object]:
    """Build a minimal Actions run record."""
    stamp = (now - timedelta(minutes=minutes_ago)).isoformat().replace("+00:00", "Z")
    return {
        "name": name,
        "status": status,
        "conclusion": conclusion,
        "updated_at": stamp,
        "created_at": stamp,
    }


def completed(stdout: str, returncode: int = 0) -> subprocess.CompletedProcess[str]:
    """Build a completed subprocess result."""
    return subprocess.CompletedProcess([], returncode, stdout=stdout, stderr="")


class RemoteDetectionTest(unittest.TestCase):
    """Repository detection from the adopter's origin remote."""

    def test_https_and_ssh_remotes(self) -> None:
        self.assertEqual(
            watchdog.parse_remote("https://github.com/owner/repo.git"), "owner/repo"
        )
        self.assertEqual(watchdog.parse_remote("git@github.com:owner/repo.git"), "owner/repo")
        self.assertEqual(watchdog.parse_remote("https://github.com/owner/repo"), "owner/repo")

    def test_detect_repo_uses_git_remote(self) -> None:
        runner = mock.Mock(return_value=completed("git@github.com:owner/repo.git\n"))
        self.assertEqual(watchdog.detect_repo(Path("/tmp"), runner=runner), "owner/repo")
        runner.assert_called_once()

    def test_detect_repo_without_remote(self) -> None:
        runner = mock.Mock(return_value=completed("", returncode=2))
        self.assertIsNone(watchdog.detect_repo(Path("/tmp"), runner=runner))


class HeartbeatTest(unittest.TestCase):
    """Heartbeat classification from run records."""

    def test_recent_success_is_healthy(self) -> None:
        result = watchdog.heartbeat(
            [run_record("Fixed Model Factory Dispatcher", minutes_ago=10)], NOW, 35 * 60
        )
        self.assertEqual(result.state, "healthy")
        assert result.age_seconds is not None
        self.assertAlmostEqual(result.age_seconds, 600, delta=1)

    def test_old_success_is_stale(self) -> None:
        result = watchdog.heartbeat(
            [run_record("Fixed Model Factory Dispatcher", minutes_ago=90)], NOW, 35 * 60
        )
        self.assertEqual(result.state, "stale")
        assert result.age_seconds is not None
        self.assertAlmostEqual(result.age_seconds, 5400, delta=2)

    def test_in_flight_run_is_active(self) -> None:
        result = watchdog.heartbeat(
            [
                run_record("Fixed Model Factory Dispatcher", minutes_ago=90),
                run_record("Fixed Model Factory Entry", status="in_progress", conclusion=None),
            ],
            NOW,
            35 * 60,
        )
        self.assertEqual(result.state, "active")
        self.assertEqual(result.last_run, "Fixed Model Factory Entry")

    def test_unrelated_workflows_and_failures_are_ignored(self) -> None:
        result = watchdog.heartbeat(
            [
                run_record("CI", minutes_ago=1),
                run_record("Main Health Gate", minutes_ago=1),
                run_record("Fixed Model Factory Entry", conclusion="failure", minutes_ago=1),
            ],
            NOW,
            35 * 60,
        )
        self.assertEqual(result.state, "missing")

    def test_newest_success_wins(self) -> None:
        result = watchdog.heartbeat(
            [
                run_record("Factory Status Pages", minutes_ago=80),
                run_record("Fixed Model Factory Dispatcher", minutes_ago=12),
            ],
            NOW,
            35 * 60,
        )
        self.assertEqual(result.state, "healthy")
        self.assertEqual(result.last_run, "Fixed Model Factory Dispatcher")


class RetryDispatchTest(unittest.TestCase):
    """Bounded dispatch retries."""

    def test_retries_until_success(self) -> None:
        calls: list[str] = []
        sleeps: list[float] = []

        def flaky(repo: str) -> None:
            calls.append(repo)
            if len(calls) < 3:
                raise watchdog.DispatchError("HTTP 500")

        attempt = watchdog.retry_dispatch(
            "owner/repo",
            600,
            dispatch=flaky,
            sleep=sleeps.append,
            clock=lambda: 0.0,
            log=lambda _message: None,
        )
        self.assertEqual(attempt, 3)
        self.assertEqual(sleeps, [15, 30])

    def test_budget_exhaustion_raises(self) -> None:
        def always_fail(_repo: str) -> None:
            raise watchdog.DispatchError("HTTP 500")

        with self.assertRaises(watchdog.DispatchError):
            watchdog.retry_dispatch(
                "owner/repo",
                20,
                dispatch=always_fail,
                sleep=lambda _seconds: None,
                clock=lambda: 0.0,
                log=lambda _message: None,
            )


class DispatchEffectiveTest(unittest.TestCase):
    """A dispatch only counts when a real dispatcher run appears."""

    def test_active_run_is_effective(self) -> None:
        runs = [
            run_record(
                "Fixed Model Factory Dispatcher",
                status="queued",
                conclusion=None,
                minutes_ago=0,
            )
        ]
        self.assertTrue(
            watchdog.dispatch_effective(
                "owner/repo",
                NOW - timedelta(minutes=1),
                fetch=lambda _repo: runs,
                sleep=lambda _seconds: None,
                clock=lambda: 0.0,
            )
        )

    def test_startup_failure_is_not_effective(self) -> None:
        runs = [
            run_record(
                "Fixed Model Factory Dispatcher",
                conclusion="startup_failure",
                minutes_ago=0,
            )
        ]
        self.assertFalse(
            watchdog.dispatch_effective(
                "owner/repo",
                NOW - timedelta(minutes=1),
                fetch=lambda _repo: runs,
                sleep=lambda _seconds: None,
                clock=lambda: 0.0,
            )
        )

    def test_missing_run_times_out(self) -> None:
        ticks = iter([0.0, 0.0, 200.0])
        self.assertFalse(
            watchdog.dispatch_effective(
                "owner/repo",
                NOW - timedelta(minutes=1),
                fetch=lambda _repo: [],
                sleep=lambda _seconds: None,
                clock=lambda: next(ticks),
                timeout_seconds=90,
                interval_seconds=10,
            )
        )


class LocalLaneTest(unittest.TestCase):
    """Local lane launch behaviour without starting a real agent."""

    def test_dry_run_does_not_start_opencode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            prompt = Path(tmp) / "prompt.md"
            prompt.write_text("do work", encoding="utf-8")
            runner = mock.Mock()
            code = watchdog.launch_local_lane(
                Path(tmp), prompt, "model/x", 60, dry_run=True, runner=runner
            )
        self.assertEqual(code, 0)
        runner.assert_not_called()

    def test_main_dry_run_reports_planned_dispatch(self) -> None:
        stale = [run_record("Fixed Model Factory Dispatcher", minutes_ago=90)]
        with mock.patch.object(watchdog, "fetch_runs", return_value=stale):
            with mock.patch.object(watchdog, "acquire_lock", return_value=io.StringIO()):
                with mock.patch("builtins.print") as printed:
                    code = watchdog.main(
                        ["--dry-run", "--repo", "owner/repo", "--lock-file", "/tmp/unused"]
                    )
        self.assertEqual(code, 0)
        output = "\n".join(str(call.args[0]) for call in printed.call_args_list)
        self.assertIn("factory stalled", output)
        self.assertIn("would retry the roster dispatch", output)

    def test_main_dry_run_is_silent_when_healthy(self) -> None:
        healthy = [
            run_record(
                "Fixed Model Factory Dispatcher", minutes_ago=2, now=datetime.now(UTC)
            )
        ]
        with mock.patch.object(watchdog, "fetch_runs", return_value=healthy):
            with mock.patch.object(watchdog, "acquire_lock", return_value=io.StringIO()):
                with mock.patch("builtins.print") as printed:
                    code = watchdog.main(
                        ["--dry-run", "--repo", "owner/repo", "--lock-file", "/tmp/unused"]
                    )
        self.assertEqual(code, 0)
        output = "\n".join(str(call.args[0]) for call in printed.call_args_list)
        self.assertIn("factory healthy", output)

    def test_a_paused_factory_starts_nothing(self) -> None:
        with (
            mock.patch.object(watchdog, "paused_reason", return_value="free the runners"),
            mock.patch.object(watchdog, "acquire_lock", return_value=io.StringIO()),
            mock.patch.object(watchdog, "fetch_runs") as runs,
            mock.patch.object(watchdog, "retry_dispatch") as dispatch,
            mock.patch.object(watchdog, "launch_local_lane") as lane,
            mock.patch("builtins.print") as printed,
        ):
            code = watchdog.main(
                ["--local-lane", "--repo", "owner/repo", "--lock-file", "/tmp/unused"]
            )
        self.assertEqual(code, 0)
        for call in (runs, dispatch, lane):
            call.assert_not_called()
        self.assertIn("free the runners", str(printed.call_args_list))

    def test_pause_is_read_from_the_store(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            environment = {"FACTORY_STATE_SQLITE": str(Path(folder) / "store.sqlite")}
            with mock.patch.dict("os.environ", environment):
                self.assertIsNone(self._reason_after(None))
                self.assertEqual(self._reason_after("maintenance"), "maintenance")

    def _reason_after(self, reason: str | None) -> str | None:
        sys.path.insert(0, str(SCRIPT.parents[1] / ".github" / "scripts"))
        import factory_libsql
        import factory_turso_core
        import factory_turso_cursors as cursors

        store = factory_libsql.connect()
        factory_libsql.ensure_schema(store, source="test")
        factory_turso_core.use_store(store)
        try:
            if reason is not None:
                cursors.advance("owner/repo", cursors.PAUSE, 1, {"reason": reason})
            return watchdog.paused_reason("owner/repo")
        finally:
            factory_turso_core.use_store(None)

    def test_main_requires_a_repository(self) -> None:
        with mock.patch.object(watchdog, "detect_repo", return_value=None):
            with mock.patch("builtins.print") as printed:
                code = watchdog.main(["--dry-run", "--lock-file", "/tmp/unused"])
        self.assertEqual(code, 2)
        output = "\n".join(str(call.args[0]) for call in printed.call_args_list)
        self.assertIn("pass --repo", output)



class LocalHealthTest(unittest.TestCase):
    """Watchdog inspects local systemd units themselves, not just GitHub."""

    def test_healthy_local_units_have_no_problems(self) -> None:
        def runner(args, **kwargs):
            unit = args[3]
            active = "active" if unit in watchdog.LOCAL_ALWAYS_ACTIVE else "inactive"
            return completed(f"LoadState=loaded\nActiveState={active}\nSubState=dead\nResult=success\n")
        self.assertEqual(watchdog.local_service_problems(runner), [])

    def test_failed_or_missing_local_unit_is_reported(self) -> None:
        def runner(args, **kwargs):
            unit = args[3]
            if unit == "factory-store-turso.service":
                return completed("LoadState=loaded\nActiveState=failed\nSubState=failed\nResult=exit-code\n")
            if unit == "coordinator-tick.service":
                return completed("LoadState=not-found\nActiveState=inactive\nSubState=dead\nResult=success\n")
            active = "active" if unit in watchdog.LOCAL_ALWAYS_ACTIVE else "inactive"
            return completed(f"LoadState=loaded\nActiveState={active}\nSubState=dead\nResult=success\n")
        problems = watchdog.local_service_problems(runner)
        self.assertTrue(any("factory-store-turso.service failed" in item for item in problems))
        self.assertTrue(any("coordinator-tick.service is not-found" in item for item in problems))

    def test_always_active_service_that_is_inactive_is_reported(self) -> None:
        def runner(args, **kwargs):
            unit = args[3]
            active = "inactive" if unit == "factory-store-sqld.service" else "active"
            return completed(f"LoadState=loaded\nActiveState={active}\nSubState=dead\nResult=success\n")
        problems = watchdog.local_service_problems(runner)
        self.assertEqual(len(problems), 1)
        self.assertIn("factory-store-sqld.service", problems[0])

    def test_schema_missing_columns_are_surfaced(self) -> None:
        payload = '{"status":"missing","reasons":["1 expected column is missing: factory_board_item.verdict_source"]}'
        def runner(args, **kwargs):
            return subprocess.CompletedProcess(args, 0, payload, "")
        problems = watchdog.schema_problems(runner)
        self.assertEqual(len(problems), 1)
        self.assertIn("verdict_source", problems[0])


if __name__ == "__main__":
    unittest.main()
