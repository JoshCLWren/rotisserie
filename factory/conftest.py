import atexit
import importlib
import os
import shutil
import sys
import tempfile
from collections.abc import Iterator
from pathlib import Path

FACTORY_ROOT = Path(__file__).resolve().parent
# Runtime scripts import their siblings (such as factory_adopter); tests load
# some of them by file path, outside their own directory.
sys.path.insert(0, str(FACTORY_ROOT / ".github" / "scripts"))
REFERENCE_ADOPTER = FACTORY_ROOT / "tests" / "fixtures" / "adopter" / "config.toml"

# The suite always runs as the reference adopter, including inside Rotisserie's
# own Actions where GITHUB_REPOSITORY names Rotisserie. Script constants read
# these at import, before any fixture runs.
os.environ["ROTISSERIE_FACTORY_ROOT"] = str(FACTORY_ROOT)
os.environ["ROTISSERIE_CONFIG"] = str(REFERENCE_ADOPTER)
os.environ["GITHUB_REPOSITORY"] = "acme/widgets"
# Worker entry points export the prefix before sourcing helpers; tests that
# run one extracted shell function rely on the same export.
# An operator shell may export the live factory store. The suite would write its
# fake leases and crashes there, so a test may only use a store it binds itself.
for _name in (
    "FACTORY_TURSO_URL",
    "FACTORY_TURSO_TOKEN_FILE",
    "FACTORY_TURSO_API_TOKEN",
    "FACTORY_STATE_SQLITE",
):
    os.environ.pop(_name, None)
# A zsh started by a test must not read the operator's ~/.zshenv, which exports them again.
_ZDOTDIR = tempfile.mkdtemp(prefix="factory-tests-zsh-")
atexit.register(shutil.rmtree, _ZDOTDIR, ignore_errors=True)
os.environ["ZDOTDIR"] = _ZDOTDIR
os.environ.pop("FACTORY_MARKER_PREFIX", None)
import factory_adopter  # noqa: E402

os.environ["FACTORY_MARKER_PREFIX"] = factory_adopter.marker_prefix()

# A test that misses a stub must fail, never act on the real repository with
# the developer's stored gh login.
os.environ["GH_TOKEN"] = "invalid-test-token"
os.environ["GITHUB_TOKEN"] = "invalid-test-token"
_GH_CONFIG_DIR = tempfile.mkdtemp(prefix="factory-tests-gh-")
atexit.register(shutil.rmtree, _GH_CONFIG_DIR, ignore_errors=True)
os.environ["GH_CONFIG_DIR"] = _GH_CONFIG_DIR
# Transient gh failures still retry, without the production backoff.
os.environ["FACTORY_GH_RETRY_DELAYS"] = "0"
os.environ["FACTORY_GH_RATE_LIMIT_DELAY"] = "0"
# The shared budget guard reads `gh api rate_limit` once per process. Tests stub
# their own call sites, so keep that probe out of every unrelated case; the
# guard's own tests build an explicit Guard instead.
os.environ["FACTORY_GH_BUDGET_GUARD"] = "0"

# The suite has no outside-agent claim store. Say so explicitly: inside
# Actions, an unset setting makes claim-gated controller steps hold closed.
# Tests of that rule set or clear it themselves.
os.environ["FACTORY_STATE_REQUIRED"] = "false"

import pytest  # noqa: E402

_STORE_ENV = (
    "FACTORY_TURSO_URL",
    "FACTORY_TURSO_TOKEN_FILE",
    "FACTORY_STATE_SQLITE",
    "FACTORY_STATE_REQUIRED",
)


@pytest.fixture(autouse=True)
def _no_inherited_store_connection() -> Iterator[None]:
    """No test inherits another test's store connection or store environment.

    ``factory_turso_core`` caches one connection per process, on purpose. A test
    that binds a SQLite store with ``monkeypatch.setenv`` gets its environment
    restored, but the cached connection outlives it, so a later test that means
    "no store configured" silently reads the previous test's file store -- and
    then calls GitHub endpoints its stub never allowed. Reset the process-global
    cache around every test, and restore the store environment variables a test
    may have set directly, so store configuration is per test. Store-dependent
    tests still bind their own store explicitly inside the test.
    """
    core = importlib.import_module("factory_turso_core")
    saved = {name: os.environ.get(name) for name in _STORE_ENV}
    core.use_store(None)
    yield
    core.use_store(None)
    for name, value in saved.items():
        if value is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = value


@pytest.fixture
def passthrough_line_review(monkeypatch: pytest.MonkeyPatch) -> None:
    """For controller tests written before line findings: the submitted verdict stands
    and no review is posted. Line-findings tests exercise the real step."""
    import factory_review_findings as findings
    import factory_review_line_gate as line_gate

    def run(_ctl: object, *, verdict: str, **_kwargs: object) -> line_gate.Outcome:
        return line_gate.Outcome(verdict, review=findings.Review(parsed=True))

    monkeypatch.setattr(line_gate, "run", run)


@pytest.fixture
def readable_review_history(monkeypatch: pytest.MonkeyPatch) -> None:
    """Controller tests without GitHub review history use a complete, undecided snapshot."""
    import factory_review_history

    monkeypatch.setattr(factory_review_history, "review_state_snapshot", lambda *_a: (True, None))
