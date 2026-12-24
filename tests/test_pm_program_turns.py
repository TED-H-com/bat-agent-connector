"""Program discovery, fixed dispatch and original-turn evidence on the selected host."""
import uuid

import pytest

from bat_agent_connector import api_auth, pm_work_batches, repository_sync
from bat_agent_connector import pm_execution_runtime as execution
from bat_agent_connector import pm_execution_verification as verifier
from bat_agent_connector import pm_maintenance_repair_runtime as repair
from bat_agent_connector.operations import OpContext, StepFailed
from bat_agent_connector.task_verifier import ObservedVerifier, VerificationSettings
from tests import test_pm_execution_verification as verification
from tests import test_pm_maintenance_repair_runtime as runtime
from tests import test_pm_maintenance_repairs as repairs
from tests import test_pm_work_batches as batches
from tests.operation_helpers import settle_operations
from tests.test_checkpoints import bat_writes
from tests.test_confinement import enable_programs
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

REFUSED = 'AGENT_TURN_IDS_NOT_OFFERED'
TURNS = [('agy', 'completed'), ('grok', 'completed'), ('agy', 'unnamed'), ('grok', 'interrupted'),
         ('agy', 'aborted'), ('grok', 'error')]


@pytest.fixture
async def program(world, agent, mock, monkeypatch):
    fleet = world['d'].fleet
    await fleet.client('h1').close()
    enable_programs(mock, fleet)
    original = repairs.handoff_request

    async def selected(w):
        return await original(w, agent=agent)

    monkeypatch.setattr(repairs, 'handoff_request', selected)
    return agent


async def batch_request(w, agent):
    entry = await batches.selected(w, 'first')
    entry['handoff']['params']['agent'] = agent
    return batches.envelope(w, [entry])


@pytest.mark.parametrize('agent', ['agy', 'grok'])
@pytest.mark.parametrize('failure,code', [('unsupported', 'AGENT_NOT_OFFERED'),
                                          ('missing', 'AGENT_NOT_INSTALLED'), ('unnamed', REFUSED)])
async def test_batch_refuses_before_preparation(program, batch_ready, mock, failure, code):
    if failure == 'unsupported':
        del mock.bac.features['agents']
        await batch_ready['d'].fleet.client('h1').close()
    if failure == 'missing':
        for row in mock.bac.agents:
            row['available'] = False
    env = await batch_request(batch_ready, program)
    await batches.assert_batch_refusal(batch_ready, mock, env, code)
    assert mock.channels().count('bac:agents') == (0 if failure == 'unsupported' else 2)
    assert not bat_writes(mock)


@pytest.mark.parametrize('agent', ['agy', 'grok'])
async def test_repair_refuses_before_preparation(program, repair_ready, mock):
    await repairs.assert_repair_refusal(repair_ready, mock, REFUSED)
    assert mock.channels().count('bac:agents') == 1


@pytest.mark.parametrize('claim,code', [('pm_work_batch_parent', 'PM_EXECUTION_RUNTIME_UNPROVEN'),
                                        ('pm_maintenance_repair_parent', 'PM_REPAIR_RUNTIME_UNPROVEN')])
async def test_unproven_parent_fails_source_resolution(fixed, mock, claim, code):
    ops = fixed['d'].ops
    child = ops.create(batches.OWNER, **await batches.request(fixed))[0]
    ctx = OpContext(ops, child)
    ctx.op['external_refs'][claim] = 'unproven'
    with pytest.raises(StepFailed) as caught:
        await ctx.step('source.resolve', lambda: repository_sync.resolve(ctx))
    assert caught.value.code == code
    assert ops.get(child['operation_id'])['steps'][0]['status'] == 'failed'
    assert not bat_writes(mock) and not fixed['runner'].scripts


def program_events(sid, meta, prompt, ending, turn_id):
    events = []

    def emit(channel, **body):
        events.append({'seq': len(events) + 1, 'channel': 'claude:' + channel, 'params': {'sessionId': sid, **body}})

    def message(role, content, mid):
        emit('message', message={'sessionId': sid, 'id': mid, 'role': role, 'content': content,
                                 'timestamp': 1700000000000 + len(events)})

    message('user', prompt['content'], prompt['id'])
    active = dict(meta, isStreaming=True, numTurns=0, inputState=dict(meta['inputState'], pending=1))
    emit('status', meta=dict(active, runtimeStatus='starting'))
    emit('status', meta=dict(active, runtimeStatus=None))
    chunks = ['Review', ' the', ' candidate.']
    for chunk in chunks:
        emit('stream', data={'text': chunk, 'parentToolUseId': None})
    answer = ''.join(chunks)
    message('assistant', answer, 'reply')
    if not ending:
        return events
    terminal = {'reason': ending, 'sdkSessionId': meta['sdkSessionId']}
    if ending in {'completed', 'unnamed'}:
        emit('result', result={'subtype': 'success', 'result': answer, 'stop_reason': 'max_tokens',
                               'session_id': meta['sdkSessionId'], 'duration_ms': 25})
        terminal.update(reason='completed', result=answer)
    elif ending == 'error':
        message('system', 'Program stopped', 'failure')
        emit('error', error='Program stopped')
        terminal.pop('sdkSessionId')
    if ending != 'unnamed':
        terminal['turnId'] = turn_id
    emit('status', meta=dict(meta, isStreaming=False, runtimeStatus=None))
    emit('turn-end', payload=terminal)
    return events


