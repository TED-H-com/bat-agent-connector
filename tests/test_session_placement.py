"""An explicit registration read shares observation authority and leaves evidence intact."""
import asyncio
import copy
from datetime import datetime, timedelta

import pytest

from bat_agent_connector import api_auth, registry
from bat_agent_connector import session_observation as observation
from bat_agent_connector.operations import OperationError
from tests import test_api_v1 as api
from tests.conftest import adopt
from tests.mockbat import MockBac
from tests.test_session_observation import eventually

daemon = api.daemon
served = api.served
SID = api.MANUAL
METHOD = "session_placement_get"
CHANNEL = "bac:session-locate"
TARGET = {"host": "h1", "session_id": SID}
READER = api_auth.Principal("reader", frozenset({"observe"}))


def observe(d, sid=SID, origin="manual", gone=None):
    d.journal.db.execute("""INSERT INTO sessions_observed
        (host,session_id,body,digest,provenance,api_access,first_seen_at,last_seen_at,gone_at)
        VALUES ('h1',?,'{}','digest',?,'read_only',1,2,?)""", (sid, origin, gone))


@pytest.fixture
async def central(served, mock):
    d, _ = served
    mock.bac = MockBac()
    mock.bac.enable_workspace(mock)
    observe(d)
    yield d
    assert set(mock.channels()) <= {"bac:hello", CHANNEL}
    assert d.api.session_observation.active == 0


def locate(d, principal=READER, **target):
    return d.api.session_observation.request(principal, METHOD, {**TARGET, **target})


def live(window="detached", profile="default"):
    return {"profileId": profile, "workspaceId": "ws-2", "terminalId": SID,
            "windowId": window, "source": "live", "profileRevision": "sha256:" + "a" * 64}


def unavailable(status, reason, sid=SID, profile="default"):
    return {"version": 1, "host": "h1", "session_id": sid, "profile_id": profile,
            "scope": "configured_profile", "status": status, "reason": reason, "observed_at": None,
            "consistency": None, "atomic": None, "disposition": None, "locations": None}


@pytest.mark.parametrize("count,disposition", [(0, "unregistered"), (1, "located"), (3, "ambiguous")])
async def test_profile_scope_preserves_order_and_inventory(central, mock, count, disposition):
    d = central
    mock.bac.extra_locations = [live(profile="other")]
    if not count:
        mock.ws_doc["terminals"] = []
    if count == 3:
        mock.bac.extra_locations += [live(), live("second")]
    before = copy.deepcopy(mock.ws_doc)
    changes = d.journal.db.total_changes
    result = await locate(d)
    assert datetime.fromisoformat(result["observed_at"].replace("Z", "+00:00")).utcoffset() == timedelta()
    rows = [{"profile_id": "default", "workspace_id": ws, "terminal_id": SID, "window_id": win, "source": source}
            for ws, win, source in [("ws-1", None, "persisted"), ("ws-2", "detached", "live"),
                                    ("ws-2", "second", "live")][:count]]
    assert result == {**unavailable("available", None), "observed_at": result["observed_at"],
                      "consistency": "sequential", "atomic": False, "disposition": disposition, "locations": rows}
    assert mock.channels() == ["bac:hello", CHANNEL]
    assert d.inventory.fleet.client("h1").connected and not d.fleet._clients
    assert d.journal.db.total_changes == changes and mock.ws_doc == before


@pytest.mark.parametrize("origin,gone", [("manual", None), ("connector_managed", None), ("unknown", None), ("manual", 3)])
async def test_exact_short_observation_including_gone(central, mock, origin, gone):
    observe(central, "x", origin, gone)
    central.inventory.config.host("h1").profile_id = "work"
    mock.bac.extra_locations = [{**live(profile="work"), "terminalId": "x"}]
    result = await locate(central, session_id="x")
    assert result["profile_id"] == "work" and result["locations"][0]["terminal_id"] == "x"


@pytest.mark.parametrize("target", [{"host": "absent"}, {"session_id": SID[:-1]}, {"session_id": SID + " "},
                                    {"session_id": "registry-only"}, {"session_id": "unknown"}])
async def test_no_synthetic_or_prefix_target(central, mock, target):
    adopt("registry-only")
    assert registry.get("h1", "registry-only")
    with pytest.raises(OperationError) as error:
        await locate(central, **target)
    assert error.value.status == 404 and not mock.frames


