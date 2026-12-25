"""Delivery outcomes, squash attribution and bounded immutable metadata reuse."""
from __future__ import annotations

import importlib.util
import json
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest

SPEC = importlib.util.spec_from_file_location(
    'factory_delivery_funnel', Path('.github/scripts/factory_delivery_funnel.py'),
)
assert SPEC and SPEC.loader
funnel = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = funnel
SPEC.loader.exec_module(funnel)
PINS = [
    {'worker': '54', 'model': 'glm-4.5-flash', 'display_name': 'Z.AI GLM 4.5 Flash'},
    {'worker': '46', 'model': 'kilo-auto/free', 'display_name': 'Kilo Auto Free · Forge'},
]
NOW = datetime(2026, 11, 7, tzinfo=UTC)
SHA = 'a' * 40
HEAD = 'b' * 40
ADVANCES = ['factory: advance #7 with Z.AI GLM 4.5 Flash',
            'factory: advance PR #8 with Kilo Auto Free · Forge']


def test_squash_bullets_and_served_models_have_distinct_credit() -> None:
    """Attribution uses advance lines rather than arbitrary Model fields or tool prose."""
    counts = funnel.commit_credit([
        '* ' + ADVANCES[0] + '\n\n* ' + ADVANCES[1] + ' (served: vendor/a,vendor/b)',
        'Model: ignored\nprose mentions factory: advance #7 with forged',
    ], PINS)
    assert counts[('54', 'glm-4.5-flash')] == 1
    assert counts[('46', 'vendor/a')] == 0.5
    assert counts[('46', 'vendor/b')] == 0.5
    assert sum(counts.values()) == 2


def test_event_windows_closed_outcomes_retired_workers_and_cache(tmp_path: Path) -> None:
    """Separate event windows and normalized credit cannot duplicate squash copies."""
    prs = [
        {'number': 1, 'head': {'ref': 'factory/54-7-z-ai', 'sha': HEAD}, 'labels': [],
         'body': 'Model: glm-4.5-flash', 'created_at': '2026-10-01T00:00:00Z',
         'updated_at': '2026-11-06T00:00:00Z', 'merged_at': '2026-11-06T00:00:00Z',
         'closed_at': '2026-11-06T00:00:00Z', 'merge_commit_sha': SHA},
        {'number': 2, 'head': {'ref': 'factory/55-9-ollama'}, 'labels': [],
         'body': 'Model: retired-model', 'created_at': '2026-10-15T00:00:00Z',
         'updated_at': '2026-10-20T00:00:00Z', 'closed_at': '2026-10-20T00:00:00Z'},
        {'number': 3, 'head': {'ref': 'human'}, 'labels': [],
         'updated_at': '2026-11-06T00:00:00Z'},
    ]
    calls: list[str] = []

    def fetch(endpoint: str) -> object:
        calls.append(endpoint)
        if endpoint.startswith('pulls?'):
            return prs
        if endpoint == 'pulls/1':
            return {'head': {'sha': HEAD}, 'commits': 2}
        if endpoint.startswith('pulls/1/commits?'):
            return [
                {'sha': sha, 'commit': {'message': message}}
                for sha, message in zip(('c' * 40, HEAD), ADVANCES, strict=True)
            ]
        if endpoint == f'commits/{SHA}':
            return {'commit': {'message': 'Squashed\n' + '\n'.join('* ' + m for m in ADVANCES)}}
        raise AssertionError(endpoint)

    cache = tmp_path / 'cache.json'
    rows = funnel.collect_delivery_funnel(fetch, PINS, now=NOW, cache_path=cache)
    by_key = {(row['group'], row['name'], row['days']): row for row in rows}
    assert by_key[('worker', '54', 14)]['merged'] == 1
    assert by_key[('worker', '54', 14)]['opened'] == 0
    assert by_key[('worker', '54', 14)]['closed'] == 0
    assert by_key[('worker', '54', 14)]['commit_share'] == 0.5
    assert by_key[('model', 'kilo-auto/free', 14)]['commit_share'] == 0.5
    assert by_key[('worker', '55', 30)]['closed'] == 1
    assert by_key[('worker', '55', 14)]['closed'] == 0
    calls.clear()
    assert funnel.collect_delivery_funnel(fetch, PINS, now=NOW, cache_path=cache) == rows
    assert len(calls) == 1  # No repeat commit reads on a five-minute refresh.


