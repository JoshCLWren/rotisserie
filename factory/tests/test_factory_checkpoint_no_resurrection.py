"""Checkpoint snapshots must never resurrect deletions made on main.

Regression coverage for the stale-base resurrection bug: the writer seeded
its private index from the worker's (possibly stale) base and ran a
whole-tree ``git add -A``, so a snapshot could re-add files main had
deleted since dispatch and sweep unrelated generated files. The writer now
snapshots only paths changed versus the merge-base with current
``origin/main`` and refuses to publish anything while that merge-base is
stale.
"""
from __future__ import annotations

import os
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


def stop_capture(proc: subprocess.Popen[str]) -> str:
    if proc.poll() is None:
        proc.send_signal(signal.SIGUSR1)
    _, error = proc.communicate(timeout=10)
    assert proc.returncode == 0, error
    return error


def advance_main_deleting(tmp_path: Path, work: Path, name: str) -> None:
    """Delete ``name`` on main from a second clone and push it."""
    other = tmp_path / 'other'
    git(tmp_path, 'clone', '--quiet', git(work, 'remote', 'get-url', 'origin'), str(other))
    git(other, 'config', 'user.name', 'Checkpoint Test')
    git(other, 'config', 'user.email', 'checkpoint@example.test')
    git(other, 'switch', '-q', 'main')
    git(other, 'rm', '-q', name)
    git(other, 'commit', '-qm', f'delete {name}')
    git(other, 'push', '-q', 'origin', 'main')


def test_stale_base_checkpoint_refused_until_rebase_without_resurrection(tmp_path: Path) -> None:
    """Main deletes a file after the branch point: the stale checkpoint must
    refuse to publish, and after an explicit rebase onto current main the
    snapshot must contain the worker edit without resurrecting the file."""
    work = repo(tmp_path)
    git(work, 'switch', 'main')
    (work / 'doomed.txt').write_text('deleted on main\n')
    git(work, 'add', 'doomed.txt')
    git(work, 'commit', '-m', 'add doomed')
    git(work, 'push', '-q', 'origin', 'main')
    git(work, 'switch', '-C', 'factory/42-123-test', 'main')
    advance_main_deleting(tmp_path, work, 'doomed.txt')
    (work / 'tracked.rs').write_text('fn edited() {}\n')
    proc = start(work)
    try:
        time.sleep(2.5)
        assert remote_ref(work) == '', 'stale-base snapshot must not publish'
        git(work, 'commit', '-qam', 'worker edit')
        git(work, 'fetch', '--quiet', 'origin')
        git(work, 'rebase', 'origin/main')
        sha = wait_for_ref(work)
        paths = git(work, 'ls-tree', '-r', '--name-only', sha).splitlines()
        assert 'doomed.txt' not in paths, 'main-deleted file must not resurrect'
        assert git(work, 'show', f'{sha}:tracked.rs') == 'fn edited() {}'
        error = stop_capture(proc)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
    assert 'stale base' in error
    assert 'Rebase onto origin/main' in error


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
