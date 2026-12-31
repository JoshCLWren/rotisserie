#!/usr/bin/env python3
"""No-AI coordinator pass: merge what is approved and green, write status.md.

tick.py            dry run: says what it would merge, changes nothing
tick.py --apply    merges, and writes state.json and status.md

It only ever merges. It stops merging (and says why) when a repository's main
is red, or when tests wait over an hour on two passes in a row. Delete the STOP
file to start again. Rows with HELD in ACTIVE.md are never merged, nor are
changes for the issues in hold-until-seen.txt (Josh looks at those first).
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(os.environ.get('FACTORY_LOCAL_STATE_DIR', Path.home() / '.local/share/rotisserie-local/coordinator'))
HERE.mkdir(parents=True, exist_ok=True)
ACTIVE = Path(os.environ.get('FACTORY_ACTIVE_FILE', '/mnt/extra/josh/code/claude-context/ACTIVE.md'))
REPOS = {'comic-pile': 1000, 'rotisserie': 1000}  # no real cap: merge everything that is ready
OWNER = os.environ.get('FACTORY_OWNER', 'JoshCLWren')
PASSING = {'SUCCESS', 'SKIPPED', 'NEUTRAL'}
# Factory bookkeeping runs that never decide whether a change is good.
HOUSEKEEPING = re.compile(r'^(Factory|Rotisserie|Fixed Model) ')
FIELDS = (
    'number,title,body,headRefOid,isDraft,mergeable,reviewDecision,'
    'labels,reviews,statusCheckRollup'
)
WAIT_LIMIT = timedelta(hours=1)


def gh(*args: str) -> str:
    """Run gh and return its output, or raise with a short reason."""
    done = subprocess.run(['gh', *args], capture_output=True, text=True, timeout=90)
    if done.returncode:
        lines = [x for x in done.stderr.splitlines() if x and not x.startswith(('hint', ' '))]
        raise RuntimeError((lines or ['gh failed'])[0][:160])
    return done.stdout


def when(text: str) -> datetime:
    return datetime.fromisoformat(text.replace('Z', '+00:00'))


def held_numbers() -> set[int]:
    """Pull requests on an ACTIVE.md row marked HELD."""
    held: set[int] = set()
    lines = ACTIVE.read_text().splitlines() if ACTIVE.exists() else []
    for line in lines:
        if 'HELD' in line:
            held |= {int(n) for n in re.findall(r'#(\d+)', line.split('HELD')[0])}
    return held


def seen_first() -> set[int]:
    path = HERE / 'hold-until-seen.txt'
    return {int(n) for n in re.findall(r'\d+', path.read_text())} if path.exists() else set()


def blockers(repo: str, pr: dict, held: set[int], see_first: set[int]) -> list[str]:
    """Every reason this pull request may not merge now; empty means merge it."""
    why: list[str] = []
    labels = {label['name'] for label in pr['labels']}
    head = pr['headRefOid']
    if repo == 'comic-pile' and pr['number'] in held:
        why.append('on hold in the tracker')
    linked = {int(n) for n in re.findall(
        r'(?i)\b(?:part of|refs?|close[sd]?|fix(?:e[sd])?|resolve[sd]?):?\s+#(\d+)', pr['body'] or '')}
    if repo == 'comic-pile' and linked & see_first:
        why.append('Josh wants to see it first')
    if pr['isDraft']:
        why.append('draft')
    if holder := sorted(x for x in labels if x.startswith('agent:')):
        why.append(f'{holder[0][6:]} is working on it')
    elif any(re.fullmatch(r'factory:(\d+|local|claimed)', x) for x in labels):
        why.append('a worker holds it')
    if pr['reviewDecision'] == 'CHANGES_REQUESTED':
        why.append('changes requested')
    elif not any(r['state'] == 'APPROVED' and r['commit']['oid'] == head for r in pr['reviews']):
        why.append('needs a review')
    if pr['mergeable'] == 'CONFLICTING':
        why.append('conflicts with main')
    elif pr['mergeable'] != 'MERGEABLE':
        why.append('GitHub is still checking for conflicts')
    if labels & {'factory:blocked', 'factory:migration-wait'}:
        why.append('waiting in the database line')
    failed, running, summary = [], [], False
    for check in pr['statusCheckRollup'] or []:
        result = check.get('conclusion') or check.get('state') or ''
        name = check.get('name') or check.get('context') or '?'
        summary |= name == 'CI Summary' and result == 'SUCCESS'
        if result in PASSING:
            continue
        done = check.get('status') == 'COMPLETED' or result in {'FAILURE', 'ERROR'}
        if done:
            failed.append(name)
        elif not HOUSEKEEPING.match(check.get('workflowName') or ''):
            running.append(name)
    if failed:
        why.append(f'failed: {", ".join(failed[:3])}')
    elif running or not pr['statusCheckRollup'] or (repo == 'comic-pile' and not summary):
        why.append('tests not finished')
    return why


def main_is_red(repo: str) -> str:
    """The first line of trouble on main, or an empty string."""
    workflow = 'CI' if repo == 'comic-pile' else 'Rotisserie CI'
    runs = json.loads(gh(
        'run', 'list', '-R', f'{OWNER}/{repo}', '--branch', 'main', '--workflow', workflow,
        '--limit', '10', '--json', 'conclusion,headSha,status'))
    for run in runs:
        if run['status'] == 'completed' and run['conclusion'] in {'success', 'failure', 'timed_out'}:
            return '' if run['conclusion'] == 'success' else f'{repo} main failed at {run["headSha"][:10]}'
    return ''


def longest_wait(now: datetime) -> timedelta:
    """How long the oldest waiting comic-pile test run has waited. Ignores old ghosts."""
    runs = json.loads(gh('run', 'list', '-R', f'{OWNER}/comic-pile', '--workflow', 'CI',
                         '--status', 'queued', '--limit', '50', '--json', 'createdAt'))
    ages = [now - when(r['createdAt']) for r in runs]
    return max((a for a in ages if a < timedelta(hours=24)), default=timedelta())


def merge(repo: str, pr: dict) -> str:
    """Merge at the exact approved head, then read back what really happened."""
    target = ['-R', f'{OWNER}/{repo}']
    try:
        gh('pr', 'merge', str(pr['number']), *target, '--squash',
           '--match-head-commit', pr['headRefOid'])
    except (RuntimeError, subprocess.TimeoutExpired) as error:
        note = str(error)
    else:
        note = ''
    time.sleep(3)
    state = json.loads(gh('pr', 'view', str(pr['number']), *target, '--json', 'state'))['state']
    return '' if state == 'MERGED' else (note or f'still {state}')


def main() -> int:
    apply = '--apply' in sys.argv[1:]
    now = datetime.now(timezone.utc)
    state_path, stop_path = HERE / 'state.json', HERE / 'STOP'
    state = json.loads(state_path.read_text()) if state_path.exists() else {}
    merged = [m for m in state.get('merged', []) if now - when(m['at']) < timedelta(hours=24)]
    problems: list[str] = []
    stuck: list[dict] = []
    held, see_first = held_numbers(), seen_first()

    try:
        wait = longest_wait(now)
    except (RuntimeError, subprocess.TimeoutExpired, ValueError) as error:
        wait, _ = timedelta(), problems.append(f'could not read the test queue: {error}')
    slow = state.get('slow', 0) + 1 if wait > WAIT_LIMIT else 0
    if slow >= 2 and not stop_path.exists() and apply:
        stop_path.write_text(f'Tests have waited {wait.seconds // 60} minutes, twice in a row.\n')

    for repo, most in REPOS.items():
        try:
            red = main_is_red(repo)
            prs = json.loads(gh('pr', 'list', '-R', f'{OWNER}/{repo}', '--state', 'open',
                                '--limit', '60', '--json', FIELDS))
        except (RuntimeError, subprocess.TimeoutExpired, ValueError) as error:
            problems.append(f'could not read {repo}: {error}')
            continue
        if red:
            problems.append(f'{red}: not merging there')
        count = 0
        for pr in sorted(prs, key=lambda p: p['number']):
            why = blockers(repo, pr, held, see_first)
            row = {'repo': repo, 'pr': pr['number'], 'title': pr['title'][:90]}
            if not why and red:
                why = ['main is red']
            elif not why and stop_path.exists():
                why = ['the line is stopped']
            elif not why and count >= most:
                why = ['ready, next pass']
            if not why:
                count += 1
                if not apply:
                    print(f'WOULD MERGE {repo} #{pr["number"]} {pr["title"][:80]}')
                    continue
                if failure := merge(repo, pr):
                    why = [f'merge did not go through: {failure}']
                else:
                    merged.append({**row, 'at': now.isoformat()})
                    print(f'MERGED {repo} #{pr["number"]}')
                    continue
            before = next((s for s in state.get('stuck', [])
                           if (s['repo'], s['pr'], s['why']) == (repo, pr['number'], why)), None)
            stuck.append({**row, 'why': why, 'since': before['since'] if before else now.isoformat()})

    local = datetime.now().strftime('%a %b %d, %I:%M %p')
    lines = [f'# Coordinator status, {local} CT', '']
    if stop_path.exists():
        lines += [f'**STOPPED:** {stop_path.read_text().strip()} Delete {stop_path} to start again.', '']
    lines += [f'- Problem: {p}' for p in problems]
    lines += [f'- Longest wait for tests: {int(wait.total_seconds() // 60)} minutes', '',
              f'## Merged in the last 24 hours by this script ({len(merged)})']
    lines += [f'- {m["repo"]} #{m["pr"]} {m["title"]}' for m in reversed(merged)] or ['- none yet']
    lines += ['', f'## Open ({len(stuck)})']
    for s in stuck:
        hours = (now - when(s['since'])).total_seconds() / 3600
        lines.append(f'- {s["repo"]} #{s["pr"]} {s["title"]} | {"; ".join(s["why"])} | {hours:.0f} h')
    text = '\n'.join(lines) + '\n'
    if apply:
        (HERE / 'status.md').write_text(text)
        state_path.write_text(json.dumps(
            {**state, 'merged': merged, 'stuck': stuck, 'slow': slow, 'problems': problems}, indent=1))
    else:
        print(text)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
