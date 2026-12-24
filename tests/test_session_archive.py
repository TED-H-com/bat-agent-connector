"""Durable history uses synthetic BAT and disk SQLite; no CLI/model/live writes."""
from __future__ import annotations

import asyncio
import json
from dataclasses import replace

import pytest

from bat_agent_connector import api_auth, session_archive
from bat_agent_connector.operations import OperationError
from tests import test_api_v1 as api
from tests.test_session_observation import rpc

daemon = api.daemon
served = api.served
SID = 'sess-claude-0001'
READER = api_auth.Principal('reader', frozenset({'observe'}))


@pytest.fixture
async def ready(daemon, monkeypatch):
    monkeypatch.setattr(daemon.journal, 'owner_valid', lambda: True)
    await daemon.inventory.refresh_host('h1')
    yield daemon
    await daemon.inventory.close()


def msg(n, text=None, role='assistant'):
    return {'id': f'msg-{n}', 'role': role, 'content': text or f'message {n}', 'timestamp': 1790000000000}


def read(d, **kw):
    return d.session_archive.read(READER, 'h1', SID, **kw)


def count(d, table):
    return d.journal.db.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0]


async def test_background_capture_restart_and_offline_retained_read(ready, mock, monkeypatch):
    d = ready
    mock.states[SID]['messages'] = [msg(1, '```python\nprint(1)\n```', 'user'), msg(2, 'Proposed; not adopted')]
    monkeypatch.setattr(session_archive, 'INTERVAL', .01)
    task = asyncio.create_task(d.session_archive.loop())
    try:
        async def captured():
            while not count(d, 'session_archive_snapshots'):
                await asyncio.sleep(.005)
        await asyncio.wait_for(captured(), 5)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    before = read(d)
    assert '```python' in str(before['messages'])
    assert before['execution_status'] == 'unknown'
    assert not before['coverage']['history_complete']
    assert not api.write_frames(mock) and not count(d, 'operations')
    # Recreate collector against durable rows, with no source calls on retained reads.
    d.session_archive = session_archive.SessionArchive(d)
    mock.frames.clear()
    mock.archives.clear()
    mock.states.clear()
    mock.ws_doc['terminals'] = []
    assert read(d)['messages'] == before['messages']
    assert not mock.frames
    d.session_archive.failure(('h1', SID, d.session_archive.identity('h1', SID)[0]))
    assert read(d)['source_status'] == 'source_unavailable'
    assert read(d)['messages'] == before['messages']


async def test_a_pass_that_ended_cancelled_does_not_stop_saving(daemon, monkeypatch, caplog):
    d = daemon
    monkeypatch.setattr(session_archive, 'INTERVAL', .01)
    passes, second, ended = [], asyncio.Event(), asyncio.Event()

    async def collect_host(host):
        passes.append(host)
        if len(passes) == 1:
            raise asyncio.CancelledError  # the pass ends cancelled; the loop itself is not cancelled
        second.set()
        try:
            await asyncio.Future()  # a controlled long pass, never a timed sleep
        finally:
            ended.set()

    monkeypatch.setattr(d.session_archive, 'collect_host', collect_host)
    task = asyncio.create_task(d.session_archive.loop())
    try:
        waiter = asyncio.ensure_future(second.wait())
        done, _ = await asyncio.wait({waiter, task}, timeout=30, return_when=asyncio.FIRST_COMPLETED)
        waiter.cancel()
        assert waiter in done, f'loop ended before the second pass (cancelled={task.cancelled()})'
        assert passes == ['h1', 'h1'] and not task.done()
        assert 'Session archive pass failed; saved history retained' in caplog.text
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert task.cancelled() and ended.is_set()


