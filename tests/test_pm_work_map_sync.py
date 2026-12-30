"""Authorized Work Map reads over scheduled Board operations and a local HTTP provider."""
from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

import pytest

from bat_agent_connector import (
    api_auth,
    board_github,
    board_github_provider,
    pm_work_map,
    pm_work_map_stats,
    pm_work_map_sync,
)
from bat_agent_connector.config import GitHubConfig
from bat_agent_connector.operations import OperationError
from tests.operation_helpers import settle_operations
from tests.test_api_v1 import token
from tests.test_board_github_sync import issue
from tests.test_work_items import PERSON, VIEWER, act
from tests.test_work_items import daemon as daemon

REPO = 'example/board'
C1, C2, MERGED = ('a' * 40, 'b' * 40, 'c' * 40)
START = '2025-12-31T23:30:00Z'
END = '2026-01-01T00:00:00Z'


@pytest.fixture
def local_git(daemon, monkeypatch):
    info = {'id': 123, 'node_id': 'R_fixture', 'full_name': REPO}
    state = {'calls': [], 'closed': False, 'etag': '"1"', 'head': C2, 'commits': [C1, C2]}
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            path = urlsplit(self.path).path
            state['calls'].append(path)
            if state.get('unreachable'):
                self.send_error(503)
                return
            closed = state['closed']
            dates = {'created_at': START, 'updated_at': END if closed else START, 'closed_at': END if closed else None}
            if path.endswith('/issues'):
                if self.headers.get('If-None-Match') == state['etag']:
                    self.send_response(304)
                    self.end_headers()
                    return
                payload = [{**issue(8, pr=True, state='closed' if closed else 'open', merged=closed),
                    **dates, 'body': 'private body'}]
            elif path.endswith('/pulls/8'):
                payload = {**dates, 'number': 8, 'head': {'sha': state['head']},
                    'base': {'repo': info, 'sha': '0' * 40}, 'commits': len(state['commits']),
                    'state': 'closed' if closed else 'open', 'merged': closed,
                    'merged_at': END if closed else None, 'merge_commit_sha': MERGED if closed else None}
            elif path.endswith('/pulls/8/commits'):
                payload = [{'sha': sha, 'commit': {'message': 'private message'}} for sha in state['commits']]
                if state.get('race'):
                    state['head'] = 'd' * 40
            elif path in ('/repos/example/board', '/repositories/123'):
                payload = info
            else:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header('ETag', state['etag'])
            self.end_headers()
            self.wfile.write(json.dumps(payload).encode())

    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setattr(board_github_provider, 'access_token', lambda cfg: None)
    daemon.ops.context['github_config'] = GitHubConfig(api_url=f'http://127.0.0.1:{server.server_port}', timeout_s=2)
    try:
        yield state
    finally:
        server.shutdown()
        thread.join(5)
        server.server_close()


async def _import(d, who=PERSON, **params):
    ws = (await act(d, who, 'pm.workspace.create', params={'name': 'Map', 'repositories': [REPO]}))['result']['workspace']['workspace_id']
    op = await act(d, who, 'pm.github.import', {'workspace_id': ws},
        {'repository': REPO, **params}, {'expected_revision': 0})
    return ws, op['result']['project_id']


async def _scheduled(d):
    d.ops.db.execute('UPDATE board_github_sync SET next_sync=0')
    await board_github.tick(d.ops)
    await settle_operations(d.ops)


