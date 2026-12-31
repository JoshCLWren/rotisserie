"""Checkpoint snapshots must never resurrect deletions made on main.

Regression coverage for the stale-base resurrection bug: the writer seeded
its private index from the worker's (possibly stale) base and ran a
whole-tree ``git add -A``, so a snapshot could re-add files main had
deleted since dispatch and sweep unrelated generated files. The writer now
snapshots only paths changed versus the merge-base with current
``origin/main``, applied onto a seed from canonical current main, and
publishes that patch from any base (no currency gate): a stale base is
harmless because untouched paths are never carried in the patch.
"""
from __future__ import annotations

import os
import shutil
import signal
import subprocess
import time
from pathlib import Path

CHECKPOINT = Path(__file__).resolve().parents[1] / '.github/scripts/factory-work-checkpoint.sh'


def git(cwd: Path, *args: str) -> str:
    result = subprocess.run(['git', *args], cwd=cwd, check=True, text=True, capture_output=True)
    return result.stdout.strip()


def repo(tmp_path: Path) -> Path:
    remote, work = tmp_path / 'remote.git', tmp_path / 'work'
    git(tmp_path, 'init', '--bare', '-b', 'main', str(remote))
    work.mkdir()
    git(work, 'init', '-b', 'main')
    git(work, 'config', 'user.name', 'Checkpoint Test')
    git(work, 'config', 'user.email', 'checkpoint@example.test')
    (work / '.gitignore').write_text('.env\n')
    (work / 'tracked.rs').write_text('fn original() {}\n')
    git(work, 'add', '.')
    git(work, 'commit', '-m', 'base')
    git(work, 'remote', 'add', 'origin', str(remote))
    git(work, 'push', 'origin', 'main')
    git(work, 'switch', '-c', 'factory/42-123-test')
    return work


def start(work: Path, *, run_id: str = '123456') -> subprocess.Popen[str]:
    env = {
        **os.environ, 'FACTORY_CHECKPOINT_INTERVAL_SECONDS': '1',
        'FACTORY_CHECKPOINT_MODEL': 'provider/Exact.Model:free',
        'FACTORY_CHECKPOINT_RUNTIME_MODEL': 'runtime/Exact.Model:free',
        'FACTORY_CHECKPOINT_SOURCE': 'openrouter-free',
        'FACTORY_CHECKPOINT_ISSUE': '',
        'TRUSTED_CHECKPOINT_HANDOFF': '',
        'GITHUB_REPOSITORY': 'test/checkpoint',
    }
    return subprocess.Popen(
        ['bash', str(CHECKPOINT), 'issue', '123', '42', run_id],
        cwd=work, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )


def remote_ref(work: Path, run_id: str = '123456') -> str:
    ref = f'refs/heads/factory/work-checkpoints/issue-123/provider-exact-model-free/{run_id}'
    response = git(work, 'ls-remote', '--heads', 'origin', ref)
    return response.split()[0] if response else ''


def wait_for_ref(work: Path, *, run_id: str = '123456') -> str:
    for _ in range(60):
        sha = remote_ref(work, run_id)
        if sha:
            return sha
        time.sleep(.1)
    raise AssertionError('model work was not durably committed to remote checkpoint')


def wait_for_ref_change(work: Path, previous: str, *, run_id: str = '123456') -> str:
    for _ in range(60):
        sha = remote_ref(work, run_id)
        if sha and sha != previous:
            return sha
        time.sleep(.1)
    raise AssertionError('checkpoint did not advance to a new remote commit')


def stop_capture(proc: subprocess.Popen[str]) -> str:
    if proc.poll() is None:
        proc.send_signal(signal.SIGUSR1)
    _, error = proc.communicate(timeout=10)
    assert proc.returncode == 0, error
    return error


def advance_main(
    tmp_path: Path,
    work: Path,
    *,
    delete: tuple[str, ...] = (),
    updates: dict[str, str] | None = None,
) -> None:
    """Apply deletions/updates on main from a second clone, then push."""
    other = tmp_path / 'other'
    git(tmp_path, 'clone', '--quiet', git(work, 'remote', 'get-url', 'origin'), str(other))
    git(other, 'config', 'user.name', 'Checkpoint Test')
    git(other, 'config', 'user.email', 'checkpoint@example.test')
    git(other, 'switch', '-q', 'main')
    for name in delete:
        git(other, 'rm', '-q', name)
    for name, content in (updates or {}).items():
        (other / name).write_text(content)
    git(other, 'add', '-A')
    git(other, 'commit', '-qm', 'advance main')
    git(other, 'push', '-q', 'origin', 'main')


