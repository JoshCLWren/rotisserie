"""Overlay module ownership: repeat installs prune retired modules."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

from tests.test_rotisserie_installer import FACTORY, _adopter, _git


def _run_overlay(repo: Path, tmp_path: Path) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "GITHUB_ENV": str(tmp_path / "github_env"),
           "CARGO_TARGET_DIR": str(FACTORY / "native" / "target")}
    return subprocess.run(
        ["bash", ".rotisserie/runtime/factory/install/overlay.sh", "."],
        cwd=repo, text=True, capture_output=True, env=env,
    )
def test_overlay_prunes_retired_owned_modules_on_reinstall(tmp_path: Path) -> None:
    """Repeat installs remove modules the installer owned but source retired."""
    repo = _adopter(tmp_path)
    runtime = repo / ".rotisserie/runtime/factory/.github/scripts"
    retired_src = runtime / "free-model-factory-worker-primitives/99-retired-dummy.sh"
    retired_src.write_text("retired_dummy_function() { :; }\n", encoding="utf-8")
    assert _run_overlay(repo, tmp_path).returncode == 0
    adopter_module = repo / ".github/scripts/free-model-factory-worker-primitives"
    adopter_module = adopter_module / "99-retired-dummy.sh"
    assert adopter_module.is_file()
    # A user-added file the installer never owned must survive reconciliation.
    user_added = adopter_module.with_name("98-user-added.sh")
    user_added.write_text("# adopter-owned; the installer never shipped it\n", encoding="utf-8")
    _git(repo, "add", ".github/scripts/free-model-factory-worker-primitives/98-user-added.sh")
    _git(repo, "-c", "user.email=t@example.com", "-c", "user.name=t", "commit", "-qm", "user module")
    retired_src.unlink()
    assert _run_overlay(repo, tmp_path).returncode == 0
    assert not adopter_module.exists()
    assert user_added.is_file()
    probe_env = {**os.environ, "FACTORY_WORKER": "1", "FACTORY_SOURCE": "nvidia",
                 "FACTORY_MODEL": "x", "FACTORY_RUNTIME_MODEL": "nvidia/x",
                 "GITHUB_REPOSITORY": "o/r"}
    probe = subprocess.run(
        ["bash", "-c",
         "source <(sed '/^ensure_owner_label$/,$d' "
         ".github/scripts/free-model-factory-worker-primitives.sh); "
         "declare -F retired_dummy_function >/dev/null && echo PRESENT || echo ABSENT"],
        cwd=repo, env=probe_env, text=True, capture_output=True,
    )
    assert probe.returncode == 0, probe.stderr
    assert "ABSENT" in probe.stdout
def _tree_snapshot(repo: Path) -> dict[str, str]:
    import hashlib
    paths = [p for p in repo.rglob("*") if p.is_file() and ".git" not in p.relative_to(repo).parts]
    paths += [repo / ".git/info/overlay-modules.txt", repo / ".git/info/exclude"]
    return {str(p.relative_to(repo)): hashlib.sha256(p.read_bytes()).hexdigest() for p in paths}
def test_overlay_refuses_before_touching_destination_on_tracked_conflicts(tmp_path: Path) -> None:
    """Preflight: tracked conflicts refuse before any copy, prune, or record change."""
    repo = _adopter(tmp_path)
    runtime = repo / ".rotisserie/runtime/factory/.github/scripts/free-model-factory-worker-primitives"
    for name in ("99-retired-a.sh", "98-retired-b.sh", "97-tracked-conflict.sh"):
        (runtime / name).write_text(f"{name}() {{ :; }}\n", encoding="utf-8")
    assert _run_overlay(repo, tmp_path).returncode == 0
    tracked = repo / ".github/scripts/free-model-factory-worker-primitives/97-tracked-conflict.sh"
    _git(repo, "add", "-f", ".github/scripts/free-model-factory-worker-primitives/97-tracked-conflict.sh")
    _git(repo, "-c", "user.email=t@example.com", "-c", "user.name=t", "commit", "-qm", "adopted module")
    for name in ("99-retired-a.sh", "98-retired-b.sh", "97-tracked-conflict.sh"):
        (runtime / name).unlink()
    before = _tree_snapshot(repo)
    result = _run_overlay(repo, tmp_path)
    assert result.returncode == 1
    assert ".github/scripts/free-model-factory-worker-primitives/97-tracked-conflict.sh" in result.stderr
    assert _tree_snapshot(repo) == before
def test_overlay_record_publishes_only_after_verified_install(tmp_path: Path) -> None:
    """A failed install must leave the previous successful record byte-identical."""
    repo = _adopter(tmp_path)
    assert _run_overlay(repo, tmp_path).returncode == 0
    record = repo / ".git/info/overlay-modules.txt"
    published = record.read_bytes()
    runtime = repo / ".rotisserie/runtime/factory/.github/scripts/free-model-factory-worker"
    (runtime / "99-new-dummy.sh").write_text("# shipped by the failing install\n", encoding="utf-8")
    # Force the final visibility verification to fail with an untracked file.
    junk = repo / ".github/scripts/zz-visible-junk.txt"
    junk.write_text("junk\n", encoding="utf-8")
    result = _run_overlay(repo, tmp_path)
    assert result.returncode == 1
    assert "visible to git" in result.stderr
    assert record.read_bytes() == published
    # Third install after upstream removes the copied-but-unrecorded module:
    # the leftover must be pruned, and the record returns to the A bytes.
    junk.unlink()
    (runtime / "99-new-dummy.sh").unlink()
    assert _run_overlay(repo, tmp_path).returncode == 0
    assert not (repo / ".github/scripts/free-model-factory-worker/99-new-dummy.sh").exists()
    assert record.read_bytes() == published
def test_overlay_leftover_scan_spares_unrelated_untracked_files(tmp_path: Path) -> None:
    """Cleanup covers overlay-owned module dirs only; unrelated untracked work survives."""
    repo = _adopter(tmp_path)
    assert _run_overlay(repo, tmp_path).returncode == 0
    unrelated = repo / ".github/scripts/adopter-tools/local-note.sh"
    unrelated.parent.mkdir(parents=True)
    unrelated.write_text("# adopter-local, untracked, unrelated stem\n", encoding="utf-8")
    with (repo / ".git/info/exclude").open("a", encoding="utf-8") as fh:
        fh.write("/.github/scripts/adopter-tools/\n")
    assert _run_overlay(repo, tmp_path).returncode == 0
    assert unrelated.is_file()


def test_overlay_first_install_refusal_leaves_exclude_and_record_untouched(tmp_path: Path) -> None:
    """A refused first install appends nothing to .git/info/exclude and creates no record."""
    repo = _adopter(tmp_path)
    tracked = repo / ".github/scripts/free-model-factory-worker-primitives/01-claim.sh"
    tracked.parent.mkdir(parents=True)
    tracked.write_text("adopter copy\n")
    _git(repo, "add", ".github")
    _git(repo, "-c", "user.email=t@example.com", "-c", "user.name=t", "commit", "-qm", "old factory")
    exclude = repo / ".git/info/exclude"
    before = exclude.read_bytes()
    result = _run_overlay(repo, tmp_path)
    assert result.returncode == 1
    assert ".github/scripts/free-model-factory-worker-primitives/01-claim.sh" in result.stderr
    assert tracked.read_text() == "adopter copy\n"
    assert exclude.read_bytes() == before
    assert not (repo / ".git/info/overlay-modules.txt").exists()