async def test_replay_deduplicates_bodies_and_changed_revision_preserves_snapshot(ready, mock):
    d = ready
    mock.archives[SID] = []
    mock.states[SID]['messages'] = [msg(1, 'original', 'user'), msg(2, 'old reply')]
    await d.session_archive.capture('h1', SID)
    old = read(d)
    await d.session_archive.capture('h1', SID)
    assert count(d, 'session_archive_messages') == 2
    assert count(d, 'session_archive_snapshots') == 1
    mock.states[SID]['messages'][1]['content'] = 'revised reply'
    await d.session_archive.capture('h1', SID)
    assert count(d, 'session_archive_messages') == 3
    assert count(d, 'session_archive_snapshots') == 2
    assert read(d, snapshot_id=old['snapshot_id'])['messages'] == old['messages']
    latest = read(d)
    assert latest['messages'][-1]['text'] == 'revised reply'
    assert latest['brief']['source_snapshot'] == latest['snapshot_id']
    for item in latest['brief']['items']:
        m = next(m for m in latest['messages'] if m['id'] == item['message_id'])
        assert item['revision'] == m['revision']
        assert m['text'].startswith(item['text'])
        assert session_archive.digest({k:v for k,v in m.items() if k != 'revision'}) == item['revision']


async def test_backfill_beyond_3000_same_timestamp_and_append_preserves_order(ready, mock):
    d = ready
    mock.states[SID]['messages'] = []
    mock.archives[SID] = [msg(i) for i in range(3505)]
    await d.session_archive.capture('h1', SID)
    assert read(d)['coverage']['reason'] == 'backfill_pending'
    # Append shifts backwards offsets. The original anchor must still match.
    mock.archives[SID].append(msg(3505))
    for _ in range(18):
        await d.session_archive.capture('h1', SID)
    out = read(d)
    assert count(d, 'session_archive_messages') == 3506
    seen = []
    page = out
    while True:
        seen = [m['id'] for m in page['messages']] + seen
        if page['next_offset'] is None:
            break
        page = read(d, snapshot_id=out['snapshot_id'], offset=page['next_offset'], last_n=100)
    assert seen == [f'msg-{i}' for i in range(3506)]


async def test_gone_session_backfills_without_unsafe_state_or_resume(ready, mock):
    d = ready
    mock.states[SID]['messages'] = []
    mock.archives[SID] = [msg(1, 'historical')]
    mock.metas.pop(SID)
    d.journal.db.execute('UPDATE sessions_observed SET gone_at=1 WHERE host=? AND session_id=?', ('h1', SID))
    mock.frames.clear()
    await d.session_archive.collect_host('h1')
    assert read(d)['messages'][0]['text'] == 'historical'
    assert not any(f['channel'] == 'claude:get-session-state' and f.get('params', {}).get('sessionId') == SID for f in mock.invokes)
    assert not api.write_frames(mock)


async def test_transaction_failure_does_not_advance_cursor_or_save_partial_rows(ready, mock):
    d = ready
    mock.states[SID]['messages'] = []
    mock.archives[SID] = [msg(i) for i in range(405)]
    await d.session_archive.capture('h1', SID)
    key = ('h1', SID, d.session_archive.identity('h1', SID)[0])
    cursor = d.session_archive.source(key)['cursor']
    d.journal.db.execute("CREATE TRIGGER fail_archive BEFORE INSERT ON session_archive_snapshots BEGIN SELECT RAISE(ABORT,'fixture'); END")
    await d.session_archive.capture('h1', SID)
    assert d.session_archive.source(key)['cursor'] == cursor
    assert count(d, 'session_archive_messages') == 200
    d.journal.db.execute('DROP TRIGGER fail_archive')
    await d.session_archive.capture('h1', SID)
    assert count(d, 'session_archive_messages') == 400


async def test_replaced_archive_anchor_restarts_without_deleting_retained_history(ready, mock):
    d = ready
    mock.states[SID]['messages'] = []
    mock.archives[SID] = [msg(i) for i in range(405)]
    await d.session_archive.capture('h1', SID)
    old = read(d)
    mock.archives[SID] = [msg(900, 'replacement')]
    await d.session_archive.capture('h1', SID)
    assert count(d, 'session_archive_messages') == 201
    assert read(d, snapshot_id=old['snapshot_id'])['messages'] == old['messages']