def stale_branchpoint_repo(tmp_path: Path) -> Path:
    """Worker branch based on a main that has doomed.txt and shared.txt v1."""
    work = repo(tmp_path)
    git(work, 'switch', 'main')
    (work / 'doomed.txt').write_text('deleted on main\n')
    (work / 'shared.txt').write_text('main v1\n')
    git(work, 'add', 'doomed.txt', 'shared.txt')
    git(work, 'commit', '-m', 'add doomed and shared')
    git(work, 'push', '-q', 'origin', 'main')
    git(work, 'switch', '-C', 'factory/42-123-test', 'main')
    return work


def test_stale_base_checkpoint_publishes_changed_paths_without_resurrection(tmp_path: Path) -> None:
    """Main deletes a file and updates another after the branch point: the
    stale-base checkpoint must publish successfully with only the worker's
    changed paths -- the deleted file stays absent and the untouched file
    carries main's newer bytes -- and after an explicit rebase onto current
    main the published snapshot still contains the worker edit without
    resurrecting the deleted file."""
    work = stale_branchpoint_repo(tmp_path)
    advance_main(tmp_path, work, delete=('doomed.txt',), updates={'shared.txt': 'main v2\n'})
    (work / 'tracked.rs').write_text('fn edited() {}\n')
    proc = start(work)
    try:
        sha = wait_for_ref(work)
        paths = git(work, 'ls-tree', '-r', '--name-only', sha).splitlines()
        assert 'doomed.txt' not in paths, 'main-deleted file must not resurrect'
        assert git(work, 'show', f'{sha}:tracked.rs') == 'fn edited() {}'
        assert git(work, 'show', f'{sha}:shared.txt') == 'main v2'
        git(work, 'commit', '-qam', 'worker edit')
        git(work, 'fetch', '--quiet', 'origin')
        git(work, 'rebase', 'origin/main')
        (work / 'tracked.rs').write_text('fn rebased() {}\n')
        sha = wait_for_ref_change(work, sha)
        paths = git(work, 'ls-tree', '-r', '--name-only', sha).splitlines()
        assert 'doomed.txt' not in paths, 'main-deleted file must not resurrect after rebase'
        assert git(work, 'show', f'{sha}:tracked.rs') == 'fn rebased() {}'
        assert git(work, 'show', f'{sha}:shared.txt') == 'main v2'
        error = stop_capture(proc)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
    assert error == ''


def test_both_sides_delete_same_file_publishes_without_pathspec_death(tmp_path: Path) -> None:
    """Worker and main both delete doomed.txt after the branch point: the
    path is in changed-paths but in neither the seed nor the worktree, so
    feeding it to the batched add used to die with `fatal: pathspec ...
    did not match any files` on every tick, killing all later checkpoints.
    It is now a no-op: the checkpoint publishes (including a second,
    unrelated edit afterwards) and the file stays absent."""
    work = stale_branchpoint_repo(tmp_path)
    advance_main(tmp_path, work, delete=('doomed.txt',), updates={'shared.txt': 'main v2\n'})
    git(work, 'rm', '-q', 'doomed.txt')
    (work / 'tracked.rs').write_text('fn edited() {}\n')
    proc = start(work)
    try:
        sha = wait_for_ref(work)
        paths = git(work, 'ls-tree', '-r', '--name-only', sha).splitlines()
        assert 'doomed.txt' not in paths, 'both-deleted file must stay absent'
        assert git(work, 'show', f'{sha}:tracked.rs') == 'fn edited() {}'
        assert git(work, 'show', f'{sha}:shared.txt') == 'main v2'
        (work / 'tracked.rs').write_text('fn edited-again() {}\n')
        sha = wait_for_ref_change(work, sha)
        paths = git(work, 'ls-tree', '-r', '--name-only', sha).splitlines()
        assert 'doomed.txt' not in paths, 'both-deleted file must stay absent on later ticks'
        assert git(work, 'show', f'{sha}:tracked.rs') == 'fn edited-again() {}'
        error = stop_capture(proc)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
    assert error == ''


def test_worker_delete_of_file_main_still_has_publishes_deletion(tmp_path: Path) -> None:
    """Worker deletes shared.txt (present in the seed from current main,
    at main's newer bytes): the deletion is staged from the index and the
    published snapshot no longer contains the path, while untouched
    doomed.txt rides along at main bytes."""
    work = stale_branchpoint_repo(tmp_path)
    advance_main(tmp_path, work, updates={'shared.txt': 'main v2\n'})
    git(work, 'rm', '-q', 'shared.txt')
    (work / 'tracked.rs').write_text('fn edited() {}\n')
    proc = start(work)
    try:
        sha = wait_for_ref(work)
        error = stop_capture(proc)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
    assert error == ''
    paths = git(work, 'ls-tree', '-r', '--name-only', sha).splitlines()
    assert 'shared.txt' not in paths, 'worker deletion of a seeded path must publish as a deletion'
    assert git(work, 'show', f'{sha}:doomed.txt') == 'deleted on main'
    assert git(work, 'show', f'{sha}:tracked.rs') == 'fn edited() {}'


