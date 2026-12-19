"""Numbered-migration allocation: collisions, suggestions, graceful reads, CLI, UIs."""

from __future__ import annotations

import argparse
import base64
import io
import json
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

import pytest

from rotisserie import control_contract as contract
from rotisserie import web_ui_assets
from rotisserie.control_parity import CONTROLS
from rotisserie.factory_console import commands
from rotisserie.factory_console.github import (
    JSON,
    GitHub,
    GitHubError,
    GitHubNotFoundError,
)
from rotisserie.factory_console.service import migrations
from rotisserie.factory_console.tracker import Clock

REPO = "acme/widgets"
ROOT = Path(__file__).resolve().parents[1]
REFINERY = {
    "family": "refinery",
    "directory": "native/migrate/migrations/",
    "version": r"^V(?P<version>[0-9]+)__[A-Za-z0-9_]+\.sql$",
    "increasing": True,
}
DIRECTORY = "native/migrate/migrations"


def family(**overrides: object) -> migrations.Family:
    return migrations.families_from_config({"migrations": [{**REFINERY, **overrides}]})[0]


def claim(version: int, name: str, *, pr: int = 0, status: str = "added") -> migrations.Claim:
    del pr
    return migrations.Claim("refinery", f"{DIRECTORY}/V{version}__{name}.sql", status, version)


def pull(number: int, *claims: migrations.Claim) -> migrations.PullInput:
    return migrations.PullInput(number, f"PR {number}", f"factory/{number}-x", claims)


def main_through(top: int) -> list[str]:
    return [f"V{n}__step_{n}.sql" for n in range(1, top + 1)]


def test_triple_collision_on_main_is_flagged_and_each_loser_gets_a_target() -> None:
    report = migrations.analyze(
        [family()],
        {"refinery": main_through(8)},
        [
            pull(10, claim(9, "a")),
            pull(11, claim(9, "b")),
            pull(12, claim(9, "c")),
            pull(13, claim(8, "late")),
        ],
    )
    kinds = {(item.family, item.version): item.kind for item in report.collisions}
    assert kinds[("refinery", 9)] == "pr"
    assert kinds[("refinery", 8)] == "main"
    assert report.families[0].next_free == 10
    # Sequential families are unchanged: V prefix, next free above every claim.
    assert (report.families[0].scheme, report.families[0].prefix) == ("sequential", "V")
    assert all(item.prefix == "V" for item in report.suggestions)
    targets = {(item.pr, item.from_version): item.to_version for item in report.suggestions}
    # The lowest-numbered claimant keeps V9; the rest move above every claim.
    assert targets == {(11, 9): 10, (12, 9): 11, (13, 8): 12}
    by_pr = {item.pr: item for item in report.pulls}
    assert by_pr[10].suggestions == ()
    assert by_pr[11].suggestions[0].to_version == 10
    assert by_pr[11].collisions and "claimed more than once" in by_pr[11].collisions[0]


UNIQUE_PATTERN = r"^(?:V|U)(?P<version>[0-9]+)__[A-Za-z0-9_]+\.sql$"


def unique_family(**overrides: object) -> migrations.Family:
    entry = {**REFINERY, "version": UNIQUE_PATTERN, "increasing": False, **overrides}
    return migrations.families_from_config({"migrations": [entry]})[0]


def uclaim(number: int, slug: str, *, prefix: str = "U", status: str = "added") -> migrations.Claim:
    return migrations.Claim("refinery", f"{DIRECTORY}/{prefix}{number}__{slug}.sql", status, number)


def test_unique_family_suggests_epoch_numbers_and_never_a_v_name() -> None:
    report = migrations.analyze(
        [unique_family()],
        {"refinery": [*main_through(24), "U1790000000__earlier.sql"]},
        [
            pull(10, uclaim(1790000000, "dup")),
            pull(11, uclaim(1790000000, "other")),
            pull(12, uclaim(1790000000, "sneaky", prefix="V")),
        ],
        now_epoch=1790000500,
    )
    view = report.families[0]
    assert (view.scheme, view.prefix) == ("unique", "U")
    assert view.next_free == 1790000500
    assert [(item.kind, item.version) for item in report.collisions] == [("main", 1790000000)]
    assert all("1790000000" in holder for holder in report.collisions[0].holders)
    targets = {(item.pr, item.to_version, item.prefix) for item in report.suggestions}
    assert targets == {
        (10, 1790000500, "U"),
        (11, 1790000501, "U"),
        (12, 1790000502, "U"),
    }