@pytest.mark.parametrize("sid,profile", [("設", "default"), ("a b", "default"), (SID, "a:b")])
async def test_unaddressable_before_connect(central, mock, sid, profile):
    if sid != SID:
        observe(central, sid)
    central.inventory.config.host("h1").profile_id = profile
    assert await locate(central, session_id=sid) == unavailable(
        "unaddressable", "identifier_not_supported", sid, profile)
    assert not mock.frames and not mock.conns and not central.inventory.fleet._clients


@pytest.mark.parametrize("mode,status,reason,frames", [
    ("upstream", "unsupported", "host_contract_unsupported", 0),
    ("unsupported", "unsupported", "host_contract_unsupported", 0),
    ("disabled", "unsupported", "session_locate_unsupported", 0),
    ("refused", "unavailable", "negotiation_unavailable", 0),
    ("malformed", "unavailable", "negotiation_unavailable", 0),
    ("scan", "unavailable", "host_read_failed", 1),
    ("size", "unavailable", "host_read_failed", 1),
    ("wrong_terminal", "unavailable", "invalid_reply", 1),
    ("wrong_host", "unavailable", "invalid_reply", 1),
    ("limit", "unavailable", "invalid_reply", 1),
    ("disconnect", "unavailable", "connection_failed", 3),
    ("timeout", "unavailable", "timeout", 1),
    ("deadline", "unavailable", "timeout", 0),
])
async def test_failure_projection(central, mock, monkeypatch, mode, status, reason, frames):
    b = mock.bac
    if mode == "upstream":
        mock.bac = None
    elif mode == "unsupported":
        b.advertisement = {"protocol": "bac/2", "minor": 0}
    elif mode == "disabled":
        b.features["sessionLocate"] = False
    elif mode == "refused":
        b.storage_error = "STORAGE_UNAVAILABLE"
    elif mode == "malformed":
        b.hello_result = {}
    elif mode == "scan":
        b.locate_error = "LOCATION_UNAVAILABLE"
        b.failed_profiles = ["other"]
    elif mode == "size":
        b.locate_error = "LOCATION_TOO_LARGE"
    elif mode == "wrong_terminal":
        b.extra_locations = [{**live(), "terminalId": "different"}]
    elif mode == "wrong_host":
        b.locate_host_id = "h_" + "b" * 32
    elif mode == "limit":
        b.limits["locationMatches"] = 1
        b.extra_locations = [live(profile="other")]
    elif mode == "disconnect":
        b.disconnect_locate = True
    elif mode == "timeout":
        b.drop_feature_replies = True
        monkeypatch.setattr("bat_agent_connector.client.timeout_for", lambda channel: .05 if channel == CHANNEL else 10)
    elif mode == "deadline":
        monkeypatch.setattr(observation, "READ_DEADLINE", .1)
        b.drop_hello = True
    changes = central.journal.db.total_changes
    assert await locate(central) == unavailable(status, reason)
    assert mock.channels().count(CHANNEL) == frames
    assert central.journal.db.total_changes == changes


async def test_reconnect_refuses_identity_change(central, mock):
    assert (await locate(central))["status"] == "available"
    mock.bac.host_id = "h_" + "f" * 32
    await mock.drop_all()
    assert await locate(central) == unavailable("unavailable", "negotiation_unavailable")
    assert mock.channels().count(CHANNEL) == 1


def hide_source(d):
    d.journal.db.execute("INSERT INTO pm_source_lineage VALUES('session',?,'missing','missing')", ("h1/" + SID,))


async def test_hidden_even_for_admin(central, mock):
    hide_source(central)
    with pytest.raises(OperationError) as error:
        await locate(central, api_auth.Principal("admin", frozenset(), admin=True))
    assert error.value.status == 404 and not mock.frames


