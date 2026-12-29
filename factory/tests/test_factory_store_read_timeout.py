"""Issue 809: a transient libSQL read timeout ends the dispatch pass cleanly.

A stub store fails like a lost libSQL response: a read that times out once is
retried and the pass proceeds; a read that always times out defers the pass to
the next tick with one clear cause line instead of a traceback; a write that
times out is never retried; and the next command in the pipe ends on empty
input without a ``JSONDecodeError``.
"""

from __future__ import annotations

import io
import sys
from collections.abc import Sequence
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / ".github" / "scripts"))

import factory_libsql as libsql  # noqa: E402
import factory_turso_core as core  # noqa: E402
import factory_turso_operations as turso_operations  # noqa: E402
from tests import turso_support as support  # noqa: E402

import factory_state_operations as operations  # noqa: E402

REPO = "acme/widgets"


class TimingOutStore(libsql.Store):
    """A stub store whose reads (and writes) fail like a lost libSQL response."""

    def __init__(
        self,
        *,
        fail_reads: int = 0,
        write_error: type[libsql.StoreError] | None = None,
    ) -> None:
        super().__init__()
        self.fail_reads = fail_reads
        self.write_error = write_error
        self.read_calls = 0
        self.write_calls = 0

    def _send_reads(self, statements: Sequence[libsql.Statement]) -> list[list[libsql.Row]]:
        self.read_calls += 1
        if self.read_calls <= self.fail_reads:
            raise libsql.StoreUnavailable("libSQL response lost (TimeoutError)")
        return [[] for _ in statements]

    def _send_batch(self, statements: Sequence[libsql.Statement]) -> list[list[libsql.Row]]:
        self.write_calls += 1
        if self.write_error is not None:
            raise self.write_error("libSQL request lost (TimeoutError)")
        return [[] for _ in statements]


@pytest.fixture
def stubbed_store(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """A configured-but-stubbed store: the env says enabled, ``core`` holds a stub."""
    monkeypatch.setenv("FACTORY_STATE_SQLITE", str(tmp_path / "state.sqlite"))
    monkeypatch.delenv("FACTORY_TURSO_URL", raising=False)
    try:
        yield
    finally:
        core.use_store(None)


def test_read_timeout_once_is_retried_then_succeeds() -> None:
    """One lost read response is retried; the retry's rows are the answer."""
    store = TimingOutStore(fail_reads=1)
    assert store.read("SELECT 1 AS x") == []
    assert store.read_calls == 2


def test_read_timeout_always_raises_after_bounded_retries() -> None:
    """Retries stay bounded; the last loss still raises for the caller to defer."""
    store = TimingOutStore(fail_reads=libsql.READ_RETRIES)
    with pytest.raises(libsql.StoreUnavailable):
        store.read("SELECT 1 AS x")
    assert store.read_calls == libsql.READ_RETRIES


def test_read_contention_is_still_retried() -> None:
    """A read that meets a held lock waits its turn, as it did before #809."""

    class BusyOnce(TimingOutStore):
        def _send_reads(self, statements: Sequence[libsql.Statement]) -> list[list[libsql.Row]]:
            self.read_calls += 1
            if self.read_calls == 1:
                raise libsql.StoreContention("database is locked")
            return [[] for _ in statements]

    store = BusyOnce()
    assert store.read("SELECT 1 AS x") == []
    assert store.read_calls == 2


def test_budget_usage_read_timeout_once_then_succeeds() -> None:
    """The issue's exact path: ``budget_usage`` survives one lost read response."""
    store = TimingOutStore(fail_reads=1)
    assert turso_operations.budget_usage(store, REPO) == {}
    assert store.read_calls == 2


def test_filter_workers_defers_when_every_read_times_out(
    stubbed_store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Always timing out ends the pass cleanly: no workers, one cause line."""
    support.use_roster(monkeypatch, {"1": ("nvidia", "")})
    store = TimingOutStore(fail_reads=libsql.READ_RETRIES)
    core.use_store(store)
    kept, rejected = turso_operations.filter_workers(REPO, ["1"])
    assert kept == []
    assert len(rejected) == 1
    assert "TimeoutError" in rejected[0]  # names the cause: a lost read response
    assert "defer" in rejected[0]
    assert store.read_calls == libsql.READ_RETRIES


def test_ranking_an_empty_deferral_never_reads_the_store(stubbed_store) -> None:
    """A deferred pass hands ``rank`` an empty list; ranking nothing reads nothing."""
    store = TimingOutStore(fail_reads=libsql.READ_RETRIES)
    core.use_store(store)
    assert turso_operations.rank_workers(REPO, []) == []
    assert store.read_calls == 0


def test_a_write_that_times_out_is_never_retried() -> None:
    """Writes and ambiguous results are never retried: one attempt, then the error."""
    ambiguous = TimingOutStore(write_error=libsql.StoreAmbiguous)
    with pytest.raises(libsql.StoreAmbiguous):
        ambiguous.batch([("INSERT INTO factory_state_events VALUES (1)", {})])
    assert ambiguous.write_calls == 1
    assert ambiguous.read_calls == 0

    unreachable = TimingOutStore(write_error=libsql.StoreUnavailable)
    with pytest.raises(libsql.StoreUnavailable):
        unreachable.batch([("INSERT INTO factory_state_events VALUES (1)", {})])
    assert unreachable.write_calls == 1


@pytest.mark.parametrize("command", ["filter", "rank"])
def test_the_piped_next_command_ends_cleanly_on_empty_input(
    command: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Empty stdin from a failed upstream stage names the cause; no JSON crash."""
    monkeypatch.setenv("GITHUB_REPOSITORY", REPO)
    monkeypatch.setattr(sys, "argv", ["factory_state_operations.py", command])
    monkeypatch.setattr(sys, "stdin", io.StringIO(""))
    assert operations.main() == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "upstream" in captured.err
    assert "JSONDecodeError" not in captured.err
    assert "Traceback" not in captured.err
