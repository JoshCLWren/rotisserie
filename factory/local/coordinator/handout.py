#!/usr/bin/env python3
"""Keep the cloud factory working with nobody here. No AI; free cloud workers do the work.

  python3 -I handout.py           show what it would do
  python3 -I handout.py --apply   do it (coordinator-handout.timer, every 5 minutes)

1. Keep-alive: if no dispatcher run is going and none started in the last
   10 minutes, start one. It never turns a paused factory back on; it says so.
2. Hand out: send a free worker to open pull requests nobody holds, with the
   job each one needs (review, fix findings, fix tests, resolve a conflict).
   The factory's own claim store refuses a change that is already held.
"""
import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(os.environ.get('FACTORY_LOCAL_STATE_DIR', Path.home() / '.local/share/rotisserie-local/coordinator'))
HERE.mkdir(parents=True, exist_ok=True)
REPO = os.environ.get('FACTORY_REPO', 'JoshCLWren/comic-pile')
WORKDIR = os.environ.get('FACTORY_ADOPTER_DIR', '/mnt/extra/josh/code/comic-pile')
ROOT = Path(__file__).resolve().parents[3]
DISPATCH = 'fixed-model-factory-dispatch.yml'
QUIET = timedelta(minutes=10)   # dispatcher silence before a restart
HUNG = timedelta(minutes=30)    # a dispatcher run older than this no longer counts as alive
AGAIN = timedelta(hours=1)      # same change, same version, same job; a cloud claim lasts 1 hour
JOBS = {
    'merge-conflict': 'merge-conflict',
    'changes-requested': 'review-findings',
    'checks-failing': 'ci-repair',
    'review': 'review',
    'gate-rejected': 'review',
}


def run(*args: str, timeout: int = 60) -> str:
    done = subprocess.run(args, capture_output=True, text=True, timeout=timeout, cwd=WORKDIR, check=False)
    if done.returncode:
        raise RuntimeError((done.stderr or done.stdout).strip()[:300])
    return done.stdout


def paused() -> str | None:
    """Why the factory is paused, from the factory database; None when it is running."""
    sys.path.insert(0, str(ROOT / 'factory' / 'scripts'))
    import factory_watchdog

    return factory_watchdog.paused_reason(REPO)


def when(text: str) -> datetime:
    return datetime.fromisoformat(text.replace('Z', '+00:00'))


def free(labels: list[str]) -> bool:
    """Nobody holds it, and it is not waiting for its turn in the database line."""
    return (
        'factory:unowned' in labels
        and 'factory:migration-wait' not in labels
        and not any(name.startswith('agent:') for name in labels)
    )


def main() -> int:
    apply = '--apply' in sys.argv[1:]
    now = datetime.now(timezone.utc)
    log_path = HERE / 'handout.json'
    log = json.loads(log_path.read_text()) if log_path.exists() else {}
    log = {k: at for k, at in log.items() if now - when(at) < AGAIN}
    did: list[str] = []
    bad = False

    reason = paused()
    if reason is not None:
        print(f'the factory is paused ({reason}); nothing started or handed out')
        return 0

    try:
        runs = json.loads(run('gh', 'run', 'list', '-R', REPO, '--workflow', DISPATCH, '--limit', '30',
                              '--json', 'status,createdAt'))
        # Runs this script sent to one change are not signs of life for the dispatcher itself.
        mine = [when(at) for at in log.values()]
        own = [r for r in runs if not any(abs(when(r['createdAt']) - at) < timedelta(seconds=90) for at in mine)]
        alive = any(now - when(r['createdAt']) < (HUNG if r['status'] != 'completed' else QUIET) for r in own)
        if alive:
            did.append('dispatcher: running')
        else:
            if apply:
                run('gh', 'workflow', 'run', DISPATCH, '-R', REPO, '--ref', 'main', '-f', 'mode=roster')
            did.append('dispatcher: was quiet, started it')
    except (RuntimeError, subprocess.TimeoutExpired, ValueError) as error:
        bad = True
        text = str(error)
        did.append('dispatcher: THE FACTORY IS PAUSED (baste resume --yes turns it on)'
                   if 'disabled workflow' in text else f'dispatcher: problem: {text}')

    try:
        pulls = json.loads(run('baste', '--json', 'prs', timeout=120))['pulls']
        for pull in pulls:
            job, number = JOBS.get(pull['blocker']), pull['number']
            key = f'{number}:{pull["head"]}:{job}'
            if bad or not job or pull['draft'] or key in log or not free(pull['labels']):
                continue
            if apply:
                run('gh', 'workflow', 'run', DISPATCH, '-R', REPO, '--ref', 'main',
                    '-f', f'target=pr:{number}', '-f', f'action={job}')
                log[key] = now.isoformat()
            did.append(f'sent a worker: #{number} {job}: {pull["title"][:70]}')
    except (RuntimeError, subprocess.TimeoutExpired, ValueError, KeyError) as error:
        bad = True
        did.append(f'hand out: problem: {error}')

    if apply:
        log_path.write_text(json.dumps(log, indent=1))
        local = now.astimezone().strftime('%a %b %d, %I:%M %p')
        (HERE / 'handout.md').write_text(f'# Work handed out, {local} CT\n\n' + ''.join(f'- {d}\n' for d in did))
    print('\n'.join(did))
    return 1 if bad else 0


if __name__ == '__main__':
    raise SystemExit(main())
