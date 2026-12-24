"""Console tests serve the fake adopter acme/widgets.

The factory runtime modules derive their comment-marker prefix from the
adopter repository, so every test binds the same one.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Iterator

import pytest

from rotisserie.factory_console import provenance, runtime, version_check

_STORE_ENV = (
    "FACTORY_TURSO_URL",
    "FACTORY_TURSO_TOKEN_FILE",
    "FACTORY_STATE_SQLITE",
    "FACTORY_STATE_REQUIRED",
)


def _clear_store() -> None:
    for name in _STORE_ENV:
        os.environ.pop(name, None)
    # The runtime caches its connection per process, including test-owned
    # SQLite stores. Do not import or connect to the store just to reset it.
    core = sys.modules.get("factory_turso_core")
    if core is not None:
        core.use_store(None)


# Also isolate collection, before any test module can import runtime helpers.
_clear_store()


@pytest.fixture(autouse=True)
def no_inherited_store_connection() -> Iterator[None]:
    """A root test may only use a store it explicitly binds itself."""
    _clear_store()
    try:
        yield
    finally:
        _clear_store()


FAKE_ADOPTER = "acme/widgets"
# xdist workers inherit the controller's bound prefix; a fresh process would read it
# as an operator override and never rebind for --repo.
os.environ.pop("FACTORY_MARKER_PREFIX", None)
runtime.bind_repository(FAKE_ADOPTER)


@pytest.fixture(autouse=True)
def fake_adopter() -> None:
    runtime.bind_repository(FAKE_ADOPTER)


@pytest.fixture(autouse=True)
def private_read_cache(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No test may read or write the operator's real GitHub read cache."""
    monkeypatch.setenv("ROTISSERIE_CACHE_DIR", str(tmp_path_factory.mktemp("read-cache")))


@pytest.fixture(autouse=True)
def offline_version_check(monkeypatch: pytest.MonkeyPatch) -> None:
    """No console test may reach the network or run git for the remote main tip."""
    monkeypatch.setattr(version_check, "fetch_tip", lambda: None)
    monkeypatch.setattr(provenance, "run_git", lambda directory, arguments: None)
