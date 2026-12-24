"""Claude children of a batch or a repair: refused unsent where the host cannot name turns, confirmed where it can."""
import copy

import pytest

from bat_agent_connector import api_auth, bac, pm_runtime, pm_work_batches
from bat_agent_connector import pm_execution_runtime as execution
from bat_agent_connector import pm_execution_verification as verifier
from bat_agent_connector import pm_maintenance_repair_runtime as repair
from bat_agent_connector.client import BatClient
from bat_agent_connector.errors import BacUnavailable
from bat_agent_connector.task_verifier import ObservedVerifier, VerificationSettings
from tests import test_pm_execution_verification as verification
from tests import test_pm_maintenance_repair_runtime as runtime
from tests import test_pm_maintenance_repairs as repairs
from tests import test_pm_work_batches as batches
from tests.conftest import make_config
from tests.mockbat import MockBac, MockBat
from tests.operation_helpers import settle_operations
from tests.test_pm_execution_runtime import drive
from tests.test_pm_maintenance_repair_quality import COMMAND
from tests.test_pm_maintenance_repair_runtime import OWNER, observe

world = runtime.world
pm = runtime.pm
ready = runtime.ready
fixed = runtime.fixed
batch_ready = batches.batch_ready
repair_ready = runtime.repair_ready
quality_repair = runtime.quality_repair
original_publication_authority = runtime.original_publication_authority
publishing = runtime.publishing
observed = runtime.observed

REFUSED = 'CLAUDE_TURN_IDS_NOT_OFFERED'
# A host without BAC, one from before the feature, and one that names program turns but not Claude turns.
OLDER_HOSTS = ['plain', 'absent', 'programs_only']


async def older_host(w, mock, host):
    """Replace the fixture's host, which names Claude turns, with an older one."""
    await w['d'].fleet.client('h1').close()
    mock.bac = None if host == 'plain' else MockBac()
    if host == 'programs_only':
        mock.bac.enable_agents(turn_ids=True)
        mock.bac.features['claudeTurnIds'] = False


@pytest.fixture
def claude_agent(agent, monkeypatch):
    original = repairs.handoff_request

    async def selected(w):
        return await original(w, **({} if agent is None else {'agent': agent}))

    monkeypatch.setattr(repairs, 'handoff_request', selected)
    return agent


def no_turn_reads(mock):
    assert 'bac:agents' not in mock.channels() and 'bac:claude-turn' not in mock.channels()


@pytest.mark.parametrize('agent', ['claude', None])
@pytest.mark.parametrize('host', OLDER_HOSTS)
async def test_batch_refuses_claude_child_before_preparation(batch_ready, mock, agent, host):
    await older_host(batch_ready, mock, host)
    entry = await batches.selected(batch_ready, 'first')
    entry['handoff']['params'].pop('agent', None)
    if agent is not None:
        entry['handoff']['params']['agent'] = agent
    await batches.assert_batch_refusal(batch_ready, mock, batches.envelope(batch_ready, [entry]), REFUSED)
    no_turn_reads(mock)


@pytest.mark.parametrize('agent', ['claude', None])
@pytest.mark.parametrize('host', OLDER_HOSTS)
async def test_repair_refuses_claude_child_before_preparation(claude_agent, repair_ready, mock, host):
    await older_host(repair_ready, mock, host)
    await repairs.assert_repair_refusal(repair_ready, mock, REFUSED)
    no_turn_reads(mock)



TURN_ID = 'batp-' + '7' * 32


def sdk(sid):
    return 'sdk-claude-' + sid


def claude_events(sid, meta, send, state):
    """One Claude turn in the host's order: user echo, statuses without an SDK ID until the SDK's first
    frame, then the bound ID, the reply, the SDK result and a terminal without turnId."""
    events = []

    def emit(channel, **body):
        events.append({'seq': len(events) + 1, 'channel': 'claude:' + channel, 'params': {'sessionId': sid, **body}})

    def status(**changes):
        emit('status', meta=dict(meta, isStreaming=True, numTurns=0,
                                 inputState=dict(meta['inputState'], received=1, pending=1), **changes))

    emit('message', message={'sessionId': sid, 'id': send['clientMessageId'], 'role': 'user',
                             'content': send['prompt'], 'timestamp': 1700000000000})
    status(sdkSessionId=None, runtimeStatus='starting')
    status(sdkSessionId=None, runtimeStatus=None)
    emit('stream', data={'text': 'Candidate recorded.', 'parentToolUseId': None})
    if state['ending'] is None:
        return events
    status(sdkSessionId=sdk(sid), runtimeStatus=None)
    if state['changed'] is not None:
        status(sdkSessionId=None if state['changed'] == 'null' else 'sdk-replaced', runtimeStatus=None)
    emit('message', message={'sessionId': sid, 'id': 'reply', 'role': 'assistant', 'content': 'Candidate recorded.',
                             'timestamp': 1700000000001})
    for _ in range(state['terminals']):
        emit('result', result={'subtype': 'success', 'result': 'Candidate recorded.', 'session_id': sdk(sid)})
        emit('status', meta=dict(meta, sdkSessionId=sdk(sid), isStreaming=False, numTurns=1,
                                 inputState=dict(meta['inputState'], received=1, pending=0)))
        emit('turn-end', payload={'reason': 'completed', 'result': 'Candidate recorded.', 'sdkSessionId': sdk(sid)})
    return events