@pytest.mark.parametrize("change", ["row", "profile", "client", "config", "lineage"])
async def test_recheck_during_delayed_reply(central, mock, change):
    d = central
    fleet = d.inventory.fleet
    mock.bac.locate_gate = asyncio.Event()
    task = asyncio.create_task(locate(d))
    try:
        await eventually(lambda: task.done() or CHANNEL in mock.channels())
        if task.done():
            await task
        client = fleet.client("h1")
        if change == "row":
            d.journal.db.execute("DELETE FROM sessions_observed")
        elif change == "profile":
            fleet.config.host("h1").profile_id = "changed"
        elif change == "client":
            fleet._clients.pop("h1")
        elif change == "config":
            fleet.config = copy.copy(fleet.config)
        else:
            hide_source(d)
        mock.bac.locate_gate.set()
        with pytest.raises(OperationError) as error:
            await task
        assert (error.value.status, error.value.code) == (
            (404, "NOT_FOUND") if change == "lineage" else (409, "PLACEMENT_TARGET_CHANGED"))
        assert mock.channels().count(CHANNEL) == 1
    finally:
        mock.bac.locate_gate.set()
        if change == "client" and "client" in locals():
            await client.close()


@pytest.mark.parametrize("bound", ["MAX_ACTIVE", "MAX_PER_ACTOR", "MAX_PER_HOST"])
async def test_shared_limits_and_cancellation(central, mock, monkeypatch, bound):
    monkeypatch.setattr(observation, bound, 1)
    mock.bac.drop_feature_replies = True
    service = central.api.session_observation
    task = asyncio.create_task(locate(central))
    try:
        await eventually(lambda: task.done() or CHANNEL in mock.channels())
        if task.done():
            await task
        with pytest.raises(OperationError) as error:
            await service.request(READER, "session_read", TARGET)
        assert (error.value.status, error.value.code) == (429, "OBSERVATION_BUSY")
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert task.cancelled() and not service.by_host and not service.by_actor
    assert central.inventory.fleet.client("h1").connected
    mock.bac.drop_feature_replies = False
    assert (await locate(central))["status"] == "available"
    assert mock.channels().count("bac:hello") == 1


PATH = f"/api/v1/sessions/h1/{SID}/placement"


async def test_http_rpc_and_capability(central, served, mock):
    _, port = served
    tok = api.token(central, "reader", "observe")
    code, caps = await api.http(port, "GET", "/api/v1/capabilities", tok=tok)
    assert code == 200 and caps["features"]["session_placement"] == {
        "version": 1, "scope": "configured_profile", "focus": False}
    assert not mock.frames
    code, first = await api.http(port, "GET", PATH, tok=tok)
    assert code == 200 and first["disposition"] == "located"
    code, second = await api.http(port, "POST", "/rpc", tok=tok, body={"method": METHOD, "params": TARGET})
    assert code == 200 and {**second["result"], "observed_at": first["observed_at"]} == first
    assert mock.channels() == ["bac:hello", CHANNEL, CHANNEL]


async def test_http_boundaries(central, served, mock):
    _, port = served
    tok = api.token(central, "reader", "observe")
    assert (await api.http(port, "GET", PATH))[0] == 401
    assert (await api.http(port, "GET", PATH, tok=api.token(central, "sender", "operate")))[0] == 403
    for path, kwargs in [(PATH + "?unknown=", {}), (PATH, {"body": {}}),
                         (PATH.replace(SID, "x%00"), {}), (PATH.replace(SID, "x" * 513), {}),
                         (PATH.replace(SID, "%ZZ"), {}), (PATH.replace(SID, "%ff"), {})]:
        code, error = await api.http(port, "GET", path, tok=tok, **kwargs)
        assert code == 422 and error["error"]["code"] == "INVALID_REQUEST"
    for path in (PATH.replace(SID, SID[:-1]), PATH.replace(SID, SID + "%20"), PATH.replace("h1", "unknown")):
        assert (await api.http(port, "GET", path, tok=tok))[0] == 404
    hide_source(central)
    assert (await api.http(port, "GET", PATH, tok=central._admin_token))[0] == 404
    assert not mock.frames


@pytest.mark.parametrize("bad", [{"after": None}, {"entry": "mcp"}, {"host": []}, {"host": ""},
                                 {"session_id": 1}, {"session_id": "x\x85"}, {"session_id": "x" * 513}])
async def test_rpc_only_exact_arguments(central, served, mock, bad):
    _, port = served
    tok = api.token(central, "reader", "observe")
    code, error = await api.http(port, "POST", "/rpc", tok=tok, body={"method": METHOD, "params": {**TARGET, **bad}})
    assert code == 400 and error["error"] == "INVALID_REQUEST"
    assert not mock.frames