async def test_scheduled_revalidate_merge_rewrite_and_authorized_read(daemon, local_git):
    d, state = daemon, local_git
    ws, pid = await _import(d)
    def snapshot():
        return pm_work_map_sync.read(d.ops, PERSON, ws, pid)
    before = snapshot()
    assert not before['partial'] and not before['stale']
    first, = before['deliveries']
    assert first['commits'] == [C1, C2] and first['state'] == 'open'
    assert first['repository_id'] == 123 and first['membership_complete']
    assert first['opened_at'] and first['merged_at'] is None
    assert not pm_work_map_sync.read(d.ops, PERSON, ws, 'other')['deliveries']
    with pytest.raises(OperationError):
        pm_work_map_sync.read(d.ops, VIEWER, ws, pid)
    metadata = d.ops.db.execute('SELECT work_map_metadata FROM board_github_sync').fetchone()[0]
    assert 'private' not in metadata and 'body' not in metadata and 'message' not in metadata

    state['calls'].clear()
    await _scheduled(d)
    assert not any(path.endswith('/commits') for path in state['calls'])
    repeated = snapshot()['deliveries'][0]
    assert repeated['commits'] == [C1, C2]
    assert repeated['member_at'] == first['member_at']

    # An unchanged issues ETag is not proof a head remained in place.
    state.update(head='e' * 40, commits=['f' * 40, 'e' * 40])
    await _scheduled(d)
    rewritten, = snapshot()['deliveries']
    assert rewritten['commits'] == state['commits'] and C1 not in rewritten['commits']
    state.update(closed=True, etag='"2"')
    await _scheduled(d)
    merged, = snapshot()['deliveries']
    assert merged['merged_at'] > merged['opened_at'] and merged['state'] == 'merged'
    assert merged['commits'] == state['commits'] and MERGED not in merged['commits']
    assert merged['merge_sha'] == MERGED
    assert set(merged['member_at'].values()) == {merged['merged_at']}
    summary = pm_work_map.read(d.ops, PERSON, period='all')
    assert summary['flow']['prs_merged'] == summary['flow']['prs_opened'] == 1
    topic = summary['projects'][0]['topics'][0]
    assert topic['deliveries'][0]['merge_sha'] == MERGED
    assert topic['state'] == 'github_done' and topic['work_state'] == 'doing' and not topic['work_approved']
    state['calls'].clear()
    await _scheduled(d)
    assert not any('/pulls/' in path for path in state['calls'])
    state['unreachable'] = True
    await _scheduled(d)
    assert snapshot()['stale'] and snapshot()['deliveries'][0]['commits'] == state['commits']
    assert snapshot()['deliveries'][0]['checked_at'] <= time.time()
    await act(d, PERSON, 'project.github.configure', {'project_id': pid}, {'enabled': False}, {'expected_revision': 1})
    assert snapshot()['deliveries'] == []
    assert d.ops.db.execute('SELECT work_map_metadata FROM board_github_sync').fetchone()[0] is None


@pytest.mark.parametrize('changes', [{'race': True}, {'commits': [C2, C2]}, {'commits': ['invalid', C2]}])
async def test_missing_inconsistent_or_duplicate_membership_is_not_a_commit_edge(daemon, local_git, changes):
    local_git.update(**changes)
    ws, pid = await _import(daemon)
    snapshot = pm_work_map_sync.read(daemon.ops, PERSON, ws, pid)
    assert snapshot['partial']
    row, = snapshot['deliveries']
    assert not row['commits'] and not row['membership_complete']


async def test_no_disabled_or_unrequested_historical_pull_details(daemon, local_git):
    local_git.update(closed=True)
    ws, pid = await _import(daemon)
    skipped = pm_work_map_sync.read(daemon.ops, PERSON, ws, pid)
    assert not skipped['deliveries'] and skipped['partial']
    local_git.update(closed=False)
    ws, pid = await _import(daemon, enabled=False)
    assert not pm_work_map_sync.read(daemon.ops, PERSON, ws, pid)['deliveries']
    assert not any('/pulls/' in path for path in local_git['calls'])


async def test_revoked_sync_owner_removes_projection_before_next_poll(daemon, local_git):
    d = daemon
    who = api_auth.authenticate(d.ops.db, token(d, PERSON.actor, 'observe', 'manage', 'approve'), d._admin_token)
    ws, pid = await _import(d, who)
    assert pm_work_map_sync.read(d.ops, PERSON, ws, pid)['deliveries']
    api_auth.revoke(d.ops.db, who.actor)
    assert not pm_work_map_sync.read(d.ops, PERSON, ws, pid)['deliveries']
    local_git['calls'].clear()
    await _scheduled(d)
    assert not local_git['calls']
    assert d.ops.db.execute('SELECT work_map_metadata FROM board_github_sync').fetchone()[0] is None


async def test_credential_revoked_during_provider_read_rejects_final_frame(daemon, local_git, monkeypatch):
    d = daemon
    who = api_auth.authenticate(d.ops.db, token(d, PERSON.actor, 'observe', 'manage', 'approve'), d._admin_token)
    ws, pid = await _import(d, who)
    provider = d.ops.context['board_github_provider']
    original = provider.collect
    async def revoke_after_read(repo, cached):
        result = await original(repo, cached)
        api_auth.revoke(d.ops.db, who.actor)
        return result

    monkeypatch.setattr(provider, 'collect', revoke_after_read)
    local_git.update(closed=True, etag='"2"')
    op = await act(d, who, 'project.github.sync', {'project_id': pid}, pre={'expected_revision': 1}, ok=False)
    assert op['error_code'] == 'FORBIDDEN'
    assert not pm_work_map_sync.read(d.ops, PERSON, ws, pid)['deliveries']
    assert d.ops.db.execute("SELECT json_extract(github_external,'$.state') FROM work_items").fetchone()[0] == 'open'


