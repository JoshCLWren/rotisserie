"""Published status files over 1 MB and truthful missing/unreadable/stale messages."""

from __future__ import annotations

import io
import json
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

import pytest

from rotisserie import cli
from rotisserie.factory_console import commands
from rotisserie.factory_console.github import GitHub, GitHubNotFoundError
from rotisserie.factory_console.tracker import Clock

REPO = "acme/widgets"
NOW = datetime(2026, 12, 22, 13, 0, tzinfo=UTC)
RAW = "Accept: application/vnd.github.raw+json"


def payload(*, generated_at: str | None = "2026-12-22T12:50:00Z") -> dict[str, Any]:
    return {
        "generated_at": generated_at,
        "models": [
            {
                "source": "opencode-free",
                "model": "m-one",
                "health": {"status": "healthy"},
                "windows": {
                    "24h": {"runs": 5, "delivered": 2, "failed": 1},
                    "7d": {"runs": 30, "delivered": 10, "failed": 3},
                },
            }
        ],
        "providers": [
            {
                "source": "opencode-free",
                "windows": {
                    "24h": {"runs": 12, "delivered": 0},
                    "7d": {"runs": 30, "delivered": 0},
                },
            }
        ],
    }


def big_payload() -> str:
    data = payload()
    data["padding"] = "x" * 1_100_000
    text = json.dumps(data)
    assert len(text.encode()) > 1_048_576
    return text


class Published:
    """Serve contents API the GitHub way: >1 MB is encoding none with empty content."""

    def __init__(self, *, mode: str = "big") -> None:
        self.mode = mode
        self.calls: list[list[str]] = []

    def __call__(
        self,
        github: GitHub,
        args: Sequence[str],
        *,
        stdin: str | None = None,
        allow_exit_one: bool = False,
    ) -> str:
        argv = list(args)
        self.calls.append(argv)
        if argv[:2] == ["variable", "list"]:
            return "[]"
        if argv[:2] == ["secret", "list"]:
            return "[]"
        if argv[0] != "api":
            return "[]"
        path = argv[1]
        if "contents/factory-stats.json" not in path:
            return "{}"
        raw = RAW in argv
        if self.mode == "missing":
            raise GitHubNotFoundError("not found")
        if self.mode == "unreadable":
            return "not json" if raw else json.dumps({"encoding": "none", "content": ""})
        if self.mode == "stale":
            body = json.dumps(payload(generated_at="2026-12-22T10:00:00Z"))
        elif self.mode == "no_time":
            body = json.dumps(payload(generated_at=None))
        else:
            body = big_payload()
        if raw:
            return body
        return json.dumps({"encoding": "none", "content": ""})


def invoke(monkeypatch: pytest.MonkeyPatch, fake: Published, argv: list[str]) -> tuple[int, str]:
    monkeypatch.setattr(
        GitHub,
        "_run",
        lambda self, args, stdin=None, allow_exit_one=False: fake(
            self, args, stdin=stdin, allow_exit_one=allow_exit_one
        ),
    )
    out = io.StringIO()
    code = commands.main(
        cli.parser().parse_args(["factory", "--repo", REPO, *argv]),
        env={"TERM": "dumb"},
        stdout=out,
        stdin=io.StringIO(),
        clock=Clock(now=lambda: NOW, sleep=lambda _: None),
    )
    return code, out.getvalue()


def test_stats_and_providers_audit_read_a_file_over_1mb_through_the_raw_media_type(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = Published()
    code, out = invoke(monkeypatch, fake, ["--json", "stats", "--window", "24h"])
    assert code == 0, out
    data = json.loads(out)
    assert data["models"][0]["model"] == "m-one"

    code, out = invoke(monkeypatch, fake, ["--json", "providers", "audit"])
    assert code == 0, out
    data = json.loads(out)
    assert [row["provider"] for row in data["providers"]] == ["opencode-go"]
    stats_calls = [call for call in fake.calls if "contents/factory-stats.json" in " ".join(call)]
    assert stats_calls
    assert all(RAW in call for call in stats_calls)


@pytest.mark.parametrize("command", [["stats"], ["providers", "audit"]])
def test_missing_and_unreadable_each_give_a_different_true_message(
    monkeypatch: pytest.MonkeyPatch, command: list[str]
) -> None:
    messages: list[str] = []
    for mode, expected in (
        ("missing", "No reliability snapshot has been published yet"),
        ("unreadable", "The published reliability snapshot is unreadable"),
    ):
        code, out = invoke(monkeypatch, Published(mode=mode), command)
        assert code != 0
        assert expected in out
        assert "factory-stats.json" in out
        messages.append(out)
    assert len(set(messages)) == 2


@pytest.mark.parametrize(
    ("command", "table_markers"),
    [
        (["stats"], ("Providers", "Models", "m-one")),
        (["providers", "audit"], ("No-delivery providers", "opencode-go")),
    ],
)
def test_stale_snapshot_warns_and_still_shows_the_counts(
    monkeypatch: pytest.MonkeyPatch, command: list[str], table_markers: tuple[str, ...]
) -> None:
    code, out = invoke(monkeypatch, Published(mode="stale"), command)
    assert code == 0, out
    assert "The reliability snapshot is stale" in out
    assert "factory-stats.json was generated 3h 00m ago" in out
    for marker in table_markers:
        assert marker in out


def test_a_snapshot_with_no_time_warns_and_still_shows_the_counts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    code, out = invoke(monkeypatch, Published(mode="no_time"), ["stats"])
    assert code == 0, out
    assert "The reliability snapshot is stale" in out
    assert "with no time on it" in out
    assert "Providers" in out and "m-one" in out
