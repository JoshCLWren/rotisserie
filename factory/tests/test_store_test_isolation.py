"""Issue #545: a cached store bound by one test must not leak into the next.

``factory_turso_core`` caches one connection per process on purpose. A test
that binds a SQLite store through the environment gets its environment
restored by ``monkeypatch``, but the cached ``FileStore`` outlives it, so a
later test that means "no store configured" silently reads the previous
test's store -- and then calls GitHub endpoints its stub never allowed
(``issues?labels=factory%2Cumbrella`` reddened the self-heal sweep tests
only when test distribution put a leaking test on the same worker first).

The first test below deliberately reproduces that leak: it binds a store
through the environment and does not unbind it. The tests after it are the
regression guard. They are order-sensitive by design, so run this file
serially (no xdist split), in definition order:

    uv run --locked pytest tests/test_store_test_isolation.py -q -n0
"""

from __future__ import annotations

import importlib
import os
from pathlib import Path
from typing import Any

import factory_self_heal as heal
import pytest
from tests.test_factory_self_heal import HEAD, Hub, Store, pull

core = importlib.import_module("factory_turso_core")


def test_binding_a_store_and_not_unbinding_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Bind a store exactly the way the leaking tests do, then leave it bound."""
    monkeypatch.delenv("FACTORY_TURSO_URL", raising=False)
    monkeypatch.delenv("FACTORY_TURSO_TOKEN_FILE", raising=False)
    monkeypatch.setenv("FACTORY_STATE_SQLITE", str(tmp_path / "leaked.sqlite"))
    core.use_store(None)
    db = core.store()
    assert core.enabled()
    assert core._STORE is db
    # Deliberately no core.use_store(None): this is the leak. The autouse
    # fixture in factory/conftest.py must clear it before the next test.


def test_no_store_is_bound_at_test_entry() -> None:
    """The store cache is empty when a test starts, unless the test bound one."""
    assert core._STORE is None


class _Outcome:
    def __init__(self, status: str) -> None:
        self.status = status
        self.text = status


def test_the_sweep_never_reads_a_previous_tests_store() -> None:
    """The #545 victim: with no store bound, the sweep's split step is skipped
    by its store error instead of listing split issues through GitHub."""
    hub, store = Hub(), Store()
    hub.live[44] = {"mergeable": True, "mergeable_state": "clean", "head": {"sha": HEAD}}
    hub.pull_rows = [pull(["factory:unowned", "factory:merge-conflict"])]

    def sync(module: Any, repo: str, view: Any) -> _Outcome:
        return _Outcome(module.SYNCED)

    result = heal.sweep(hub, store, sync=sync)
    assert result["syncs_used"] == 1
    assert "Merged main into #44" in result["conflicts"][0]["text"]


_LEAKED_ENV_PATH: str | None = None


def test_setting_the_store_environment_directly_also_leaks(
    tmp_path: Path,
) -> None:
    """The other leak shape: ``os.environ`` set by hand and never restored."""
    global _LEAKED_ENV_PATH

    _LEAKED_ENV_PATH = str(tmp_path / "env-leaked.sqlite")
    os.environ["FACTORY_STATE_SQLITE"] = _LEAKED_ENV_PATH
    core.use_store(None)
    assert core.store() is not None


def test_the_store_environment_is_restored_between_tests() -> None:
    assert core._STORE is None
    if _LEAKED_ENV_PATH is not None:
        assert os.environ.get("FACTORY_STATE_SQLITE") != _LEAKED_ENV_PATH
