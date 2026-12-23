"""A capture that refuses before the first prompt fails the child unsent and frees its reservations."""
import json

import pytest

from bat_agent_connector import pm_maintenance_repairs, pm_work_batches
from tests import test_pm_maintenance_repair_runtime as runtime
from tests import test_pm_maintenance_repairs as repairs
from tests import test_pm_work_batches as batches
from tests.test_checkpoints import bat_writes
from tests.test_pm_workspace_wip import install, read

world = runtime.world
pm = runtime.pm
ready = runtime.ready
fixed = runtime.fixed
batch_ready = batches.batch_ready
repair_ready = runtime.repair_ready

# Each kind is refused while the capture reads the new session, before any send frame.
REFUSALS = {'not_fresh': ('PM_SESSION_NOT_FRESH', 'PM_SESSION_NOT_FRESH'),
            'input': ('PM_EXECUTION_RUNTIME_INPUT_NOT_FRESH', 'PM_REPAIR_RUNTIME_INPUT_NOT_FRESH'),
            'confinement': ('CONFINEMENT_MISMATCH', 'CONFINEMENT_MISMATCH')}


@pytest.fixture
def codex_repair(monkeypatch):
    original = repairs.handoff_request

    async def codex(w):
        return await original(w, agent='codex')

    monkeypatch.setattr(repairs, 'handoff_request', codex)


@pytest.fixture
def refusing_replay(mock, refusal):
    def sync(params):
        sid = params['sessionId']
        meta = dict(mock.metas[sid], sdkSessionId='native-' + sid, numTurns=0,
                    inputState={'schema': 'bat_input_state_v1', 'epoch': 'a' * 32, 'received': 0, 'pending': 0})
        messages = []
        if refusal == 'not_fresh':
            messages = [{'id': 'earlier-input', 'role': 'user', 'content': 'An instruction before this child'}]
        elif refusal == 'input':
            meta['inputState']['received'] = 1
        else:
            meta['codexSandboxMode'] = 'danger-full-access'
        return {'mode': 'snapshot', 'sessionId': sid, 'cursor': {'epoch': 'epoch-' + sid, 'seq': 0},
                'state': {'sessionId': sid, 'meta': meta, 'messages': messages, 'isStreaming': False}}

    mock.handlers['claude:sync-session'] = sync


def assert_unsent(ops, mock, child, code):
    assert (child['status'], child['error_code']) == ('failed', code), child
    assert [(s['name'], s['status']) for s in child['steps']][-1] == ('send', 'failed')
    row = ops.db.execute("SELECT response FROM operation_steps WHERE operation_id=? AND name='send'",
                         (child['operation_id'],)).fetchone()
    assert json.loads(row[0]) == {'message_id': 'batc-' + child['operation_id'], 'accepted': False}
    assert 'claude:sync-session' in mock.channels()
    assert 'claude:send-message' not in mock.channels()
    assert [call['channel'] for call in bat_writes(mock)] == ['claude:start-session']


@pytest.mark.parametrize('refusal', sorted(REFUSALS))
async def test_batch_child_fails_unsent_and_releases_its_slot(refusing_replay, batch_ready, mock, refusal):
    w, ops = batch_ready, batch_ready['d'].ops
    install(ops)
    entry = await batches.selected(w, 'first')
    entry['handoff']['params']['agent'] = 'codex'
    parent = await batches.advance(w, ops.create(batches.OWNER, **batches.envelope(w, [entry]))[0])
    child = ops.get(batches.view(w, parent)['entries'][0]['operation_id'])
    assert_unsent(ops, mock, child, REFUSALS[refusal][0])
    assert pm_work_batches._active(ops, batches.OWNER, parent) == 0
    value = read(ops, w['target'], batches.OWNER)
    assert value['coverage']['status'] == 'complete', value
    assert value['breakdown']['unresolved_execution'] == 0, value


@pytest.mark.parametrize('refusal', sorted(REFUSALS))
async def test_repair_child_fails_unsent_and_releases_capacity(codex_repair, refusing_replay, repair_ready, mock,
                                                               refusal):
    w, ops = repair_ready, repair_ready['d'].ops
    parent = await repairs.advance(w, ops.create(repairs.OWNER, **repairs.request(w))[0])
    current = repairs.view(w, parent)
    child = ops.get(current['child']['operation_id'])
    assert_unsent(ops, mock, child, REFUSALS[refusal][1])
    assert (parent['status'], parent['result']['outcome']) == ('succeeded', 'no_runtime_started')
    assert not current['capacity_held']
    assert pm_maintenance_repairs._never_started(ops, parent)