@pytest.fixture
def native_replay(program, mock):
    mock.bac.enable_agents(turn_ids=True)
    state = {'ending': None, 'turn_id': 'batp-' + uuid.uuid4().hex}

    def sync(params):
        sid = params['sessionId']
        meta, messages = mock.metas[sid], mock.states[sid]['messages']
        cursor = params.get('cursor')
        if cursor is None:
            return {'mode': 'snapshot', 'sessionId': sid, 'cursor': {'epoch': 'epoch-' + sid, 'seq': 0},
                    'state': {'sessionId': sid, 'meta': meta, 'messages': messages, 'isStreaming': False}}
        meta['numTurns'] = int(bool(state['ending']))
        events = program_events(sid, meta, messages[0], state['ending'], state['turn_id']) if messages else []
        return {'mode': 'delta', 'sessionId': sid, 'cursor': dict(cursor, seq=len(events)),
                'events': events[cursor['seq']:], 'hasMore': False}

    mock.handlers['claude:sync-session'] = sync
    return state


def check_turn(mock, state, reader, proof, public):
    assert mock.channels().count('claude:start-session') == mock.channels().count('claude:send-message') == 1
    ending = state['ending']
    if ending == 'completed':
        assert reader['status'] == 'succeeded', reader['status_reason']
        assert proof['native_turn_id'] == public['native_turn_id'] == state['turn_id']
    else:
        assert reader['status'] == 'needs_attention'
        expected = 'native_terminal_identity_missing_or_changed' if ending == 'unnamed' else 'native_turn_' + ending
        assert reader['status_reason'] == expected
        assert proof is None and public is None


@pytest.mark.parametrize('agent,ending', TURNS)
async def test_batch_observes_program_turn(native_replay, batch_ready, mock, agent, ending):
    w, ops = batch_ready, batch_ready['d'].ops
    env = await batch_request(w, agent)
    condition = {**batches.CONDITION, 'command_digest': batches.evidence.digest(verifier.command_identity(COMMAND))}
    env['params']['entries'][0]['result_condition'] = condition
    parent = await batches.advance(w, ops.create(batches.OWNER, **env)[0])
    child = ops.get(batches.view(w, parent)['entries'][0]['operation_id'])
    assert child['status'] == 'succeeded', child['error_code']
    assert execution.origin(ops, child)['confinement']['evidence']['agent'] == agent
    if ending == 'completed':
        w['d'].adapter.verifier = ObservedVerifier(VerificationSettings(commands={child['params']['project_id']: COMMAND},
            artifact_dir=str(w['human'].parent / 'verifier-logs')))
        verifier.install(ops)
        api_auth.issue(ops.db, verification.OWNER.actor, sorted(verification.OWNER.scopes))
        w['child'] = child
        w['config'] = await verifier.configuration(ops, verification.OWNER, w['workspace_id'], child['operation_id'])
        result = await verification.execute(w)
        assert result['status'] == 'succeeded', result['status_reason']
        proof = batches.proof_request(w, parent, result['result']['reference'], condition=condition)
        receipt = ops.create(batches.OWNER, **proof)[0]
        await settle_operations(ops)
        assert ops.get(receipt['operation_id'])['status'] == 'succeeded'
    native_replay['ending'] = ending
    reader = await drive(w, child)
    check_turn(mock, native_replay, reader, execution.proof(ops, batches.OWNER, child), reader['result'])
    assert pm_work_batches._active(ops, batches.OWNER, parent) == int(ending != 'completed')


@pytest.mark.parametrize('agent,ending', TURNS)
async def test_repair_observes_program_turn(native_replay, observed, mock, agent, ending):
    w, ops = observed, observed['d'].ops
    assert repair.origin(ops, w['parent'])['confinement']['evidence']['agent'] == agent
    native_replay['ending'] = ending
    reader = await observe(w)
    current = repairs.view(w, w['parent'])
    check_turn(mock, native_replay, reader, repair.proof(ops, OWNER, w['parent']), current['runtime_completion'])
    assert current['capacity_held'] is (ending != 'completed')