def test_u_and_v_with_the_same_number_are_the_same_claim() -> None:
    """Refinery matches by number regardless of prefix, so the view must too."""
    report = migrations.analyze(
        [unique_family()],
        {"refinery": ["V9__a.sql"]},
        [pull(7, uclaim(9, "b"))],
    )
    assert [item.kind for item in report.collisions] == ["main"]
    holders = report.collisions[0].holders
    assert any(holder.endswith("V9__a.sql") for holder in holders)
    assert any(holder.endswith("U9__b.sql") for holder in holders)
    assert report.suggestions[0].prefix == "U"


def test_a_gap_version_needs_renumbering_only_for_increasing_families() -> None:
    main_names = {"refinery": ["V1__a.sql", "V2__b.sql", "V4__d.sql"]}
    pulls = [pull(7, claim(3, "late"))]
    increasing = migrations.analyze([family()], main_names, pulls)
    assert [item.kind for item in increasing.collisions] == ["below-main-top"]
    assert increasing.suggestions[0].to_version == 5
    relaxed = migrations.analyze([family(increasing=False)], main_names, pulls)
    assert relaxed.collisions == () and relaxed.suggestions == ()


def test_duplicate_within_one_pr_and_the_unordered_default_family() -> None:
    duplicate = migrations.analyze(
        [family()],
        {"refinery": main_through(8)},
        [pull(7, claim(9, "a"), claim(9, "b"))],
    )
    assert [item.kind for item in duplicate.collisions] == ["duplicate"]
    assert [(item.path, item.to_version) for item in duplicate.suggestions] == [
        (f"{DIRECTORY}/V9__b.sql", 10)
    ]

    alembic = migrations.families_from_config({})
    assert alembic[0].name == "alembic" and alembic[0].version_pattern is None
    report = migrations.analyze(
        alembic,
        {"alembic": ["abc123_x.py"]},
        [
            migrations.PullInput(
                3,
                "PR 3",
                "factory/3-x",
                (migrations.Claim("alembic", "alembic/versions/def456_y.py", "added", None),),
            )
        ],
    )
    assert report.families[0].ordered is False
    assert report.families[0].next_free is None
    assert report.collisions == () and report.suggestions == ()
    assert report.families[0].main_files == ("abc123_x.py",)


def test_invalid_family_config_fails_with_a_clear_message() -> None:
    with pytest.raises(migrations.MigrationsUnavailableError, match="valid pattern"):
        migrations.families_from_config({"migrations": [{**REFINERY, "version": "("}]})
    with pytest.raises(migrations.MigrationsUnavailableError, match="fixture_command"):
        migrations.families_from_config({"migrations": [{**REFINERY, "fixture_command": 3}]})


@dataclass
class Fake:
    """Scripted ``gh api`` responses keyed by regex; records every call."""

    routes: dict[str, JSON | Callable[[list[str]], JSON]] = field(default_factory=dict)
    calls: list[str] = field(default_factory=list)

    def __call__(self, github: GitHub, args: Sequence[str], **_: object) -> str:
        argv = list(args)
        path = argv[1] if len(argv) > 1 else ""
        self.calls.append(path)
        for pattern, value in self.routes.items():
            if re.search(pattern, path):
                found = value(argv) if callable(value) else value
                return json.dumps(found)
        return json.dumps([])


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> Fake:
    found = Fake()
    monkeypatch.setattr(GitHub, "_run", lambda self, args, **kw: found(self, args, **kw))
    return found


def config_toml(**overrides: object) -> JSON:
    body = "[[migrations]]\n" + "".join(
        f"{key} = {json.dumps(value)}\n" for key, value in {**REFINERY, **overrides}.items()
    )
    return {"content": base64.b64encode(body.encode()).decode()}


def pr_row(number: int, labels: Sequence[str] = ("factory", "factory:review")) -> JSON:
    return {
        "number": number,
        "title": f"Pull request {number}",
        "head": {"ref": f"factory/{number}-x"},
        "labels": [{"name": name} for name in labels],
    }


def broken(path: str) -> Callable[[list[str]], JSON]:
    def fail(_argv: list[str]) -> JSON:
        raise GitHubError(f"could not read {path}")

    return fail


def missing(_argv: list[str]) -> JSON:
    raise GitHubNotFoundError("GitHub says that does not exist or you cannot see it.")


def seed(fake: Fake, *, config: JSON | None = None) -> None:
    fake.routes[r"repos/acme/widgets$"] = {"default_branch": "main"}
    fake.routes[r"contents/\.rotisserie/config\.toml"] = config or config_toml()
    fake.routes[r"contents/native/migrate/migrations\?ref=main"] = [
        {"name": name, "type": "file"} for name in main_through(8)
    ]
    fake.routes[r"pulls\?state=open"] = [
        pr_row(10),
        pr_row(11),
        pr_row(12, labels=("someone-else",)),
    ]
    fake.routes[r"pulls/10/files"] = [{"filename": f"{DIRECTORY}/V9__a.sql", "status": "added"}]
    fake.routes[r"pulls/11/files"] = broken("pulls/11/files")
    fake.routes[r"pulls/12/files"] = [{"filename": f"{DIRECTORY}/V9__other.sql", "status": "added"}]


