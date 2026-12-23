"""Claude children of a batch or a repair: refused unsent where the host cannot name turns, confirmed where it can."""
import pytest

from tests import test_pm_maintenance_repair_runtime as runtime
from tests import test_pm_maintenance_repairs as repairs
from tests import test_pm_work_batches as batches
from tests.mockbat import MockBac

world = runtime.world
pm = runtime.pm
ready = runtime.ready
fixed = runtime.fixed
batch_ready = batches.batch_ready
repair_ready = runtime.repair_ready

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

