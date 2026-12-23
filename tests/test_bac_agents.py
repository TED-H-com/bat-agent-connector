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


@pytest.mark.parametrize("feature", ["agents", "agentTurnIds"])
def test_agents_requires_boolean_feature(feature):
    host = MockBac()
    host.features[feature] = 1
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


@pytest.mark.parametrize(("turn_ids", "claude_turn_ids"), [(False, False), (True, False), (False, True)])
async def test_agents_read(connection, turn_ids, claude_turn_ids):
    mock, client = connection
    mock.bac.enable_agents(turn_ids=turn_ids)
    if claude_turn_ids:
        mock.bac.enable_claude_turns()
    assert await client.bac_agents() == {"hostId": mock.bac.host_id, "agents": list(MockBac.AGENTS),
                                         "turn_ids": turn_ids, "claude_turn_ids": claude_turn_ids}
    assert client.bac.features["agentTurnIds"] is turn_ids
    assert client.bac.features["claudeTurnIds"] is claude_turn_ids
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
        mock.bac.features["agentTurnIds"] = True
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


async def test_turn_ids_come_from_the_connection_that_answered(connection, monkeypatch):
    mock, client = connection
    mock.bac.enable_agents(turn_ids=True)
    mock.bac.enable_claude_turns()
    roundtrip = client._roundtrip

    async def close_after_reply(frame, *args, **kwargs):
        reply = await roundtrip(frame, *args, **kwargs)
        if frame.get("channel") == "bac:agents":
            await client.close()
        return reply

    monkeypatch.setattr(client, "_roundtrip", close_after_reply)
    listing = await client.bac_agents()
    assert listing["turn_ids"] is True and listing["claude_turn_ids"] is True
    assert client.bac is None


@pytest.mark.parametrize("operation", [False, True])
@pytest.mark.parametrize("reason", ["contract", "feature", "failed", "pending", "identifier"])
async def test_start_discovery_failure(connection, monkeypatch, reason, operation):
    from types import SimpleNamespace

    from bat_agent_connector.confinement import ConfinementRefused, guard_start_agent
    from bat_agent_connector.operations import StepFailed

    mock, client = connection
    fleet = SimpleNamespace(client=lambda host: client)
    if reason == "contract":
        mock.bac = None
    elif reason == "failed":
        mock.bac.storage_error = "STORAGE_UNAVAILABLE"
    elif reason == "pending":
        await client.connect()
        client.bac = None
    elif reason == "identifier":
        async def invalid():
            return await client.bac_session_locate("")

        monkeypatch.setattr(client, "bac_agents", invalid)
    missing = reason in {"contract", "feature", "failed"}
    expected = ConfinementRefused if missing else StepFailed if operation else BacUnavailable
    with pytest.raises(expected) as caught:
        await guard_start_agent(fleet, "h1", "agy", "agy-agent", operation=operation)
    if missing:
        assert caught.value.code == "AGENT_NOT_OFFERED"
        assert caught.value.sent is False
    elif operation:
        assert caught.value.code == "START_NOT_SENT"
        assert caught.value.__cause__.reason == reason
    else:
        assert caught.value.reason == reason
    assert "bac:agents" not in mock.channels()
