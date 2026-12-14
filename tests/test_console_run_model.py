"""``baste run`` accepts a bare model ID under the named provider (#512)."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_factory_console import (  # type: ignore[import-not-found]
    REPO,
    START,
    FakeGitHub,
    GitHub,
    invoke,
)

from rotisserie.factory_console import runtime
from rotisserie.factory_console.service import model_choice

BARE = "subq-savant-1.4-free"
FULL = f"opencode-go/{BARE}"


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> FakeGitHub:
    gh = FakeGitHub()
    monkeypatch.setattr(
        GitHub,
        "_run",
        lambda self, args, stdin=None, allow_exit_one=False: gh(self, args, stdin=stdin),
    )
    return gh


def test_run_accepts_the_reported_bare_model_call(fake: FakeGitHub) -> None:
    code, out = invoke(
        [
            "run",
            "opencode-go",
            BARE,
            "--target",
            "pr:6769",
            "--action",
            "review",
            "--force",
            "--no-wait",
            "--yes",
        ]
    )
    assert code == 0, out
    inputs = fake.dispatch_inputs()
    assert inputs["provider"] == "opencode-go"
    assert inputs["model"] == FULL
    assert inputs["target"] == "pr:6769"
    assert inputs["action"] == "review"


@pytest.mark.parametrize(
    "arguments, expected",
    [
        (["opencode-go", FULL], FULL),
        (["opencode-go", f"opencode/{BARE}"], f"opencode/{BARE}"),
        ([FULL], FULL),
    ],
)
def test_run_full_model_forms_are_submitted_unchanged(
    fake: FakeGitHub, arguments: list[str], expected: str
) -> None:
    code, out = invoke(["run", *arguments, "--force", "--no-wait"])
    assert code == 0, out
    assert fake.dispatch_inputs()["model"] == expected


def test_run_unknown_provider_still_errors_clearly(fake: FakeGitHub) -> None:
    code, out = invoke(["run", "not-a-provider", BARE, "--no-wait"])
    assert code == 2
    assert "Unknown provider 'not-a-provider'" in out
    assert "Available:" in out
    assert not any(call[0] == "workflow" for call in fake.calls)


def test_run_wrong_prefix_model_names_the_expected_form(fake: FakeGitHub) -> None:
    code, out = invoke(["run", "opencode-go", "openrouter/some-model", "--no-wait"])
    assert code == 2
    assert "does not belong to provider 'opencode-go'" in out
    assert "opencode-go/<model>" in out
    assert not any(call[0] == "workflow" for call in fake.calls)


def test_run_bare_model_where_exact_selection_is_unsupported(fake: FakeGitHub) -> None:
    code, out = invoke(["run", "omniroute-free", "some-model", "--no-wait"])
    assert code == 2
    assert "omniroute-free does not accept an exact model" in out
    assert "baste run omniroute-free auto" in out
    assert not any(call[0] == "workflow" for call in fake.calls)


def test_qualify_model_scopes_bare_ids_under_the_primary_prefix() -> None:
    gemini = runtime.resolve_provider("gemini-free")
    assert runtime.qualify_model(gemini, "gemini-2.5-flash") == "google/gemini-2.5-flash"
    opencode = runtime.resolve_provider("opencode-go")
    assert runtime.qualify_model(opencode, "auto") == "auto"


def test_qualify_model_scopes_provider_local_names_containing_slashes() -> None:
    # Recorded and listed nvidia models are provider-local names with a slash;
    # prefixing another provider's id (openrouter/... above) must still refuse.
    # The vendor segment must not itself name a provider (meta/... is meta's).
    nvidia = runtime.resolve_provider("nvidia")
    assert runtime.qualify_model(nvidia, "llama-org/llama-9") == "nvidia/llama-org/llama-9"


def test_qualify_model_openrouter_bare_id_still_requires_free_lane() -> None:
    provider = runtime.resolve_provider("openrouter-free")
    with pytest.raises(ValueError) as caught:
        runtime.qualify_model(provider, "some-model")
    assert ":free" in str(caught.value)
    assert "openrouter/<model>:free" in str(caught.value)


def test_choose_models_qualifies_a_bare_named_model() -> None:
    _, ranked, _, _ = model_choice.choose_models(GitHub(REPO), {}, START, "opencode-go", BARE)
    assert ranked == [("opencode-go", FULL, "you chose it")]
