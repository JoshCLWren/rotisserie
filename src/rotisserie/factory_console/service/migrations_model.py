"""Numbered-migration allocation model: families, claims, collisions, suggestions.

Two factory pull requests can each add ``V9__x.sql`` while main has only
``V8``. This module is the pure half of ``baste migrations``: it validates
the adopter's declared ``[[migrations]]`` families (the same tables
``factory_migration_families`` validates in the migration lane) and, for
one snapshot of main's files and open PR claims, computes every collision
and the renumber target for each colliding PR. No GitHub, no writes.

Scheme comes from the family's declared pattern: a pattern that admits a
``U`` prefix is a unique-number family (refinery unversioned migrations,
e.g. ``U<epoch-seconds>__slug.sql`` — mint a fresh number above every
existing claim, never a sequential ``V``); any other ordered pattern is a
sequential family (take the next free number above every claim). Refinery
matches applied migrations to files *by number regardless of prefix*, so a
``U`` and a ``V`` file with the same number are the same claim here too:
duplicate numbers collide across prefixes.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass

from rotisserie.factory_console.service.migrations_families import Family

MAX_OPEN_PRS = 100
MAX_FILES_PER_PR = 100
CONTENTS_LIMIT = 1000


@dataclass(frozen=True)
class Claim:
    """One migration-family file a pull request touches."""

    family: str
    path: str
    status: str
    version: int | None

    @property
    def filename(self) -> str:
        return self.path.rsplit("/", 1)[-1]

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


@dataclass(frozen=True)
class PullInput:
    pr: int
    title: str = ""
    branch: str = ""
    claims: tuple[Claim, ...] = ()
    error: str = ""
    notes: tuple[str, ...] = ()


@dataclass(frozen=True)
class Collision:
    family: str
    version: int | None
    kind: str  # main | pr | duplicate | below-main-top | main-duplicate
    text: str
    holders: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, object]:
        data = asdict(self)
        data["holders"] = list(self.holders)
        return data


@dataclass(frozen=True)
class Suggestion:
    pr: int
    family: str
    path: str
    from_version: int
    to_version: int
    prefix: str = ""

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


@dataclass(frozen=True)
class FamilyView:
    name: str
    directory: str
    version_pattern: str | None
    increasing: bool
    fixture_command: str
    ordered: bool
    main_files: tuple[str, ...]
    main_versions: tuple[int, ...]
    main_max: int | None
    next_free: int | None
    listing_note: str = ""
    scheme: str = "sequential"
    prefix: str = "V"

    def to_dict(self) -> dict[str, object]:
        data = asdict(self)
        data["main_files"] = list(self.main_files)
        data["main_versions"] = list(self.main_versions)
        return data


@dataclass(frozen=True)
class PullView:
    pr: int
    title: str
    branch: str
    files: tuple[Claim, ...]
    collisions: tuple[str, ...] = ()
    suggestions: tuple[Suggestion, ...] = ()
    error: str = ""
    notes: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, object]:
        return {
            "pr": self.pr,
            "title": self.title,
            "branch": self.branch,
            "files": [claim.to_dict() for claim in self.files],
            "collisions": list(self.collisions),
            "suggestions": [item.to_dict() for item in self.suggestions],
            "error": self.error or None,
            "notes": list(self.notes),
        }


@dataclass(frozen=True)
class Report:
    default_branch: str
    config_note: str
    families: tuple[FamilyView, ...]
    pulls: tuple[PullView, ...]
    collisions: tuple[Collision, ...]
    suggestions: tuple[Suggestion, ...]
    notes: tuple[str, ...] = ()
    open_prs: int = 0
    truncated: bool = False

    def to_dict(self) -> dict[str, object]:
        data = asdict(self)
        data["families"] = [family.to_dict() for family in self.families]
        data["pulls"] = [pull.to_dict() for pull in self.pulls]
        data["collisions"] = [item.to_dict() for item in self.collisions]
        data["suggestions"] = [item.to_dict() for item in self.suggestions]
        data["notes"] = list(self.notes)
        return data


def _holder_main(path: str) -> str:
    return f"main:{path}"


def _holder_pr(number: int, path: str) -> str:
    return f"pr:{number}:{path}"


def analyze(
    families: Sequence[Family],
    main_names: Mapping[str, Iterable[str]],
    pulls: Sequence[PullInput],
    *,
    default_branch: str = "main",
    config_note: str = "",
    incomplete: frozenset[str] = frozenset(),
    listing_notes: Mapping[str, str] | None = None,
    notes: Sequence[str] = (),
    open_prs: int = 0,
    truncated: bool = False,
    now_epoch: int = 0,
) -> Report:
    """Collisions and renumber suggestions for one snapshot (pure; no GitHub)."""
    notes_by_family = dict(listing_notes or {})
    views: list[FamilyView] = []
    collisions: list[Collision] = []
    main_by_family: dict[str, dict[int, list[str]]] = {}
    for family in families:
        names = list(main_names.get(family.name, ()))
        if family.version_pattern is None:
            views.append(
                FamilyView(
                    family.name,
                    family.directory,
                    None,
                    family.increasing,
                    family.fixture_command,
                    False,
                    tuple(sorted(names)),
                    (),
                    None,
                    None,
                    notes_by_family.get(family.name, ""),
                )
            )
            main_by_family[family.name] = {}
            continue
        by_version: dict[int, list[str]] = defaultdict(list)
        unversioned: list[str] = []
        for name in names:
            version = family.version_of(name)
            if version is None:
                unversioned.append(name)
            else:
                by_version[version].append(family.directory + name)
        for version in sorted(by_version):
            if len(by_version[version]) > 1:
                holders = tuple(_holder_main(path) for path in sorted(by_version[version]))
                collisions.append(
                    Collision(
                        family.name,
                        version,
                        "main-duplicate",
                        f"{family.name} version {version} is used {len(holders)} times on "
                        f"{default_branch}: {', '.join(holders)}",
                        holders,
                    )
                )
        ordered_names = [
            name
            for version in sorted(by_version)
            for name in sorted(name.removeprefix(family.directory) for name in by_version[version])
        ]
        main_by_family[family.name] = {v: sorted(paths) for v, paths in by_version.items()}
        views.append(
            FamilyView(
                family.name,
                family.directory,
                family.version_pattern,
                family.increasing,
                family.fixture_command,
                True,
                tuple([*ordered_names, *sorted(unversioned)]),
                tuple(sorted(by_version)),
                max(by_version, default=None),
                None,
                notes_by_family.get(family.name, ""),
            )
        )

    # Every version an added file claims, per family, with its holders.
    claimed: dict[str, dict[int, list[tuple[int, str]]]] = defaultdict(lambda: defaultdict(list))
    for pull in pulls:
        for claim in pull.claims:
            if claim.version is not None and claim.status == "added":
                claimed[claim.family][claim.version].append((pull.pr, claim.path))

    pull_texts: dict[int, list[str]] = defaultdict(list)
    colliding: list[tuple[int, str, str, int]] = []  # (pr, family, path, version)
    for family in families:
        if family.version_pattern is None:
            continue
        main_versions = main_by_family[family.name]
        main_max = max(main_versions, default=0)
        for version in sorted(claimed.get(family.name, {})):
            claimants = claimed[family.name][version]
            main_holders = [_holder_main(path) for path in main_versions.get(version, [])]
            texts: list[str] = []
            if main_holders:
                all_holders = tuple(main_holders + [_holder_pr(n, p) for n, p in claimants])
                kind = "main"
                texts.append(
                    f"{family.name} version {version} is already on {default_branch} and "
                    f"claimed by {', '.join(f'PR #{n}' for n, _ in claimants)}: "
                    f"{', '.join(all_holders)}"
                )
            elif len(claimants) > 1:
                all_holders = tuple(_holder_pr(n, p) for n, p in claimants)
                kind = "pr" if len({n for n, _ in claimants}) > 1 else "duplicate"
                texts.append(
                    f"{family.name} version {version} is claimed more than once: "
                    f"{', '.join(all_holders)}"
                )
            elif family.increasing and version <= main_max:
                all_holders = (_holder_main(main_versions[main_max][0]),) + tuple(
                    _holder_pr(n, p) for n, p in claimants
                )
                kind = "below-main-top"
                texts.append(
                    f"{family.name} version {version} is not above {default_branch}'s "
                    f"version {main_max} and this family is increasing: {', '.join(all_holders)}"
                )
            else:
                continue
            collisions.append(Collision(family.name, version, kind, texts[0], all_holders))
            for number, path in claimants:
                pull_texts[number].append(texts[0])
                colliding.append((number, family.name, path, version))

    suggestions = _suggest(
        families, main_by_family, claimed, colliding, frozenset(incomplete), now_epoch
    )
    by_family = {family.name: family for family in families}
    views = [
        FamilyView(
            view.name,
            view.directory,
            view.version_pattern,
            view.increasing,
            view.fixture_command,
            view.ordered,
            view.main_files,
            view.main_versions,
            view.main_max,
            _next_free(
                view, main_by_family, claimed, incomplete, now_epoch, by_family[view.name].scheme
            )
            if view.ordered
            else None,
            view.listing_note,
            by_family[view.name].scheme,
            by_family[view.name].new_prefix,
        )
        for view in views
    ]
    by_pr: dict[int, list[Suggestion]] = defaultdict(list)
    for item in suggestions:
        by_pr[item.pr].append(item)
    pull_views = tuple(
        PullView(
            pull.pr,
            pull.title,
            pull.branch,
            pull.claims,
            tuple(pull_texts.get(pull.pr, ())),
            tuple(by_pr.get(pull.pr, ())),
            pull.error,
            _pull_notes(pull, families),
        )
        for pull in sorted(pulls, key=lambda item: item.pr)
    )
    return Report(
        default_branch=default_branch,
        config_note=config_note,
        families=tuple(views),
        pulls=pull_views,
        collisions=tuple(sorted(collisions, key=lambda item: (item.family, item.version or 0))),
        suggestions=tuple(suggestions),
        notes=tuple(notes),
        open_prs=open_prs,
        truncated=truncated,
    )


def _next_free(
    view: FamilyView,
    main_by_family: Mapping[str, Mapping[int, list[str]]],
    claimed: Mapping[str, Mapping[int, list[tuple[int, str]]]],
    incomplete: frozenset[str],
    now_epoch: int = 0,
    scheme: str = "sequential",
) -> int | None:
    """Scheme-aware suggestion for new work.

    Sequential families take the first number above every claim. Unique
    families mint a fresh epoch-style number: now-based, and strictly
    greater than any existing number so a dependent migration still
    orders after what it depends on.
    """
    if view.name in incomplete:
        return None
    taken = set(main_by_family.get(view.name, {})) | set(claimed.get(view.name, {}))
    above = max(taken, default=0) + 1
    return max(now_epoch, above) if scheme == "unique" else above


def _file_prefix(path: str, fallback: str) -> str:
    stem = path.rsplit("/", 1)[-1]
    return stem[0] if len(stem) > 1 and stem[0] in "VU" and stem[1].isdigit() else fallback


def _suggest(
    families: Sequence[Family],
    main_by_family: Mapping[str, Mapping[int, list[str]]],
    claimed: Mapping[str, Mapping[int, list[tuple[int, str]]]],
    colliding: Sequence[tuple[int, str, str, int]],
    incomplete: frozenset[str],
    now_epoch: int = 0,
) -> tuple[Suggestion, ...]:
    """Allocate above every taken version, lowest PR number first per family.

    Unique families allocate a fresh epoch-style number (now-based,
    strictly above every taken number) under the family's ``U`` prefix —
    never a ``V`` name, however the colliding file was named. Sequential
    families allocate the next free integer under the file's own prefix.
    """
    reserved: dict[str, set[int]] = {
        family.name: set(main_by_family.get(family.name, {})) | set(claimed.get(family.name, {}))
        for family in families
        if family.version_pattern is not None
    }
    found: list[Suggestion] = []
    for number, family_name, path, version in sorted(colliding):
        if family_name in incomplete:
            continue
        taken = reserved[family_name]
        # The lowest-numbered claimant of a contended version keeps it when
        # it is free on main and above the increasing top; later ones move.
        holders = sorted(claimed[family_name][version])
        main_versions = main_by_family.get(family_name, {})
        top = max(main_versions, default=0)
        family = next(item for item in families if item.name == family_name)
        if (
            (number, path) == holders[0]
            and version not in main_versions
            and not (family.increasing and version <= top)
        ):
            continue
        above = max(taken, default=0) + 1
        target = max(now_epoch, above) if family.scheme == "unique" else above
        taken.add(target)
        prefix = (
            family.new_prefix
            if family.scheme == "unique"
            else _file_prefix(path, family.new_prefix)
        )
        found.append(Suggestion(number, family_name, path, version, target, prefix))
    return tuple(found)


def _pull_notes(pull: PullInput, families: Sequence[Family]) -> tuple[str, ...]:
    by_name = {family.name: family for family in families}
    found = list(pull.notes)
    for claim in pull.claims:
        family = by_name.get(claim.family)
        if family is None or family.version_pattern is None:
            continue
        if claim.version is None:
            found.append(f"{claim.path} does not match the {family.name} version pattern")
        elif claim.status != "added":
            found.append(
                f"{claim.path} ({claim.status or 'changed'}) is not an added migration; "
                "the merge gate will ask for a new file instead"
            )
    return tuple(dict.fromkeys(found))