async def test_host_retarget_refuses_before_frames_or_commit(ready, mock):
    d = ready
    await d.session_archive.capture('h1', SID)
    old = count(d, 'session_archive_messages')
    d.inventory.config.hosts['h1'] = replace(d.inventory.config.host('h1'), profile_id='another')
    mock.frames.clear()
    with pytest.raises(OperationError):
        await d.session_archive.capture('h1', SID)
    with pytest.raises(OperationError):
        read(d)
    assert not mock.frames and count(d, 'session_archive_messages') == old


async def test_native_generation_change_does_not_mix_conversations(ready, mock):
    d = ready
    await d.session_archive.capture('h1', SID)
    old = read(d)
    mock.metas[SID]['sdkSessionId'] = 'different-native-session'
    mock.states[SID]['messages'] = [msg(99, 'new generation')]
    mock.archives[SID] = []
    await d.session_archive.capture('h1', SID)
    assert read(d)['source_status'] == 'source_changed'
    await d.inventory.refresh_host('h1')
    await d.session_archive.capture('h1', SID)
    assert [m['text'] for m in read(d)['messages']] == ['new generation']
    with pytest.raises(OperationError):
        read(d, snapshot_id=old['snapshot_id'])


async def test_lease_loss_and_cancellation_leave_cursor_unchanged(ready, mock, monkeypatch):
    d = ready
    entered, release = asyncio.Event(), asyncio.Event()
    async def waiting(_):
        entered.set()
        await release.wait()
        return {'messages':[msg(1)], 'total':1, 'hasMore':False}
    mock.handlers['claude:load-archived'] = waiting
    task = asyncio.create_task(d.session_archive.capture('h1', SID))
    await asyncio.wait_for(entered.wait(), 5)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert not count(d, 'session_archive_messages')
    release.set()
    monkeypatch.setattr(d.journal, 'owner_valid', lambda: False)
    await d.session_archive.capture('h1', SID)
    assert not count(d, 'session_archive_sources')


async def test_storage_limit_keeps_old_data_and_cursor(ready, mock, monkeypatch):
    d = ready
    await d.session_archive.capture('h1', SID)
    old = read(d)
    key = ('h1', SID, d.session_archive.identity('h1', SID)[0])
    cursor = d.session_archive.source(key)['cursor']
    monkeypatch.setattr(session_archive, 'MAX_SESSION_BYTES', 1)
    mock.states[SID]['messages'].append(msg(999))
    await d.session_archive.capture('h1', SID)
    assert read(d)['messages'] == old['messages']
    assert read(d)['source_status'] == 'storage_limit'
    assert d.session_archive.source(key)['cursor'] == cursor


@pytest.mark.parametrize('surface', ['http', 'rpc'])
async def test_retained_transport_scope_and_pinned_pagination(ready, served, mock, surface):
    d, port = served
    await d.session_archive.capture('h1', SID)
    tok = api.token(d, 'reader', 'observe')
    mock.frames.clear()
    if surface == 'http':
        code, out = await api.http(port, 'GET', f'/api/v1/sessions/h1/{SID}/messages?source=retained&last_n=2', tok=tok)
    else:
        code, response = await rpc(port, tok, host='h1', session_id=SID, source='retained', last_n=2)
        out = response['result']
    assert code == 200 and out['source'] == 'retained' and len(out['messages']) == 2
    assert not mock.frames
    refused, _ = await api.http(port, 'GET', f'/api/v1/sessions/h1/{SID}/messages?source=retained', tok=api.token(d, 'no-observe', 'operate'))
    assert refused == 403
    bad, _ = await api.http(port, 'GET', f'/api/v1/sessions/h1/{SID}/messages?source=retained&after=123', tok=tok)
    assert bad == 422


async def test_clipping_and_missing_ids_are_explicit_and_not_fabricated(ready, mock):
    d = ready
    mock.archives[SID] = []
    mock.states[SID]['messages'] = [msg(1, 'x' * 20000), {'role':'user', 'content':'no identity'}]
    await d.session_archive.capture('h1', SID)
    out = read(d, max_chars=500, max_message_chars=60000)
    assert len(out['messages']) == 1 and len(out['messages'][0]['text']) == 500
    assert out['messages'][0]['clipped']
    assert out['coverage']['omitted_messages'] == 1
    assert out['coverage']['clipped_messages'] == 1