def test_poll_gap_and_bounded_membership_rotation():
    identity = {'id': 123, 'full_name': REPO}
    scope = {'previous': {}, 'include_closed': False, 'tracked': set(), 'started_at': 1}
    def pull(n):
        result = board_github_provider.normalize(REPO, issue(n, pr=True, state='closed', merged=True))
        result['times'] = {'opened_at': 1767223800, 'updated_at': 1767225600,
            'closed_at': 1767225600, 'merged_at': 1767225600}
        return result

    calls = []
    def reader(path):
        calls.append(path)
        if '/commits' in path:
            return 200, {}, [{'sha': C2}]
        return 200, {}, {'number': int(path.split('/')[-1]), 'state': 'closed', 'merged': True,
            'created_at': START, 'closed_at': END, 'merged_at': END, 'updated_at': END,
            'merge_commit_sha': MERGED, 'commits': 1, 'head': {'sha': C2},
            'base': {'repo': identity, 'sha': '0' * 40}}

    def poll():
        return pm_work_map_sync.collect(reader, identity, [pull(1), pull(2)], scope, 'fixture',
            authenticated=False, deadline=time.monotonic() + 10)
    first = poll()
    assert first['partial'] and len(first['rows']) == 2 and len(calls) == 3
    assert sum(bool(row.get('commits')) for row in first['rows']) == 1
    scope['previous'] = first
    second = poll()
    assert not second['partial'] and len(calls) == 6
    assert all(row['commits'] == [C2] for row in second['rows'])


def test_first_poll_has_yesterdays_traffic_without_backfilling_closed_details():
    identity = {'id': 123, 'full_name': REPO}
    scope = {'previous': {}, 'include_closed': False, 'tracked': set(), 'started_at': 1767225600 + 86400}
    item = board_github_provider.normalize(REPO, issue(8, pr=True, state='closed', merged=True))
    item['times'] = {'opened_at': 1767223800, 'updated_at': 1767225600,
                     'closed_at': 1767225600, 'merged_at': 1767225600}
    for _ in range(2):
        result = pm_work_map_sync.collect(lambda path: pytest.fail(path), identity, [item], scope,
            'fixture', authenticated=True, deadline=time.monotonic() + 10)
        assert result['rows'] == [] and not result['partial']
        event, = result['events']
        assert event['number'] == 8 and event['state'] == 'merged'
        assert not {'title', 'commits', 'body'}.intersection(event)
        scope['previous'] = result


async def test_new_head_keeps_first_verification_per_surviving_sha(daemon, local_git):
    local_git.update(head=C1, commits=[C1])
    ws, pid = await _import(daemon)
    day = 86400
    # Restore an observation of A on day two. Today's head adds B on day 15.
    db = daemon.ops.db
    saved = json.loads(db.execute('SELECT work_map_metadata FROM board_github_sync').fetchone()[0])
    began = time.time() - 15 * day
    saved['rows'][0]['first_seen'] = {C1: began + day}
    db.execute('UPDATE board_github_sync SET work_map_metadata=?', (json.dumps(saved),))
    local_git.update(head=C2, commits=[C1, C2], race=True)
    await _scheduled(daemon)
    deferred, = pm_work_map_sync.read(daemon.ops, PERSON, ws, pid)['deliveries']
    assert not deferred['commits'] and not deferred['member_at'] and C1 not in str(deferred)
    local_git.update(head=C2, race=False)
    await _scheduled(daemon)
    pr, = pm_work_map_sync.read(daemon.ops, PERSON, ws, pid)['deliveries']
    assert pr['member_at'][C1] == began + day < began + 14 * day < pr['member_at'][C2]
    sessions = [dict(id=sha, repository_id=123, provider_origin=pr['provider_origin'], kind='coding',
                     confidence='confirmed', started_at=began, commits=[sha], commit_at={sha: began + 1})
                for sha in (C1, C2)]
    cohort, _ = pm_work_map_stats.calculate(sessions, [pr], began, time.time(), time.time())
    assert cohort['drilldown']['pr'] == [C1]
    local_git.update(commits=[C2])
    await _scheduled(daemon)
    revised, = pm_work_map_sync.read(daemon.ops, PERSON, ws, pid)['deliveries']
    assert revised['member_at'] == {C2: pr['member_at'][C2]}


async def test_closed_history_is_neither_unfinished_nor_locally_approved(daemon, local_git):
    local_git.update(closed=True)
    await _import(daemon, include_closed=True)
    topic, = pm_work_map.read(daemon.ops, PERSON)['projects'][0]['topics']
    assert topic['state'] == 'github_done' and topic['work_state'] == 'todo'
    assert not topic['blocked'] and not topic['work_approved']