def merged_pr() -> dict[str, object]:
    return {
        'number': 1, 'head': {'ref': 'factory/54-7-z-ai', 'sha': HEAD}, 'labels': [],
        'body': 'Model: glm-4.5-flash', 'created_at': '2026-11-06T00:00:00Z',
        'updated_at': '2026-11-06T00:00:00Z', 'merged_at': '2026-11-06T00:00:00Z',
        'closed_at': '2026-11-06T00:00:00Z', 'merge_commit_sha': SHA,
    }


def commit_rows(count: int) -> list[dict[str, object]]:
    return [
        {'sha': f'{index:040x}', 'commit': {'message': ADVANCES[0]}}
        for index in range(count)
    ]


def test_original_commit_pagination_is_complete(tmp_path: Path) -> None:
    """More than one hundred advances cannot disappear behind a first-page limit."""
    calls: list[str] = []

    def fetch(endpoint: str) -> object:
        calls.append(endpoint)
        if endpoint.startswith('pulls?'):
            return [merged_pr()]
        if endpoint == 'pulls/1':
            return {'head': {'sha': HEAD}, 'commits': 101}
        if endpoint == 'pulls/1/commits?per_page=100&page=1':
            return commit_rows(100)
        if endpoint == 'pulls/1/commits?per_page=100&page=2':
            return [{'sha': HEAD, 'commit': {'message': ADVANCES[1]}}]
        if endpoint == f'commits/{SHA}':
            return {'commit': {'message': 'Squash'}}
        raise AssertionError(endpoint)

    cache = tmp_path / 'cache.json'
    funnel.collect_delivery_funnel(fetch, PINS, now=NOW, cache_path=cache)
    assert calls.count('pulls/1/commits?per_page=100&page=2') == 1
    rows = json.loads(cache.read_text())['merges'][SHA]
    assert sorted(row['count'] for row in rows) == [1, 100]


@pytest.mark.parametrize(('declared', 'served'), [(251, 250), (102, 101)])
def test_incomplete_commit_inventory_cannot_be_cached(
    tmp_path: Path, declared: int, served: int,
) -> None:
    """A valid-looking short page can be capped or omit commits."""
    commits = commit_rows(served - 1) + [{'sha': HEAD, 'commit': {'message': ADVANCES[1]}}]

    def fetch(endpoint: str) -> object:
        if endpoint.startswith('pulls?'):
            return [merged_pr()]
        if endpoint == 'pulls/1':
            return {'head': {'sha': HEAD}, 'commits': declared}
        if endpoint.startswith('pulls/1/commits?'):
            page = int(endpoint.rsplit('page=', 1)[1])
            return commits[(page - 1) * 100:page * 100]
        if endpoint == f'commits/{SHA}':
            return {'commit': {'message': 'Squash'}}
        raise AssertionError(endpoint)

    cache = tmp_path / 'cache.json'
    with pytest.raises(ValueError, match='declares'):
        funnel.collect_delivery_funnel(fetch, PINS, now=NOW, cache_path=cache)
    assert not cache.exists()


def test_legacy_credit_without_inventory_proof_is_not_reused(tmp_path: Path) -> None:
    """A v1 cache may have stored incomplete credit; re-verify it or report unavailable."""
    cache = tmp_path / 'cache.json'
    legacy = {'version': 1, 'merges': {SHA: [{'worker': '54', 'model': 'old', 'count': 1}]}}
    cache.write_text(json.dumps(legacy))

    def fetch(endpoint: str) -> object:
        if endpoint.startswith('pulls?'):
            return [merged_pr()]
        if endpoint == 'pulls/1':
            return {'head': {'sha': HEAD}, 'commits': 251}
        raise AssertionError(endpoint)

    with pytest.raises(ValueError, match='declares'):
        funnel.collect_delivery_funnel(fetch, PINS, now=NOW, cache_path=cache)
    assert json.loads(cache.read_text()) == legacy


def test_invalid_api_history_is_not_a_zero_success_sample() -> None:
    """A malformed response fails closed for the dashboard's unavailable state."""
    with pytest.raises(ValueError, match='invalid funnel'):
        funnel.records({'message': 'API unavailable'})