@pytest.mark.parametrize('change', ['owner', 'binding'])
async def test_inflight_source_or_owner_change_prevents_commit(ready, mock, monkeypatch, change):
    d = ready
    entered, release = asyncio.Event(), asyncio.Event()
    async def waiting(_):
        entered.set()
        await release.wait()
        return {'messages':[msg(1)], 'total':1, 'hasMore':False}
    mock.handlers['claude:load-archived'] = waiting
    task = asyncio.create_task(d.session_archive.capture('h1', SID))
    await asyncio.wait_for(entered.wait(), 5)
    if change == 'owner':
        monkeypatch.setattr(d.journal, 'owner_valid', lambda: False)
    else:
        d.inventory.config.hosts['h1'] = replace(d.inventory.config.host('h1'), profile_id='retargeted')
    release.set()
    await task
    assert not count(d, 'session_archive_messages')
    assert not count(d, 'session_archive_sources')


async def test_saved_brief_and_body_recheck_current_source_lineage(ready, mock):
    from bat_agent_connector import pm_source_lineage, pm_workspace_adapter
    from tests.test_work_items import PERSON, act
    d = ready
    await d.session_archive.capture('h1', SID)
    saved = read(d)
    owner = api_auth.Principal(PERSON.actor, PERSON.scopes | {'start', 'operate'})
    workspace = (await act(d, owner, 'pm.workspace.create', params={'name':'Saved source'}))['result']['workspace']
    wid = workspace['workspace_id']
    original = await act(d, owner, pm_workspace_adapter.ACTION, {'workspace_id':wid},
        {'adapter':pm_workspace_adapter.ADAPTERS[0], 'rationale':'Existing source policy'},
        pm_workspace_adapter.read(d.ops, owner, wid)['preconditions'])
    with d.journal.tx():
        d.journal.db.execute('INSERT INTO pm_source_lineage VALUES(?,?,?,?)',
            ('session', 'h1/'+SID, original['operation_id'], original['operation_id']))
    assert pm_source_lineage.visible(d.journal.db, owner, 'session', 'h1/'+SID)
    assert d.session_archive.read(owner, 'h1', SID)['brief'] == saved['brief']
    # A previously readable fixed snapshot is not a capability after source access changes.
    with pytest.raises(OperationError) as denied:
        read(d, snapshot_id=saved['snapshot_id'])
    assert denied.value.code == 'NOT_FOUND'
    assert count(d, 'session_archive_snapshots') >= 1


async def test_retained_observation_revalidates_credential_and_shutdown(ready):
    d = ready
    await d.session_archive.capture('h1', SID)
    calls = []
    def revoked_at_return():
        calls.append(True)
        return len(calls) == 1
    with pytest.raises(OperationError) as denied:
        await d.api.session_observation.request(READER, 'session_read', {'host':'h1', 'session_id':SID, 'source':'retained'},
                                    check_authorization=revoked_at_return)
    assert denied.value.code == 'FORBIDDEN' and len(calls) == 2
    await d.api.session_observation.close()
    with pytest.raises(OperationError) as closed:
        await d.api.session_observation.request(READER, 'session_read', {'host':'h1', 'session_id':SID, 'source':'retained'})
    assert closed.value.code == 'OBSERVATION_CLOSED'


def test_normalization_only_retains_public_text_and_skips_malformed_timestamps():
    rows, omitted = session_archive.normalize([
        {**msg(1), 'content':{'type':'thinking', 'text':'private thought'}},
        {**msg(2), 'content':[{'type':'reasoning', 'text':'private thought'},
                            {'type':'tool_result', 'text':'private tool data'},
                            {'type':'text', 'text':'public response'}]},
        {**msg(3), 'timestamp':float('inf')},
        msg(4, 'safe'),
    ])
    assert [m['text'] for m in rows] == ['public response', 'safe']
    assert omitted == 1