@pytest.fixture
def native_replay(mock):
    """claude:sync-session for a new Claude session; claude:get-session-meta follows its counters."""
    state = {'ending': None, 'terminals': 1, 'changed': None, 'reply': {'state': 'unknown'}, 'metas': {}}

    def sync(params):
        sid = params['sessionId']
        meta = mock.metas[sid]
        if 'inputState' not in meta:
            meta.update(sdkSessionId=None, numTurns=0, inputState={'schema': repair.INPUT_SCHEMA, 'epoch': 'c' * 32,
                                                                   'received': 0, 'pending': 0})
        cursor = params.get('cursor')
        if cursor is None:
            return {'mode': 'snapshot', 'sessionId': sid, 'cursor': {'epoch': 'epoch-' + sid, 'seq': 0},
                    'state': {'sessionId': sid, 'meta': copy.deepcopy(meta), 'messages': [], 'isStreaming': False}}
        send = next((call['params'] for call in mock.invokes if call['channel'] == 'claude:send-message'
                     and call['params']['sessionId'] == sid), None)
        original = state['metas'].setdefault(sid, copy.deepcopy(meta))
        events = claude_events(sid, original, send, state) if send else []
        if send and state['ending'] is not None:
            meta.update(sdkSessionId=sdk(sid), numTurns=1, isStreaming=False,
                        inputState=dict(original['inputState'], received=1, pending=0))
        return {'mode': 'delta', 'sessionId': sid, 'cursor': dict(cursor, seq=len(events)),
                'events': events[cursor['seq']:], 'hasMore': False}

    mock.handlers['claude:sync-session'] = sync
    return state


def answer(mock, state, child):
    """The host's record of the child's prompt follows the test's state."""
    sid = child['result']['session_id']
    mock.bac.claude_turns[sid, 'batc-' + child['operation_id']] = lambda: state['reply']
    return sid


def ended(sid, reason='completed'):
    return {'state': 'ended', 'turnId': TURN_ID, 'reason': reason, 'sdkSessionId': sdk(sid)}


def record_reads(mock):
    return [frame['params'] for frame in mock.bac.frames if frame.get('channel') == 'bac:claude-turn']


def unbound_origin(document):
    assert document['confinement']['evidence']['agent'] == 'claude'
    assert document['status'] == 'captured' and document['sdk_session_id'] is None
    assert document['sdk_session_bound'] is False
    assert (document['input_state']['received'], document['input_state']['pending']) == (0, 0)


async def claude_batch(w, mock, verified):
    ops = w['d'].ops
    entry = await batches.selected(w, 'first')
    entry['handoff']['params']['agent'] = 'claude'
    env = batches.envelope(w, [entry])
    condition = {**batches.CONDITION, 'command_digest': batches.evidence.digest(verifier.command_identity(COMMAND))}
    env['params']['entries'][0]['result_condition'] = condition
    parent = await batches.advance(w, ops.create(batches.OWNER, **env)[0])
    child = ops.get(batches.view(w, parent)['entries'][0]['operation_id'])
    assert child['status'] == 'succeeded', child['error_code']
    unbound_origin(execution.origin(ops, child))
    if verified:
        w['d'].adapter.verifier = ObservedVerifier(VerificationSettings(commands={child['params']['project_id']: COMMAND},
            artifact_dir=str(w['human'].parent / 'verifier-logs')))
        verifier.install(ops)
        api_auth.issue(ops.db, verification.OWNER.actor, sorted(verification.OWNER.scopes))
        w['child'] = child
        w['config'] = await verifier.configuration(ops, verification.OWNER, w['workspace_id'], child['operation_id'])
        result = await verification.execute(w)
        assert result['status'] == 'succeeded', result['status_reason']
        receipt = ops.create(batches.OWNER, **batches.proof_request(w, parent, result['result']['reference'],
                                                                    condition=condition))[0]
        await settle_operations(ops)
        assert ops.get(receipt['operation_id'])['status'] == 'succeeded'
    return parent, child