def test_ambiguous_display_name_credits_unattributed_but_keeps_proven_model() -> None:
    """A display name shared by two workers cannot steal another worker's credit."""
    pins = [
        {'worker': '54', 'model': 'glm-4.5-flash', 'display_name': 'Shared Name'},
        {'worker': '55', 'model': 'glm-4.5-flash', 'display_name': 'Shared Name'},
    ]
    counts = funnel.commit_credit(['factory: advance #1 with Shared Name'], pins)
    assert counts[('unattributed', 'glm-4.5-flash')] == 1
    assert ('54', 'glm-4.5-flash') not in counts
    assert ('55', 'glm-4.5-flash') not in counts


def test_ambiguous_display_name_with_conflicting_models_falls_back_to_name() -> None:
    """When colliding rows disagree on the model, attribution falls back to the label."""
    pins = [
        {'worker': '54', 'model': 'model-a', 'display_name': 'Shared Name'},
        {'worker': '55', 'model': 'model-b', 'display_name': 'Shared Name'},
    ]
    counts = funnel.commit_credit(['factory: advance #1 with Shared Name'], pins)
    assert counts[('unattributed', 'Shared Name')] == 1


@pytest.mark.parametrize(
    'count',
    [0, -1, float('nan'), float('inf'), float('-inf'), 'oops', None],
)
def test_invalid_cached_count_is_not_a_zero_success_sample(
    tmp_path: Path, count: object,
) -> None:
    """Non-finite or non-positive cached counts fail closed for the dashboard."""
    prs = [
        {'number': 1, 'head': {'ref': 'factory/54-7-z-ai', 'sha': HEAD}, 'labels': [],
         'body': 'Model: glm-4.5-flash', 'created_at': '2026-11-06T00:00:00Z',
         'updated_at': '2026-11-06T00:00:00Z', 'merged_at': '2026-11-06T00:00:00Z',
         'closed_at': '2026-11-06T00:00:00Z', 'merge_commit_sha': SHA},
    ]

    def fetch(endpoint: str) -> object:
        if endpoint.startswith('pulls?'):
            return prs
        raise AssertionError(endpoint)

    cache = tmp_path / 'cache.json'
    cache.write_text(json.dumps({
        'version': 2,
        'merges': {SHA: [{'worker': '54', 'model': 'glm-4.5-flash', 'count': count}]},
    }))
    with pytest.raises(ValueError, match='invalid funnel cache count'):
        funnel.collect_delivery_funnel(fetch, PINS, now=NOW, cache_path=cache)


def test_merged_pr_without_advance_commits_keeps_delivery_counts(tmp_path: Path) -> None:
    """Missing advance metadata means zero contributor credit, not a broken dashboard."""
    pr = {
        'number': 1, 'head': {'ref': 'factory/54-7-z-ai', 'sha': HEAD}, 'labels': [],
        'body': 'Model: glm-4.5-flash', 'created_at': '2026-11-06T00:00:00Z',
        'updated_at': '2026-11-06T00:00:00Z', 'merged_at': '2026-11-06T00:00:00Z',
        'closed_at': '2026-11-06T00:00:00Z', 'merge_commit_sha': SHA,
    }

    def fetch(endpoint: str) -> object:
        if endpoint.startswith('pulls?'):
            return [pr]
        if endpoint == 'pulls/1':
            return {'head': {'sha': HEAD}, 'commits': 1}
        if endpoint.startswith('pulls/1/commits?'):
            return [{'sha': HEAD, 'commit': {'message': 'implementation with no factory advance'}}]
        if endpoint == f'commits/{SHA}':
            return {'commit': {'message': 'Merge ordinary implementation'}}
        raise AssertionError(endpoint)

    cache = tmp_path / 'cache.json'
    rows = funnel.collect_delivery_funnel(fetch, PINS, now=NOW, cache_path=cache)
    by_key = {(row['group'], row['name'], row['days']): row for row in rows}
    assert by_key[('worker', '54', 14)]['merged'] == 1
    assert by_key[('worker', '54', 14)]['commit_share'] == 0
    assert by_key[('model', 'glm-4.5-flash', 14)]['merged'] == 1
    assert funnel.collect_delivery_funnel(fetch, PINS, now=NOW, cache_path=cache) == rows