@pytest.mark.parametrize("missing", [True, False])
async def test_capture_pages_live_rows_and_discloses_a_gap(ready, mock, missing):
    mock.paged_sessions.add(SID)
    mock.archives[SID] = []
    mock.states[SID]["messages"] = [msg(i) for i in range(250)]
    if missing:
        mock.unavailable_rows.add((SID, 129))
    await ready.session_archive.capture("h1", SID)
    page = read(ready, offset=119, last_n=2)
    assert page["coverage"]["source_end_observed"] is not missing
    if missing:
        assert page["coverage"]["reason"] == "archive_unconfirmed"
        assert page["coverage"]["omitted_messages"] == 130
    else:
        assert [m["id"] for m in page["messages"]] == ["msg-129", "msg-130"]


async def test_capture_discloses_live_cap_and_unavailable_detail(ready, mock):
    mock.paged_sessions.add(SID)
    mock.archives[SID] = []
    mock.states[SID]["messages"] = [msg(i) for i in range(1040)] + [msg("preview", "a" * 600000)]
    # A large detail can exceed the limit while the surrounding rows remain readable.
    mock.states[SID]["messages"][-1]["attachment"] = "a" * 600000
    await ready.session_archive.capture("h1", SID)
    page = read(ready)
    assert not page["coverage"]["source_end_observed"]
    assert page["coverage"]["omitted_messages"] == 42
    assert page["messages"][-1]["id"] == "msg-1039"


async def test_legacy_absent_state_preserves_confirmed_archive(ready, mock):
    def missing(params):
        raise ValueError("Session is no longer loaded")

    mock.handlers["claude:get-session-state"] = missing
    mock.archives[SID] = [msg(1)]
    await ready.session_archive.capture("h1", SID)
    page = read(ready)
    assert page["coverage"]["source_end_observed"]
    assert page["messages"][0]["id"] == "msg-1"


@pytest.mark.parametrize("missing", [False, True])
async def test_capture_user_preview_with_type(ready, mock, missing):
    mock.paged_sessions.add(SID)
    mock.archives[SID] = []
    user = dict(msg(1), type="user", attachment="x" * 530000)
    del user["role"]
    mock.states[SID]["messages"] = [user, msg(2)]

    def state(params):
        result = mock.history(params, state=True)
        result["messages"][0]["type"] = "user"
        return result

    mock.handlers["claude:get-session-state"] = state
    if missing:
        mock.unavailable_rows.add((SID, 0))
    await ready.session_archive.capture("h1", SID)
    page = read(ready)
    assert page["coverage"]["source_end_observed"] is not missing
    assert page["coverage"]["omitted_messages"] == int(missing)
    assert [m["id"] for m in page["messages"]] == (["msg-2"] if missing else ["msg-1", "msg-2"])


def turns(start, end, size=None):
    return [msg(i, 'x' * size if size else None, 'user' if i % 2 == 0 else 'assistant') for i in range(start, end)]


def paged_session(mock, rows, archived=()):
    mock.paged_sessions.add(SID)
    mock.archives[SID] = list(archived)
    mock.states[SID]["messages"] = rows


def members(d):
    snapshot = read(d, last_n=1)["snapshot_id"]
    document = d.journal.db.execute("SELECT document FROM session_archive_snapshots WHERE digest=?",
                                    (snapshot,)).fetchone()[0]
    return [mid for mid, _ in json.loads(document)["members"]]


def source_cursor(d):
    return json.loads(d.session_archive.source(("h1", SID, d.session_archive.identity("h1", SID)[0]))["cursor"])


async def capture_pass(d, mock):
    mock.invokes.clear()
    await d.session_archive.capture("h1", SID)
    return [f["channel"] for f in mock.invokes], [
        f["params"] for f in mock.invokes if f["channel"] == "claude:remote-history"]


async def test_long_paged_session_completes_over_bounded_passes(ready, mock):
    d = ready
    paged_session(mock, turns(0, 10000), [msg(f"archived-{i}") for i in range(4)])
    for n in range(1, 11):
        channels, pages = await capture_pass(d, mock)
        coverage = read(d)["coverage"]
        assert len(pages) <= 9 and channels.count("claude:get-session-state") <= 2 and len(channels) <= 15
        assert count(d, "session_archive_messages") == 4 + 1000 * n
        assert coverage["reason"] == (None if n == 10 else "backfill_pending")
        assert coverage["source_end_observed"] is (n == 10)
    # Older live batches sit between the BAT archive and the newer live rows.
    assert members(d) == [f"msg-archived-{i}" for i in range(4)] + [f"msg-{i}" for i in range(10000)]
    assert source_cursor(d)["live"]["low"] == 0


