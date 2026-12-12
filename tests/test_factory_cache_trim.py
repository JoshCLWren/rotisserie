"""Shared cargo target cache trimming, run against temporary directory trees."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from rotisserie.factory_console.service import cache_trim
from rotisserie.factory_console.service.cache_trim import (
    BuildUse,
    CacheTrimConfigError,
    ProcBuilds,
    Trimmer,
    TrimSettings,
)

NOW = 2_000_000_000.0
HOUR = 3600.0
IDLE_HOURS = 72.0


class Builds:
    def __init__(self, use: BuildUse | None = None) -> None:
        self.use = use or BuildUse()

    def in_use(self) -> BuildUse:
        return self.use


def age(path: Path, hours: float) -> Path:
    stamp = NOW - hours * HOUR
    os.utime(path, (stamp, stamp), follow_symlinks=False)
    return path


def write(path: Path, size: int = 4096, hours: float = 0.0) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)
    return age(path, hours)


def profile(root: Path, *parts: str) -> Path:
    directory = root.joinpath(*parts)
    (directory / "deps").mkdir(parents=True, exist_ok=True)
    (directory / ".fingerprint").mkdir(exist_ok=True)
    return directory


def trimmer(root: Path, builds: Builds | None = None) -> Trimmer:
    settings = TrimSettings((str(root),), IDLE_HOURS)
    return Trimmer(settings, builds or Builds(), lambda: NOW)


def test_stale_deps_go_and_fresh_ones_stay(tmp_path: Path) -> None:
    root = tmp_path / "cache"
    debug = profile(root, "comic-pile", "debug")
    stale = write(debug / "deps" / "libold.rlib", hours=IDLE_HOURS + 1)
    edge = write(debug / "deps" / "libedge.rlib", hours=IDLE_HOURS)
    fresh = write(debug / "deps" / "libnew.rlib", hours=IDLE_HOURS - 1)
    read_lately = write(debug / "deps" / "libread.rlib", hours=IDLE_HOURS + 50)
    stamp = NOW - HOUR
    os.utime(read_lately, (stamp, NOW - (IDLE_HOURS + 50) * HOUR))

    tool = trimmer(root)
    results = tool.trim(tool.plan())

    assert not stale.exists() and not edge.exists()
    assert fresh.exists() and read_lately.exists()
    assert {result.path for result in results if result.ok} == {str(stale), str(edge)}
    assert cache_trim.reclaimed(results) > 0


def test_incremental_and_examples_go_whole_whatever_their_age(tmp_path: Path) -> None:
    root = tmp_path / "cache"
    release = profile(root, "release")
    write(release / "incremental" / "crate-abc" / "s-1.bin", hours=0)
    write(release / "examples" / "demo", hours=0)
    kept = write(release / "build" / "out.txt", hours=IDLE_HOURS + 9)

    tool = trimmer(root)
    plan = tool.plan()
    assert {item.kind for item in plan.candidates} == {"incremental", "examples"}
    assert plan.total == sum(item.size for item in plan.candidates) > 0
    tool.trim(plan)

    assert not (release / "incremental").exists()
    assert not (release / "examples").exists()
    assert kept.exists()


def test_plan_alone_deletes_nothing(tmp_path: Path) -> None:
    root = tmp_path / "cache"
    debug = profile(root, "debug")
    stale = write(debug / "deps" / "libold.rlib", hours=IDLE_HOURS + 1)
    write(debug / "incremental" / "x", hours=0)

    plan = trimmer(root).plan()

    assert plan.candidates
    assert stale.exists() and (debug / "incremental" / "x").exists()


def test_live_build_using_the_cache_is_skipped_and_reported(tmp_path: Path) -> None:
    root = tmp_path / "cache"
    shared = profile(root, "comic-pile", "debug")
    other = profile(root, "other", "debug")
    stale = write(shared / "deps" / "libold.rlib", hours=IDLE_HOURS + 1)
    elsewhere = write(other / "deps" / "libold.rlib", hours=IDLE_HOURS + 1)
    use = BuildUse(targets=(root / "comic-pile",))

    tool = trimmer(root, Builds(use))
    plan = tool.plan()
    tool.trim(plan)

    assert stale.exists()
    assert not elsewhere.exists()
    assert [skip.cache for skip in plan.skipped] == [str(shared)]
    assert "cargo or rustc" in plan.skipped[0].reason


def test_build_started_after_the_scan_stops_the_deletion(tmp_path: Path) -> None:
    root = tmp_path / "cache"
    debug = profile(root, "debug")
    stale = write(debug / "deps" / "libold.rlib", hours=IDLE_HOURS + 1)
    builds = Builds()
    tool = trimmer(root, builds)
    plan = tool.plan()

    builds.use = BuildUse(open_paths=(debug / "deps",))
    results = tool.trim(plan)

    assert stale.exists()
    assert [result.ok for result in results] == [False]


def test_unreadable_build_process_blocks_every_cache(tmp_path: Path) -> None:
    root = tmp_path / "cache"
    debug = profile(root, "debug")
    stale = write(debug / "deps" / "libold.rlib", hours=IDLE_HOURS + 1)

    tool = trimmer(root, Builds(BuildUse(unknown=True)))
    plan = tool.plan()
    tool.trim(plan)

    assert plan.candidates == ()
    assert stale.exists()


def test_symlinked_entries_and_escaping_links_are_never_followed(tmp_path: Path) -> None:
    root = tmp_path / "cache"
    outside = tmp_path / "outside"
    victim = write(outside / "precious.txt", hours=IDLE_HOURS + 100)
    debug = profile(root, "debug")
    (debug / "incremental").symlink_to(outside)
    link = debug / "deps" / "liblink.rlib"
    link.symlink_to(victim)
    age(debug / "deps", IDLE_HOURS + 100)
    (root / "escape").symlink_to(outside, target_is_directory=True)

    tool = trimmer(root)
    plan = tool.plan()
    tool.trim(plan)

    assert victim.exists()
    assert all(not item.path.startswith(str(outside)) for item in plan.candidates)
    assert (debug / "incremental").is_symlink()
    assert link.is_symlink()


def test_a_candidate_outside_the_roots_is_refused(tmp_path: Path) -> None:
    root = tmp_path / "cache"
    profile(root, "debug")
    stray = write(tmp_path / "elsewhere" / "libold.rlib", hours=IDLE_HOURS + 1)
    forged = cache_trim.TrimPlan(
        (cache_trim.Candidate("deps", str(stray), 10, str(root / "debug"), str(root)),), ()
    )

    results = trimmer(root).trim(forged)

    assert stray.exists()
    assert [result.text for result in results] == ["outside the configured roots"]


def test_directories_with_no_cargo_layout_are_left_alone(tmp_path: Path) -> None:
    root = tmp_path / "cache"
    bystander = write(root / "notes" / "deps" / "old.txt", hours=IDLE_HOURS + 100)
    write(root / "notes" / "incremental" / "x", hours=IDLE_HOURS + 100)

    plan = trimmer(root).plan()

    assert plan.candidates == ()
    assert bystander.exists()


def test_zero_idle_hours_takes_every_deps_artifact(tmp_path: Path) -> None:
    root = tmp_path / "cache"
    debug = profile(root, "debug")
    artifact = write(debug / "deps" / "libnow.rlib", hours=0)
    settings = TrimSettings((str(root),), 0.0)

    tool = Trimmer(settings, Builds(), lambda: NOW)
    tool.trim(tool.plan())

    assert not artifact.exists()


def test_a_directory_in_deps_is_judged_by_its_newest_file(tmp_path: Path) -> None:
    root = tmp_path / "cache"
    debug = profile(root, "debug")
    old = write(debug / "deps" / "old.dSYM" / "a", hours=IDLE_HOURS + 5)
    age(old.parent, IDLE_HOURS + 5)
    busy = write(debug / "deps" / "busy.dSYM" / "a", hours=IDLE_HOURS + 5)
    write(busy.parent / "b", hours=1)
    age(busy.parent, IDLE_HOURS + 5)

    tool = trimmer(root)
    tool.trim(tool.plan())

    assert not old.parent.exists()
    assert busy.exists()


def write_proc(proc: Path, pid: int, comm: str, *, environ: bytes | None, cwd: str = "/") -> None:
    entry = proc / str(pid)
    (entry / "fd").mkdir(parents=True)
    (entry / "comm").write_text(comm + "\n")
    (entry / "cwd").symlink_to(cwd)
    if environ is not None:
        (entry / "environ").write_bytes(environ)


def test_proc_reader_finds_target_dirs_of_cargo_and_rustc_only(tmp_path: Path) -> None:
    proc = tmp_path / "proc"
    write_proc(proc, 11, "cargo", environ=b"A=1\0CARGO_TARGET_DIR=/cache/shared\0")
    write_proc(proc, 12, "rustc", environ=b"CARGO_TARGET_DIR=/cache/other\0", cwd="/work/tree")
    write_proc(proc, 13, "bash", environ=b"CARGO_TARGET_DIR=/cache/not-a-build\0")
    (proc / "self").mkdir()

    use = ProcBuilds(proc).in_use()

    assert use.targets == (Path("/cache/other"), Path("/cache/shared"))
    assert use.open_paths == (Path("/"), Path("/work/tree"))
    assert not use.unknown
    assert use.holds(Path("/cache/shared/debug"))
    assert not use.holds(Path("/cache/unrelated/debug"))


def test_proc_reader_fails_closed_without_an_environment(tmp_path: Path) -> None:
    proc = tmp_path / "proc"
    write_proc(proc, 21, "cargo-clippy", environ=None)

    use = ProcBuilds(proc).in_use()

    assert use.unknown and use.holds(Path("/anything"))
    assert ProcBuilds(tmp_path / "missing").in_use().unknown


def test_working_directory_holds_only_what_it_is_inside(tmp_path: Path) -> None:
    use = BuildUse(open_paths=(Path("/"),))

    assert not use.holds(tmp_path)
    assert BuildUse(open_paths=(tmp_path / "debug" / "deps",)).holds(tmp_path / "debug")
    assert not BuildUse(open_paths=(tmp_path,)).holds(tmp_path / "debug")


def test_settings_come_from_the_disk_table(tmp_path: Path) -> None:
    config = tmp_path / "disk.toml"
    config.write_text('[disk]\ntarget_roots = ["/a/b", "/c/*"]\nidle_hours = 6\nvolumes = ["/"]\n')

    settings = cache_trim.load_settings(config)

    assert settings == TrimSettings(("/a/b", "/c/*"), 6.0)


@pytest.mark.parametrize(
    "text",
    [
        "[disk]\nidle_hours = 2\n",
        '[disk]\ntarget_roots = ["rel"]\nidle_hours = 2\n',
        '[disk]\ntarget_roots = ["/a"]\n',
        '[disk]\ntarget_roots = ["/a"]\nidle_hours = -1\n',
        '[disk]\ntarget_roots = ["/a"]\nidle_hours = true\n',
        "[other]\nx = 1\n",
        "not = [toml",
    ],
)
def test_bad_settings_are_refused(tmp_path: Path, text: str) -> None:
    config = tmp_path / "disk.toml"
    config.write_text(text)

    with pytest.raises(CacheTrimConfigError):
        cache_trim.load_settings(config)

    with pytest.raises(CacheTrimConfigError):
        cache_trim.load_settings(tmp_path / "missing.toml")


def test_glob_roots_expand_to_directories_only(tmp_path: Path) -> None:
    (tmp_path / "one").mkdir()
    (tmp_path / "two").mkdir()
    (tmp_path / "file").write_text("x")
    debug = profile(tmp_path / "one", "debug")
    stale = write(debug / "deps" / "libold.rlib", hours=IDLE_HOURS + 1)
    settings = TrimSettings((str(tmp_path / "*"),), IDLE_HOURS)

    tool = Trimmer(settings, Builds(), lambda: NOW)
    tool.trim(tool.plan())

    assert not stale.exists()
