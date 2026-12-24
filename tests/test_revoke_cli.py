"""CLI regression for the operator's deferred revoke projection receipt."""

from __future__ import annotations

import pytest

from tests.test_factory_console import FakeGitHub, invoke
from tests.test_factory_console import fake as fake


def test_revoke_command_reports_deferred_projection(
    fake: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    from rotisserie.factory_console.service import external

    def revoke(github: object, **kwargs: object) -> dict[str, object]:
        return {
            "status": "revoked",
            "projection": [{"number": 7, "status": "deferred"}],
        }

    monkeypatch.setattr(external, "revoke", revoke)
    claim = "11111111-1111-4111-8111-111111111111"
    code, out = invoke(["revoke", claim, "--reason", "phone went offline"])
    assert code == 0, out
    assert "#7: revoke projection deferred" in out
    assert "repeat the same revoke UUID" in out