async def test_unchanged_complete_session_reads_no_history_page(ready, mock):
    d = ready
    paged_session(mock, turns(0, 2500))
    for _ in range(3):
        await d.session_archive.capture("h1", SID)
    before = read(d)
    for _ in range(2):
        channels, pages = await capture_pass(d, mock)
        assert not pages
        assert channels.count("claude:get-session-state") == 1
        assert read(d)["snapshot_id"] == before["snapshot_id"]
    assert before["coverage"]["source_end_observed"]


async def test_new_rows_are_saved_without_rereading_older_rows(ready, mock):
    d = ready
    paged_session(mock, turns(0, 2500))
    for _ in range(3):
        await d.session_archive.capture("h1", SID)
    mock.states[SID]["messages"].extend(turns(2500, 2520))
    _, pages = await capture_pass(d, mock)
    assert not pages
    assert read(d)["coverage"]["source_end_observed"]
    assert members(d) == [f"msg-{i}" for i in range(2520)]
    # A larger append reads only pages that end above the saved total.
    mock.states[SID]["messages"].extend(turns(2520, 2820))
    _, pages = await capture_pass(d, mock)
    assert [p["before"] for p in pages] == [2700, 2580]
    assert members(d) == [f"msg-{i}" for i in range(2820)]
    assert read(d)["coverage"]["source_end_observed"]


async def test_new_host_key_restarts_backfill_without_duplicates(ready, mock):
    d = ready
    paged_session(mock, turns(0, 2500))
    await d.session_archive.capture("h1", SID)
    _, pages = await capture_pass(d, mock)
    old_key = pages[0]["key"]
    assert count(d, "session_archive_messages") == 2000
    # The host restarts its history: the same rows under a new page key.
    mock.states[SID]["messages"] = list(mock.states[SID]["messages"])
    _, pages = await capture_pass(d, mock)
    assert {p["key"] for p in pages} != {old_key} and min(p["before"] for p in pages) > 1500
    assert count(d, "session_archive_messages") == 2000
    assert read(d)["coverage"]["reason"] == "backfill_pending"
    for _ in range(2):
        await d.session_archive.capture("h1", SID)
    saved = members(d)
    assert saved == [f"msg-{i}" for i in range(2500)] and len(set(saved)) == 2500
    assert count(d, "session_archive_messages") == 2500
    assert read(d)["coverage"]["source_end_observed"]


async def test_1041_row_session_completes_in_two_passes(ready, mock):
    d = ready
    paged_session(mock, turns(0, 1041))
    await d.session_archive.capture("h1", SID)
    first = read(d)["coverage"]
    assert first["reason"] == "backfill_pending" and first["omitted_messages"] == 41
    _, pages = await capture_pass(d, mock)
    second = read(d)["coverage"]
    assert second["source_end_observed"] and second["reason"] is None and second["omitted_messages"] == 0
    assert [(p["before"], p["limit"]) for p in pages] == [(120, 120)]
    assert members(d) == [f"msg-{i}" for i in range(1041)]


async def test_unavailable_newest_detail_does_not_block_older_rows(ready, mock):
    d = ready
    paged_session(mock, turns(0, 1040) + [msg("preview", "a" * 600000)])
    mock.states[SID]["messages"][-1]["attachment"] = "a" * 600000
    await d.session_archive.capture("h1", SID)
    _, pages = await capture_pass(d, mock)
    page = read(d)
    assert members(d) == [f"msg-{i}" for i in range(1040)]
    assert page["coverage"]["reason"] == "archive_unconfirmed" and page["coverage"]["omitted_messages"] == 1
    # A detail over the limit fails on every read. Later passes do not request it
    # again and still disclose the missing row.
    _, pages = await capture_pass(d, mock)
    assert not pages
    coverage = read(d)["coverage"]
    assert coverage["reason"] == "archive_unconfirmed" and coverage["omitted_messages"] == 1
    assert not coverage["source_end_observed"]