def test_read_discovers_the_adopter_family_from_main_and_degrades_per_pr(
    fake: Fake,
) -> None:
    seed(fake)
    data = json.loads(json.dumps(migrations.read(GitHub(REPO))))
    assert data["default_branch"] == "main" and data["config_note"] == ""
    assert data["families"][0]["name"] == "refinery"
    assert data["families"][0]["main_max"] == 8
    assert data["families"][0]["next_free"] == 10
    pulls = {row["pr"]: row for row in data["pulls"]}
    assert set(pulls) == {10, 11}  # only open factory PRs are scanned
    assert pulls[10]["files"][0]["path"].endswith("V9__a.sql")
    assert "could not read PR #11 files" in str(pulls[11]["error"])
    assert data["collisions"] == []


def test_read_without_a_config_uses_the_default_family_and_says_so(fake: Fake) -> None:
    seed(fake)
    fake.routes[r"contents/\.rotisserie/config\.toml"] = missing
    fake.routes[r"contents/alembic/versions\?ref=main"] = [{"name": "abc123_x.py", "type": "file"}]
    data = json.loads(json.dumps(migrations.read(GitHub(REPO))))
    assert "No .rotisserie/config.toml on main" in str(data["config_note"])
    assert data["families"][0]["name"] == "alembic"
    assert data["families"][0]["main_files"] == ["abc123_x.py"]


def run_cli(monkeypatch: pytest.MonkeyPatch, argv: Sequence[str], fake: Fake) -> tuple[int, str]:
    del monkeypatch
    seed(fake)
    parser = argparse.ArgumentParser()
    commands.add_parser(parser.add_subparsers(dest="command"))
    stdout = io.StringIO()
    code = commands.main(
        parser.parse_args(["factory", *argv]),
        env={"FACTORY_REPO": REPO},
        stdout=stdout,
        clock=Clock(now=lambda: datetime(2026, 12, 9, tzinfo=UTC)),
    )
    return code, stdout.getvalue()


def test_cli_text_and_json(fake: Fake, monkeypatch: pytest.MonkeyPatch) -> None:
    code, out = run_cli(monkeypatch, ["migrations"], fake)
    assert code == 0
    assert "Numbered migrations on main" in out
    assert "Next free for new work: V10" in out
    assert "could not read PR branches" in out
    code, out = run_cli(monkeypatch, ["migrations", "--json"], fake)
    assert code == 0
    data = json.loads(out)
    assert data["command"] == "migrations"
    assert data["families"][0]["next_free"] == 10
    assert data["pulls"][1]["pr"] == 11


def test_cli_unique_family_never_advises_a_v_name(
    fake: Fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed(
        fake,
        config=config_toml(
            version=UNIQUE_PATTERN, increasing=False, fixture_command="make fixtures"
        ),
    )
    fake.routes[r"contents/native/migrate/migrations\?ref=main"] = [
        {"name": name, "type": "file"} for name in [*main_through(24), "U1790000000__earlier.sql"]
    ]
    fake.routes[r"pulls/10/files"] = [
        {"filename": f"{DIRECTORY}/U1790000000__dup.sql", "status": "added"}
    ]
    parser = argparse.ArgumentParser()
    commands.add_parser(parser.add_subparsers(dest="command"))
    stdout = io.StringIO()
    code = commands.main(
        parser.parse_args(["factory", "migrations"]),
        env={"FACTORY_REPO": REPO},
        stdout=stdout,
        clock=Clock(now=lambda: datetime(2026, 12, 9, tzinfo=UTC)),
    )
    out = stdout.getvalue()
    assert code == 0
    assert "Fresh unique number for new work: U" in out
    assert "Next free for new work: V" not in out
    assert "to U" in out and "(U1790000000)" in out
    assert "mint a fresh unique" in out
    assert "make fixtures" in out  # declared fixture_command is shown


def test_both_control_rooms_serve_migrations() -> None:
    assert contract.read_command("migrations", {}) == ["migrations"]
    assert "migrations" in contract.READ_ONLY
    assert CONTROLS["migrations"] == ("read:migrations",)
    ui = (ROOT / "src/rotisserie" / "web_ui.html").read_text() + web_ui_assets.script_text()
    assert 'get("migrations")' in ui and 'id="migrations-read"' in ui
