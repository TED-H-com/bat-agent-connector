"""Agents offered by a negotiated host."""
import pytest

from bat_agent_connector import bac
from bat_agent_connector.client import BatClient
from bat_agent_connector.errors import BacReplyError, BacUnavailable, InvokeError
from tests.conftest import make_config
from tests.mockbat import MockBac, MockBat

HOST = "h_" + "1" * 32
ROW = {"id": "agy", "name": "Antigravity", "presets": ["agy-agent"],
       "available": True, "signIn": ""}


def test_parse_agents():
    reply = {"hostId": HOST, "agents": [dict(ROW, extra="ignored")]}
    parsed = bac.parse_agents(reply, host_id=HOST)
    assert parsed == {"hostId": HOST, "agents": [ROW]}
    assert parsed["agents"][0]["presets"] is not ROW["presets"]


@pytest.mark.parametrize("reply", [
    None, {"hostId": "other", "agents": []}, {"hostId": HOST, "agents": {}},
    {"hostId": HOST, "agents": [dict(ROW, id=str(i)) for i in range(65)]},
    {"hostId": HOST, "agents": [None]}, {"hostId": HOST, "agents": [ROW, ROW]},
    *({"hostId": HOST, "agents": [ROW | bad]} for bad in (
        {"id": ""}, {"name": ""}, {"name": "名" * 342}, {"id": "a\0b"}, {"signIn": None},
        {"signIn": "x\0"}, {"available": 1}, {"presets": "agy-agent"}, {"presets": [""]},
        {"presets": ["x"] * 17},
    )),
])
def test_reject_bad_agents(reply):
    with pytest.raises(ValueError, match="invalid_reply"):
        bac.parse_agents(reply, host_id=HOST)


def test_agents_requires_boolean_feature():
    host = MockBac()
    host.features["agents"] = 1
    with pytest.raises(ValueError, match="invalid_reply"):
        bac.validate_hello(host.hello_value())


@pytest.fixture
async def connection():
    mock = MockBat(bac=True)
    await mock.start()
    client = BatClient(make_config(mock, writes=False).host("h1"), device_id="test")
    try:
        yield mock, client
    finally:
        await client.close()
        await mock.stop()


async def test_agents_read(connection):
    mock, client = connection
    mock.bac.enable_agents()
    assert await client.bac_agents() == {"hostId": mock.bac.host_id, "agents": list(MockBac.AGENTS)}
    assert client.bac_supports("agents")
    hello, read = mock.bac.frames
    assert hello["channel"] == "bac:hello"
    assert read == {"type": "invoke", "id": read["id"], "channel": "bac:agents", "params": {}}
    assert read["id"].startswith("batc-")


@pytest.mark.parametrize("feature", ["absent", "off", "no_bac"])
async def test_no_agents_frame(connection, feature):
    mock, client = connection
    if feature == "no_bac":
        mock.bac = None
    elif feature == "off":
        mock.bac.features["agents"] = False
    else:
        assert "agents" not in mock.bac.features
    with pytest.raises(BacUnavailable):
        await client.bac_agents()
    assert not client.bac_supports("agents")
    assert not any(frame.get("channel") == "bac:agents" for frame in mock.frames)


async def test_agents_read_errors(connection):
    mock, client = connection
    mock.bac.enable_agents([dict(ROW, available=1)])
    with pytest.raises(InvokeError, match="invalid BAC reply"):
        await client.bac_agents()
    mock.bac.agents_error = "AGENT_REQUEST_FAILED"
    with pytest.raises(BacReplyError) as caught:
        await client.bac_agents()
    assert caught.value.code == "AGENT_REQUEST_FAILED"
    assert caught.value.retryable is False