def test_worker_edit_of_file_main_deleted_publishes_worker_version(tmp_path: Path) -> None:
    """Worker edits doomed.txt after main deleted it: patch semantics
    preserve the worker's contribution, so the checkpoint carries the
    worker's bytes for that path. The resulting modify/delete conflict
    surfaces honestly when the checkpoint ancestry is merged / the PR
    head is advanced under its existing guards -- it is not resolved
    (or refused) silently by the checkpoint writer."""
    work = stale_branchpoint_repo(tmp_path)
    advance_main(tmp_path, work, delete=('doomed.txt',))
    (work / 'doomed.txt').write_text('worker edit to doomed\n')
    (work / 'tracked.rs').write_text('fn edited() {}\n')
    proc = start(work)
    try:
        sha = wait_for_ref(work)
        error = stop_capture(proc)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
    assert error == ''
    paths = git(work, 'ls-tree', '-r', '--name-only', sha).splitlines()
    assert 'doomed.txt' in paths
    assert git(work, 'show', f'{sha}:doomed.txt') == 'worker edit to doomed'
    assert git(work, 'show', f'{sha}:tracked.rs') == 'fn edited() {}'
    assert git(work, 'show', f'{sha}:shared.txt') == 'main v1'


def test_checkpoint_snapshots_only_changed_paths_without_sweeping(tmp_path: Path) -> None:
    """Only paths changed versus the merge-base are snapshotted: the worker's
    tracked edit and new file ride along, while an unrelated gitignored
    generated file, an ignored stray, a nested lockfile, and a transient
    artifact are never swept in. The root lockfile is not nested, so a
    worker's own root lockfile change still snapshots."""
    work = repo(tmp_path)
    (work / '.gitignore').write_text('.env\n*.gen.txt\n')
    (work / 'tracked.rs').write_text('fn edited() {}\n')
    (work / 'new.rs').write_text('fn added() {}\n')
    (work / 'package-lock.json').write_text('{"lockfileVersion": 3}\n')
    (work / '.env').write_text('TOKEN=private\n')
    (work / 'stray.gen.txt').write_text('generated debris\n')
    frontend = work / 'frontend'
    frontend.mkdir()
    (frontend / 'pnpm-lock.yaml').write_text('lockfileVersion: 9\n')
    artifact = work / 'target/debug/library.rlib'
    artifact.parent.mkdir(parents=True)
    artifact.write_text('transient build output\n')
    proc = start(work)
    try:
        sha = wait_for_ref(work)
        error = stop_capture(proc)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
    assert error == ''
    paths = git(work, 'ls-tree', '-r', '--name-only', sha).splitlines()
    assert git(work, 'show', f'{sha}:tracked.rs') == 'fn edited() {}'
    assert git(work, 'show', f'{sha}:new.rs') == 'fn added() {}'
    assert git(work, 'show', f'{sha}:.gitignore') == '.env\n*.gen.txt'
    assert 'package-lock.json' in paths
    assert 'frontend/pnpm-lock.yaml' not in paths
    assert '.env' not in paths
    assert 'stray.gen.txt' not in paths
    assert 'target/debug/library.rlib' not in paths


def test_checkpoint_recovers_when_private_index_directory_is_removed(
    tmp_path: Path, monkeypatch
) -> None:
    """A cleaned RUNNER_TEMP checkpoint directory is recreated, not fatal."""
    runner_temp = tmp_path / "runner-temp"
    runner_temp.mkdir()
    monkeypatch.setenv("RUNNER_TEMP", str(runner_temp))
    work = stale_branchpoint_repo(tmp_path)
    (work / "tracked.rs").write_text("fn edited() {}\n")
    proc = start(work)
    try:
        sha = wait_for_ref(work)
        state_dirs = list(runner_temp.glob("factory-checkpoint.*"))
        assert state_dirs, "checkpoint private state directory was not created"
        for directory in state_dirs:
            shutil.rmtree(directory)
        (work / "tracked.rs").write_text("fn edited-again() {}\n")
        sha = wait_for_ref_change(work, sha)
        error = stop_capture(proc)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
    assert error == ""
    assert git(work, "show", f"{sha}:tracked.rs") == "fn edited-again() {}"