@pytest.mark.parametrize("managed", [True, False])
async def test_parent_revoked_while_waiting(central, served, mock, managed, monkeypatch, tmp_path):
    from bat_agent_connector.browser_sessions import BrowserSessions
    from tests.test_browser_sessions import enter, http

    d, port = served
    token = api.token(d, "reader", "observe")
    kwargs = {"tok": token}
    if managed:
        principal = api_auth.authenticate(d.journal.db, token, d._admin_token)
        d._endpoint = f"http://127.0.0.1:{port}/rpc"
        d.managed_installation = {"installation_id": "test", "actor": principal.actor, "runtime_version": "test"}
        d.api.browser_sessions = BrowserSessions(d, tmp_path, "test")
        _, cookie, _ = await enter((d, principal, token, port))
        headers = {"Cookie": cookie, "Sec-Fetch-Site": "same-origin", "Referer": f"http://127.0.0.1:{port}/dashboard/"}
        _, _, session = await http(port, "GET", "/api/v1/browser-session", headers)
        headers["X-Batc-CSRF"] = session["csrf"]
        kwargs = {"headers": headers}
    code, found = await api.http(port, "GET", PATH, **kwargs)
    assert code == 200 and found["disposition"] == "located"
    mock.bac.drop_feature_replies = True
    monkeypatch.setattr(observation, "REAUTH_S", .03)
    request = asyncio.create_task(api.http(port, "GET", PATH, **kwargs))
    await eventually(lambda: mock.channels().count(CHANNEL) == 2)
    api_auth.revoke(d.journal.db, "reader")
    code, out = await request
    assert code == 403 and out["error"]["code"] == "FORBIDDEN" and "locations" not in out


@pytest.mark.parametrize("principal_only", [True, False])
async def test_mcp_exact_caller(central, served, mock, monkeypatch, principal_only):
    from bat_agent_connector.config import Config
    from bat_agent_connector.mcp_server import build_server
    from tests.test_mcp_principal import call

    _, port = served
    monkeypatch.setenv("BATC_TASK_URL", f"http://127.0.0.1:{port}/rpc")
    server, local = build_server(Config(hosts={}), read_only=True, principal_only=principal_only)
    try:
        tools = {tool.name: tool for tool in await server.list_tools()}
        assert tools[METHOD].input_schema["additionalProperties"] is False
        monkeypatch.delenv("BATC_API_TOKEN", raising=False)
        assert "BATC_API_TOKEN" in await call(server, METHOD, TARGET)
        monkeypatch.setenv("BATC_API_TOKEN", api.token(central, "sender", "operate"))
        assert "FORBIDDEN" in await call(server, METHOD, TARGET)
        monkeypatch.setenv("BATC_API_TOKEN", api.token(central, "reader", "observe"))
        assert "located" not in await call(server, METHOD, {**TARGET, "unknown": 1})
        assert not mock.frames
        assert "located" in await call(server, METHOD, TARGET)
        assert not local._clients and mock.channels().count(CHANNEL) == 1
    finally:
        await local.close()


async def test_pending_hello_preserves_placement_reply(central):
    client = central.inventory.fleet.client("h1")
    await client.connect()
    client.bac = None
    assert await locate(central) == unavailable("unavailable", "negotiation_unavailable")


@pytest.mark.parametrize("cause,status,reason", [
    ("contract", "unsupported", "host_contract_unsupported"),
    ("feature", "unsupported", "session_locate_unsupported"),
    ("failed", "unavailable", "negotiation_unavailable"),
    ("pending", "unavailable", "negotiation_unavailable"),
    ("identifier", "unaddressable", "identifier_not_supported"),
])
async def test_placement_uses_state_at_failure(central, mock, monkeypatch, cause, status, reason):
    client = central.inventory.fleet.client("h1")
    if cause == "contract":
        mock.bac = None
    elif cause == "feature":
        mock.bac.features["sessionLocate"] = False
    elif cause == "failed":
        mock.bac.storage_error = "STORAGE_UNAVAILABLE"
    await client.connect()
    saved = client.bac
    if cause == "pending":
        client.bac = None
    read = client.bac_session_locate

    async def reconnect(sid):
        try:
            return await read("" if cause == "identifier" else sid)
        finally:
            client.bac = saved if cause in {"pending", "identifier"} else None

    monkeypatch.setattr(client, "bac_session_locate", reconnect)
    assert await locate(central) == unavailable(status, reason)