@pytest.mark.parametrize("unrestorable", [False, True])
async def test_older_large_rows_are_saved_when_newer_ones_fill_the_detail_budget(ready, mock, unrestorable):
    d = ready
    # About six of these previews fit in the detail budget of one read.
    large = list(range(100, 197, 8))
    rows = turns(0, 220)
    for i in large:
        rows[i]["attachment"] = "a" * 600 * 1024
    if unrestorable:
        # Over the 1 MiB detail limit: its detail fails on every read.
        rows[104]["attachment"] = "a" * 1100 * 1024
    paged_session(mock, rows)
    totals, retried = [], []
    for _ in range(4):
        _, pages = await capture_pass(d, mock)
        totals.append(source_cursor(d)["live"]["total"])
        retried.append(any(p.get("detail") is not None and p["before"] == 105 for p in pages))
    assert totals == [132 if unrestorable else 148, 180 if unrestorable else 196, 220, 220]
    assert members(d) == [f"msg-{i}" for i in range(220) if not (unrestorable and i == 104)]
    # Nothing is left to restore, so the last pass requested no detail at all.
    assert not any(p.get("detail") is not None for p in pages)
    coverage = read(d)["coverage"]
    if unrestorable:
        assert retried == [True, False, False, False]
        assert source_cursor(d)["live"]["omitted"] == [104]
        assert coverage["reason"] == "archive_unconfirmed" and coverage["omitted_messages"] == 1
        assert not coverage["source_end_observed"]
    else:
        assert coverage["source_end_observed"] and coverage["omitted_messages"] == 0


async def test_unrestorable_row_below_the_first_window_does_not_stop_the_backfill(ready, mock):
    d = ready
    rows = turns(0, 2200)
    rows[1150]["attachment"] = "a" * 1100 * 1024
    paged_session(mock, rows)
    lows = []
    for _ in range(3):
        await d.session_archive.capture("h1", SID)
        lows.append(source_cursor(d)["live"]["low"])
    assert lows == [1200, 200, 0]
    assert members(d) == [f"msg-{i}" for i in range(2200) if i != 1150]
    coverage = read(d)["coverage"]
    assert coverage["reason"] == "archive_unconfirmed" and coverage["omitted_messages"] == 1


async def test_batch_byte_limit_leaves_older_rows_for_the_next_pass(ready, mock):
    d = ready
    # About 140 of these rows fit in one 2 MiB batch.
    paged_session(mock, turns(0, 600, size=15000))
    for _ in range(8):
        await d.session_archive.capture("h1", SID)
        coverage = read(d)["coverage"]
        if count(d, "session_archive_messages") < 600:
            assert coverage["reason"] == "backfill_pending"
        elif coverage["source_end_observed"]:
            break
    assert members(d) == [f"msg-{i}" for i in range(600)]
    assert coverage["source_end_observed"] and coverage["omitted_messages"] == 0


async def test_storage_limit_stops_backfill_with_the_same_reason(ready, mock, monkeypatch):
    d = ready
    paged_session(mock, turns(0, 2500))
    await d.session_archive.capture("h1", SID)
    old, cursor = read(d), source_cursor(d)
    monkeypatch.setattr(session_archive, "MAX_MESSAGES", 1500)
    await d.session_archive.capture("h1", SID)
    assert read(d)["source_status"] == "storage_limit"
    assert read(d)["snapshot_id"] == old["snapshot_id"] and read(d)["messages"] == old["messages"]
    assert source_cursor(d) == cursor
    assert count(d, "session_archive_messages") == 1000


async def test_host_without_paging_keeps_the_previous_capture(ready, mock):
    d = ready
    mock.archives[SID] = []
    mock.states[SID]["messages"] = turns(0, 1200)
    for _ in range(2):
        channels, pages = await capture_pass(d, mock)
        assert channels.count("claude:get-session-state") == 1 and not pages
    coverage = read(d)["coverage"]
    assert coverage["source_end_observed"] and coverage["omitted_messages"] == 200
    assert members(d) == [f"msg-{i}" for i in range(200, 1200)]
    assert "live" not in source_cursor(d)