def single_send(mock):
    assert mock.channels().count('claude:start-session') == mock.channels().count('claude:send-message') == 1


async def test_batch_confirms_claude_turn_from_host_record(native_replay, batch_ready, mock):
    w, ops = batch_ready, batch_ready['d'].ops
    parent, child = await claude_batch(w, mock, verified=True)
    sid = answer(mock, native_replay, child)
    native_replay.update(ending='completed', reply=ended(sid))
    reader = await drive(w, child)
    assert reader['status'] == 'succeeded', reader['status_reason']
    proof = execution.proof(ops, batches.OWNER, child)
    assert proof['native_turn_id'] == reader['result']['native_turn_id'] == TURN_ID
    assert proof['sdk_session_id'] == sdk(sid)
    assert record_reads(mock) == [{'sessionId': sid, 'clientMessageId': 'batc-' + child['operation_id']}]
    single_send(mock)
    assert pm_work_batches._active(ops, batches.OWNER, parent) == 0


async def test_repair_confirms_claude_turn_from_host_record(native_replay, observed, mock):
    w, ops = observed, observed['d'].ops
    unbound_origin(repair.origin(ops, w['parent']))
    child = ops.get(w['child']['operation_id'])
    sid = answer(mock, native_replay, child)
    native_replay.update(ending='completed', reply=ended(sid))
    reader = await observe(w)
    assert reader['status'] == 'succeeded', reader['status_reason']
    proof = repair.proof(ops, OWNER, w['parent'])
    assert (proof['native_turn_id'], proof['sdk_session_id']) == (TURN_ID, sdk(sid))
    assert record_reads(mock) == [{'sessionId': sid, 'clientMessageId': 'batc-' + child['operation_id']}]
    single_send(mock)
    assert not repairs.view(w, w['parent'])['capacity_held']


async def test_open_claude_turn_waits_then_confirms(native_replay, observed, mock):
    w, ops = observed, observed['d'].ops
    sid = answer(mock, native_replay, ops.get(w['child']['operation_id']))
    native_replay.update(ending='completed', reply={'state': 'open', 'turnId': TURN_ID})
    reader = await observe(w)
    assert (reader['status'], reader['status_reason']) == ('waiting_external',
        'Awaiting original native completion and settled delivery')
    assert repair.proof(ops, OWNER, w['parent']) is None and repairs.view(w, w['parent'])['capacity_held']
    native_replay['reply'] = ended(sid)
    reader = await observe(w)
    assert reader['status'] == 'succeeded', reader['status_reason']
    assert repair.proof(ops, OWNER, w['parent'])['native_turn_id'] == TURN_ID
    assert len(record_reads(mock)) == 2
    single_send(mock)


@pytest.mark.parametrize('reply,reason', [
    ({'state': 'unknown'}, 'native_turn_record_unknown'),
    ({'state': 'ended', 'turnId': 'local-1'}, 'native_turn_record_invalid'),
    ('interrupted', 'native_turn_interrupted'),
])
async def test_undecided_claude_turn_holds_capacity_without_resend(native_replay, observed, mock, reply, reason):
    w, ops = observed, observed['d'].ops
    sid = answer(mock, native_replay, ops.get(w['child']['operation_id']))
    native_replay.update(ending='completed', reply=ended(sid, reply) if isinstance(reply, str) else reply)
    reader = await observe(w)
    assert (reader['status'], reader['status_reason']) == ('needs_attention', reason)
    again = await observe(w)
    assert (again['status'], again['status_reason']) == ('needs_attention', reason)
    assert len(record_reads(mock)) == 1
    single_send(mock)
    assert repair.proof(ops, OWNER, w['parent']) is None and repairs.view(w, w['parent'])['capacity_held']


@pytest.mark.parametrize('change,reason', [('terminals', 'multiple_native_terminals'),
                                           ('other', 'native_session_changed'), ('null', 'native_session_changed')])
async def test_batch_claude_turn_identity_rules(native_replay, batch_ready, mock, change, reason):
    w, ops = batch_ready, batch_ready['d'].ops
    parent, child = await claude_batch(w, mock, verified=False)
    sid = answer(mock, native_replay, child)
    native_replay.update(ending='completed', reply=ended(sid))
    if change == 'terminals':
        native_replay['terminals'] = 2
    else:
        native_replay['changed'] = change
    reader = await drive(w, child)
    assert (reader['status'], reader['status_reason']) == ('needs_attention', reason)
    assert not record_reads(mock)
    single_send(mock)
    assert pm_work_batches._active(ops, batches.OWNER, parent) == 1


@pytest.mark.parametrize('value,expected', [
    ({'state': 'unknown', 'turnId': 'ignored'}, {'state': 'unknown'}),
    ({'state': 'open', 'turnId': TURN_ID, 'extra': 1}, {'state': 'open', 'turnId': TURN_ID}),
    ({'state': 'ended', 'turnId': TURN_ID, 'reason': 'completed', 'sdkSessionId': None},
     {'state': 'ended', 'turnId': TURN_ID, 'reason': 'completed', 'sdkSessionId': None}),
    ({'state': 'ended', 'turnId': TURN_ID, 'reason': 'aborted', 'sdkSessionId': 'sdk-1'},
     {'state': 'ended', 'turnId': TURN_ID, 'reason': 'aborted', 'sdkSessionId': 'sdk-1'}),
])
def test_parse_claude_turn(value, expected):
    assert bac.parse_claude_turn(value) == expected


@pytest.mark.parametrize('value', [
    None, [], {}, {'state': 'closed', 'turnId': TURN_ID}, {'state': 'open'}, {'state': 'open', 'turnId': 'batp-' + 'A' * 32},
    {'state': 'open', 'turnId': 'batp-' + '7' * 31}, {'state': 'open', 'turnId': 'turn-' + '7' * 32},
    {'state': 'ended', 'turnId': TURN_ID, 'sdkSessionId': None},
    {'state': 'ended', 'turnId': TURN_ID, 'reason': '', 'sdkSessionId': None},
    {'state': 'ended', 'turnId': TURN_ID, 'reason': 'x\0', 'sdkSessionId': None},
    {'state': 'ended', 'turnId': TURN_ID, 'reason': 'completed'},
    {'state': 'ended', 'turnId': TURN_ID, 'reason': 'completed', 'sdkSessionId': 5},
])
def test_reject_bad_claude_turn(value):
    with pytest.raises(ValueError, match='invalid_reply'):
        bac.parse_claude_turn(value)


@pytest.fixture
async def connection():
    mock = MockBat(bac=True)
    await mock.start()
    client = BatClient(make_config(mock, writes=False).host('h1'), device_id='test')
    try:
        yield mock, client
    finally:
        await client.close()
        await mock.stop()


async def test_claude_turn_read_needs_the_feature(connection):
    mock, client = connection
    assert not await client.bac_claude_turn_ids()
    with pytest.raises(BacUnavailable):
        await client.bac_claude_turn('session-1', 'batc-op_1')
    record = await pm_runtime.read_claude_turn(client, 'session-1', 'batc-op_1', {'epoch': 'e', 'seq': 3})
    assert (record['reply'], record['reason']) == (None, 'native_turn_record_unavailable')
    assert not [frame for frame in mock.bac.frames if frame['channel'] == 'bac:claude-turn']
    await client.close()
    mock.bac.enable_claude_turns()
    mock.bac.claude_turns['session-1', 'batc-op_1'] = ended('session-1')
    assert await client.bac_claude_turn_ids()
    assert await client.bac_claude_turn('session-1', 'batc-op_1') == ended('session-1')
    assert await client.bac_claude_turn('session-1', 'batc-op_2') == {'state': 'unknown'}
    read = [frame for frame in mock.bac.frames if frame['channel'] == 'bac:claude-turn'][0]
    assert read == {'type': 'invoke', 'id': read['id'], 'channel': 'bac:claude-turn',
                    'params': {'sessionId': 'session-1', 'clientMessageId': 'batc-op_1'}}
    mock.bac.result_override['bac:claude-turn'] = {'ok': True, 'value': {'state': 'open', 'turnId': 'local-2'}}
    record = await pm_runtime.read_claude_turn(client, 'session-1', 'batc-op_1', {'epoch': 'e', 'seq': 3})
    assert record == {'schema': pm_runtime.CLAUDE_TURN_RECORD, 'session_id': 'session-1',
                      'client_message_id': 'batc-op_1', 'read_cursor': {'epoch': 'e', 'seq': 3}, 'reply': None,
                      'reason': 'native_turn_record_invalid'}
