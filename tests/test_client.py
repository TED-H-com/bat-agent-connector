"""Core client: auth v2, pinning, allowlist, backpressure, reconnect, redaction."""

from __future__ import annotations

import asyncio
import json

import pytest

from bat_agent_connector import channels, registry
from bat_agent_connector.client import BatClient, _wait_with_timeout
from bat_agent_connector.config import device_id
from bat_agent_connector.errors import (
    AuthError,
    ChannelNotAllowed,
    FingerprintMismatch,
    InvokeError,
    ResourceReadOnly,
    TaskDispatchCancelled,
)
from bat_agent_connector.resource_policy import BY_ACTION, WriteGrant
from tests.conftest import adopt, make_config
from tests.mockbat import TOKEN

SEND = BY_ACTION["session.send"].channels


@pytest.fixture
def client_send_grant(controller_context):
    adopt("sess-claude-0001")
    entry = registry.get("h1", "sess-claude-0001")
    return WriteGrant("h1", "session.send", "sess-claude-0001", SEND,
                      controller_authority=entry["controller_authority"],
                      controller_incarnation=entry["controller_incarnation"])


@pytest.mark.parametrize('method', ['invoke', 'guard_read'])
@pytest.mark.parametrize('reply', [{'type': 'invoke-result'}, {'type': 'other', 'result': None},
                                  {'type': 'invoke-error', 'error': 'fixture unavailable'},
                                  {'type': 'invoke-result', 'result': None}])
async def test_metadata_absence_requires_explicit_successful_null(mock, monkeypatch, method, reply):
    client = client_for(mock)
    original = client._roundtrip
    async def response(frame, *args, **kwargs):
        if frame.get('channel') == 'claude:get-session-meta':
            return reply
        return await original(frame, *args, **kwargs)
    monkeypatch.setattr(client, '_roundtrip', response)
    try:
        call = getattr(client, method)
        if reply == {'type': 'invoke-result', 'result': None}:
            assert await call('claude:get-session-meta', {'sessionId': 'fixture'}) is None
        else:
            with pytest.raises(InvokeError):
                await call('claude:get-session-meta', {'sessionId': 'fixture'})
    finally:
        await client.close()


def client_for(mock, **kw):
    cfg = make_config(
        mock, **{k: v for k, v in kw.items() if k in ("writes", "orchestrate", "tabs", "fingerprint")}
    )
    return BatClient(cfg.host("h1"), device_id="dev-test")


async def test_mock_awaits_delayed_handler_without_blocking_other_connections(mock):
    entered, release = asyncio.Event(), asyncio.Event()

    async def delayed(_):
        entered.set()
        await release.wait()
        return "fixture-branch"

    mock.handlers["git:branch"] = delayed
    async with client_for(mock) as first, client_for(mock) as second:
        pending = asyncio.create_task(first.invoke("git:branch", {"cwd": "/fixture"}))
        try:
            await asyncio.wait_for(entered.wait(), 2)
            assert not pending.done()
            assert await second.invoke("app:get-version", {}) == "9.9.9"
            release.set()
            assert await pending == "fixture-branch"
        finally:
            release.set()
            await asyncio.gather(pending, return_exceptions=True)


async def test_auth_v2_and_ping(mock):
    async with client_for(mock) as c:
        assert c.auth_info["protocol"] == "bat-remote/v2"
        assert c.auth_info["serverVersion"] == "9.9.9"
        assert await c.ping() >= 0
    auth = mock.auth_frames[0]
    assert auth["protocols"] == ["bat-remote/v2"]
    assert auth["clientInfo"]["deviceId"] == "dev-test"


async def test_reply_and_cancellation_in_same_loop_turn_preserve_cancellation(mock):
    client = client_for(mock)
    loop = asyncio.get_running_loop()
    client._reader = loop.create_future()

    class ReplySocket:
        async def send(self, encoded):
            frame = json.loads(encoded)
            reply = client._pending[frame["id"]]
            caller = asyncio.current_task()

            def complete_and_cancel():
                reply.set_result({"type": "invoke-result", "result": {"isStreaming": True}})
                caller.cancel()

            loop.call_soon(complete_and_cancel)

    client._ws = ReplySocket()
    request = asyncio.create_task(client._roundtrip(
        {"id": "cancel-race", "type": "invoke", "channel": "claude:get-session-meta"}, 30))
    try:
        with pytest.raises(asyncio.CancelledError):
            await request
        assert not client._pending
    finally:
        client._reader.cancel()
        client._reader = client._ws = None


async def test_transport_deadline_cancels_and_joins_its_owned_wait():
    entered, released = asyncio.Event(), asyncio.Event()

    async def wait():
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            released.set()

    with pytest.raises(asyncio.TimeoutError):
        await _wait_with_timeout(wait(), .01)
    assert entered.is_set() and released.is_set()


async def test_transport_guard_runs_after_awaited_connect_before_send_frame(mock, client_send_grant):
    c = client_for(mock, writes=True)
    original_connect = c.connect
    entered, release = asyncio.Event(), asyncio.Event()
    allowed = True

    async def delayed_connect():
        entered.set()
        await release.wait()
        await original_connect()

    def guard():
        if not allowed:
            raise TaskDispatchCancelled("paused before BAT frame")

    c.connect = delayed_connect
    try:
        send = asyncio.create_task(c.invoke("claude:send-message",
                                            {"sessionId": "sess-claude-0001", "prompt": "test"},
                                            before_send=guard,
                                            grant=client_send_grant))
        await asyncio.wait_for(entered.wait(), 2)
        allowed = False
        release.set()
        with pytest.raises(TaskDispatchCancelled):
            await asyncio.wait_for(send, 5)
        assert not any(i["channel"] == "claude:send-message" for i in mock.invokes)
    finally:
        release.set()
        await c.close()


async def test_stable_device_id(isolated_dirs):
    a = device_id()
    b = device_id()
    assert a == b and a.startswith("batc-")


async def test_bad_token_is_rejected_and_not_leaked(mock, monkeypatch):
    monkeypatch.setenv("BATC_TEST_TOKEN", "wrong-token-value-xyz")
    c = client_for(mock)
    with pytest.raises(AuthError) as ei:
        await c.connect()
    assert "wrong-token-value-xyz" not in str(ei.value)


async def test_pinning_mismatch_rejected_before_auth(mock):
    c = client_for(mock, fingerprint="00" * 32)
    with pytest.raises(FingerprintMismatch):
        await c.connect()
    await asyncio.sleep(0.1)
    assert mock.auth_frames == []  # token never sent


async def test_legacy_downgrade_refused(mock):
    mock.protocol = "bat-remote/legacy-v1"
    with pytest.raises(AuthError):
        await client_for(mock).connect()


@pytest.mark.parametrize(
    "channel",
    [
        "claude:rest-session",
        "claude:reset-session",
        "pty:kill",
        "pty:write",
        "fs:delete-path",
        "fs:readFile",
        "settings:save",
        "workspace:save",
        "runtime:install",
        "app:install-update",
        "claude:account-switch",
        "agent:fork-session",
        "claude:cleanup-worktree",
        "made:up",
    ],
)
async def test_never_exposed_channels_blocked_even_with_all_tiers(mock, channel):
    async with client_for(mock, writes=True, orchestrate=True, tabs=True) as c:
        with pytest.raises(ChannelNotAllowed):
            await c.invoke(channel, {})
    assert channel not in mock.channels()


@pytest.mark.parametrize("channel", sorted(channels.WRITE_CHANNELS) + ["agent:send-message"])
async def test_write_channels_blocked_when_writes_disabled(mock, channel):
    async with client_for(mock) as c:
        with pytest.raises(ChannelNotAllowed):
            await c.invoke(channel, {"sessionId": "x"})
    assert mock.invokes == []


@pytest.mark.parametrize("channel", sorted(channels.ORCHESTRATE_CHANNELS))
async def test_orchestrate_channels_need_orchestrate_tier(mock, channel):
    async with client_for(mock, writes=True) as c:
        with pytest.raises(ChannelNotAllowed):
            await c.invoke(channel, {"sessionId": "x"})
    assert mock.invokes == []


async def test_write_allowed_when_enabled(mock, client_send_grant):
    async with client_for(mock, writes=True) as c:
        r = await c.invoke(
            "agent:send-message", {"sessionId": "sess-claude-0001", "prompt": "hi", "clientMessageId": "m1"},
            grant=client_send_grant,
        )
    assert r["accepted"] is True
    assert mock.channels() == ["claude:send-message"]  # alias folded


@pytest.mark.parametrize("grant", [
    None,
    WriteGrant("h1", "session.send", "sess-codex-0002", SEND),  # another session
    WriteGrant("h2", "session.send", "sess-claude-0001", SEND),  # another host
    WriteGrant("h1", "session.interrupt", "sess-claude-0001", BY_ACTION["session.interrupt"].channels),
])
async def test_write_frame_needs_matching_policy_grant(mock, grant):
    async with client_for(mock, writes=True, orchestrate=True, tabs=True) as c:
        with pytest.raises(ResourceReadOnly):
            await c.invoke("claude:send-message", {"sessionId": "sess-claude-0001", "prompt": "hi"}, grant=grant)
        with pytest.raises(ResourceReadOnly):
            await c.append_workspace_terminal("default", {"id": "sess-claude-0001"}, grant=grant)
    assert mock.invokes == []


def test_never_exposed_examples_are_not_allowlisted():
    allowed = channels.READ_CHANNELS | channels.WRITE_CHANNELS | channels.ORCHESTRATE_CHANNELS
    assert not (channels.NEVER_EXPOSED_EXAMPLES & allowed)


async def test_backpressure_reader_keeps_draining(mock):
    mock.flood_before_reply = 3000
    async with client_for(mock) as c:
        sub = c.subscribe(maxsize=100)  # never consumed
        r = await c.invoke("app:get-version", {})
        assert r == "9.9.9"
        assert sub.dropped >= 2900 and len(sub.queue) == 100
        assert c.events_seen >= 3000
        assert c.connected


async def test_reconnect_after_drop(mock):
    async with client_for(mock) as c:
        await c.invoke("app:get-version", {})
        await mock.drop_all()
        # The client must have seen the drop, so that this call has to reconnect.
        done, _ = await asyncio.wait({c._reader}, timeout=30)
        assert done and not c.connected, "the client did not notice the dropped connection within 30 s"
        assert await c.invoke("app:get-version", {}) == "9.9.9"
    assert len(mock.auth_frames) == 2


async def test_frames_never_contain_token_after_auth(mock):
    async with client_for(mock) as c:
        await c.invoke("workspace:load", {"profileId": "default"})
    non_auth = [f for f in mock.frames if f.get("type") != "auth"]
    assert TOKEN not in json.dumps(non_auth)


@pytest.mark.parametrize("reload", [False, True])
@pytest.mark.parametrize("change", ["git", "installation_id", "server_id"])
async def test_git_location_is_rechecked_after_connect_before_bat_write(mock, client_send_grant, controller_context, reload, change):
    from types import SimpleNamespace

    from bat_agent_connector import api_auth, host_git
    from bat_agent_connector.operations import ActionDef, OperationService

    client = client_for(mock, writes=True)
    config = SimpleNamespace(hosts={"h1": client.host})
    ops = OperationService(controller_context[0])
    identity = {"installation_id": "fixture-install", "server_id": "fixture-server"}
    ops.context["git_runner"] = host_git.HostGitRunner(config, {"h1": "fixture-bat"}, **identity,
                                                    current_identity=lambda: dict(identity))
    async def unused(ctx):
        raise AssertionError("this test only exercises the final frame gate")
    ops.register(ActionDef("fixture.frame", "manage", "Fixture frame", unused))
    operation = ops.create(api_auth.Principal("test-operator", frozenset({"manage"})), action="fixture.frame",
                           target={"host": "h1"}, idempotency_key="original-frame-key")[0]
    original_connect = client.connect
    entered, release = asyncio.Event(), asyncio.Event()
    async def delayed_connect():
        entered.set()
        await release.wait()
        await original_connect()
    client.connect = delayed_connect
    try:
        with host_git.execution(ops, operation["operation_id"]):
            send = asyncio.create_task(client.invoke("claude:send-message",
                {"sessionId": "sess-claude-0001", "prompt": "fixture"}, grant=client_send_grant))
            await asyncio.wait_for(entered.wait(), 2)
            if change == "git":
                client.host.git = "local"
            else:
                identity[change] = "different-identity"
            if reload:
                ops.context["git_runner"] = host_git.HostGitRunner(config, {"h1": "fixture-bat"}, **identity,
                                                                current_identity=lambda: dict(identity))
            release.set()
            with pytest.raises(host_git.NeedsAttention) as error:
                await asyncio.wait_for(send, 5)
            assert error.value.code == "GIT_EXECUTION_LOCATION_CHANGED"
        assert not any(frame["channel"] == "claude:send-message" for frame in mock.invokes)
    finally:
        release.set()
        await client.close()
        await ops.drain()


def test_reconnect_backoff_growth_cap_jitter_and_stable_reset():
    from bat_agent_connector.client import ReconnectBackoff

    now = [0.0]
    bounds = []

    def rng(low, high):
        bounds.append((low, high))
        return high / 2

    backoff = ReconnectBackoff(rng=rng, clock=lambda: now[0])
    assert [backoff.next_delay() for _ in range(9)] == [0.5, 1, 2, 4, 8, 16, 30, 30, 30]
    assert all(low == 0 and 0 <= high <= 60 for low, high in bounds)
    backoff.connected()
    now[0] += 59
    assert backoff.next_delay() == 30  # a flapping connection retains its exponent
    backoff.connected()
    now[0] += 60
    assert backoff.next_delay() == 0.5
    backoff.connected()
    now[0] += 1
    backoff.disconnected()
    now[0] += 120  # time spent offline is not stable connection time
    assert backoff.next_delay() == 1
    for sample in [0.0, 1.0]:
        backoff = ReconnectBackoff(rng=lambda low, high: low + sample * (high - low))
        for _ in range(20):
            assert 0 <= backoff.next_delay() <= 60


@pytest.mark.parametrize('key', ['connect_timeout_s', 'invoke_timeout_s', 'reconnect_grace_s'])
@pytest.mark.parametrize('value', [0, -1, 601, True, '60', None, float('nan'), float('inf')])
def test_client_timeout_validation(mock, key, value):
    from bat_agent_connector.errors import ConfigError

    with pytest.raises(ConfigError, match=key):
        make_config(mock, **{key: value})


def test_client_timeouts_default_to_the_earlier_behaviour(mock):
    host = make_config(mock).host('h1')
    assert (host.connect_timeout_s, host.invoke_timeout_s, host.reconnect_grace_s) == (10.0, None, 120.0)
    client = BatClient(host, device_id='dev-test')
    assert client._connect_timeout == 10.0
    assert all(client._default_timeout(channel) == channels.timeout_for(channel)
               for channel in ('app:get-version', 'claude:start-session', 'claude:send-message'))


def test_client_timeout_global_defaults_and_host_precedence(mock):
    from bat_agent_connector.config import parse_config

    host = {'url': mock.url, 'fingerprint': mock.fingerprint, 'token_ref': 'env:BATC_TEST_TOKEN'}
    config = parse_config({'client': {'connect_timeout_s': 45, 'invoke_timeout_s': 90,
                                     'reconnect_grace_s': 180},
                           'hosts': {'h1': host, 'h2': {**host, 'invoke_timeout_s': 120}}})
    assert config.hosts['h1'].connect_timeout_s == 45
    assert config.hosts['h1'].invoke_timeout_s == 90
    assert config.hosts['h2'].invoke_timeout_s == 120
    assert config.hosts['h2'].reconnect_grace_s == 180
    from bat_agent_connector.errors import ConfigError

    with pytest.raises(ConfigError, match='connect_timeout_s'):
        parse_config({'client': {'connect_timeout_s': True}})


async def test_reconnect_retries_a_failed_transport_within_the_grace(mock, monkeypatch):
    from bat_agent_connector.errors import ConnectionLost

    client = client_for(mock)
    await client.connect()
    sub = client.subscribe()
    original = client._connect_locked
    attempts, pauses = [], []

    async def flaky_connect():
        attempts.append(True)
        if len(attempts) < 3:
            raise ConnectionLost('transient transport failure')
        await original()

    async def pause(delay):
        pauses.append(delay)

    monkeypatch.setattr(client, '_connect_locked', flaky_connect)
    monkeypatch.setattr('bat_agent_connector.client._retry_pause', pause)
    try:
        await mock.drop_all()
        with pytest.raises(ConnectionLost):
            await sub.get(timeout=2)  # the waiter learns of the loss
        sub.reopen()
        await client.reconnect()
        assert client.connected and len(attempts) == 3
        assert len(pauses) == 2 and 0 <= pauses[0] <= 1 and 0 <= pauses[1] <= 2
        assert client._disconnected_at is None
        await mock.broadcast('fixture', {})
        assert (await sub.get(timeout=2))['channel'] == 'fixture'  # the same subscription receives again
        assert await client.invoke('app:get-version') == '9.9.9'
    finally:
        await client.close()


@pytest.mark.parametrize('within_s, attempted_at, paused_for', [
    (None, [1000, 1001, 1003, 1007, 1015, 1030], [1, 2, 4, 8, 15]),  # the host's grace ends the retries
    (12, [1000, 1001, 1003, 1007, 1012], [1, 2, 4, 5]),  # the caller's own remaining time is sooner
])
async def test_reconnect_stops_at_the_grace_or_the_callers_limit(mock, monkeypatch, within_s, attempted_at,
                                                               paused_for):
    from bat_agent_connector.errors import ConnectionLost

    now = [1000.0]
    client = BatClient(make_config(mock, reconnect_grace_s=30).host('h1'), device_id='dev-test',
                       clock=lambda: now[0])
    client._backoff.rng = lambda low, high: high  # the longest pause the backoff allows
    await client.connect()
    await mock.drop_all()
    for _ in range(200):
        if client._disconnected_at is not None:
            break
        await asyncio.sleep(.01)
    assert client._disconnected_at == 1000.0
    attempts, pauses = [], []

    async def down():
        attempts.append(now[0])
        raise ConnectionLost('host is down')

    async def pause(delay):
        pauses.append(delay)
        now[0] += delay

    monkeypatch.setattr(client, '_connect_locked', down)
    monkeypatch.setattr('bat_agent_connector.client._retry_pause', pause)
    try:
        with pytest.raises(ConnectionLost, match='host is down'):
            await client.reconnect(within_s)
        assert attempts == attempted_at and pauses == paused_for
        if within_s is None:
            # It is still the same loss: a later waiter gets one attempt, not a new window.
            with pytest.raises(ConnectionLost):
                await client.reconnect()
            assert len(attempts) == len(attempted_at) + 1 and pauses == paused_for
    finally:
        await client.close()


@pytest.mark.parametrize('failure', ['refused', 'pin'])
async def test_reconnect_does_not_retry_a_refused_credential_or_pin(mock, monkeypatch, failure):
    client = client_for(mock)
    attempts, pauses = [], []

    async def refused():
        attempts.append(True)
        raise AuthError('auth failed') if failure == 'refused' else FingerprintMismatch('pin changed')

    async def pause(delay):
        pauses.append(delay)

    monkeypatch.setattr(client, '_connect_locked', refused)
    monkeypatch.setattr('bat_agent_connector.client._retry_pause', pause)
    with pytest.raises((AuthError, FingerprintMismatch)):
        await client.reconnect()
    assert len(attempts) == 1 and not pauses


async def test_plain_connect_is_not_held_up_by_a_reconnecting_waiter(mock, monkeypatch):
    from bat_agent_connector.errors import ConnectionLost

    client = client_for(mock)
    pausing, release = asyncio.Event(), asyncio.Event()

    async def down():
        raise ConnectionLost('host is down')

    async def pause(delay):
        pausing.set()
        await release.wait()

    monkeypatch.setattr(client, '_connect_locked', down)
    monkeypatch.setattr('bat_agent_connector.client._retry_pause', pause)
    waiter = asyncio.create_task(client.reconnect())
    try:
        await asyncio.wait_for(pausing.wait(), 2)
        with pytest.raises(ConnectionLost):
            await asyncio.wait_for(client.connect(), 2)  # one attempt, answered while the waiter pauses
    finally:
        waiter.cancel()
        await asyncio.gather(waiter, return_exceptions=True)


async def test_socket_that_ends_before_an_auth_result_is_a_transport_failure(mock, monkeypatch):
    from bat_agent_connector.errors import ConnectionLost

    async def pause(delay):
        pass

    monkeypatch.setattr('bat_agent_connector.client._retry_pause', pause)
    client = client_for(mock)
    try:
        mock.silent_auth_closes = 1
        with pytest.raises(ConnectionLost, match='no auth-result'):
            await client.connect()
        # A read is retried over it; before, the first silent socket ended the call as a refused credential.
        mock.silent_auth_closes = 1
        assert await client.invoke('app:get-version') == '9.9.9'
        assert len(mock.auth_frames) == 3
    finally:
        await client.close()


async def test_host_minimum_raises_short_default_deadlines_only(mock, monkeypatch):
    client = BatClient(make_config(mock, invoke_timeout_s=100).host('h1'), device_id='dev-test')
    seen = {}
    original = client._roundtrip

    async def roundtrip(frame, timeout, **kwargs):
        seen[frame.get('channel')] = timeout
        return await original(frame, timeout, **kwargs)

    monkeypatch.setattr(client, '_roundtrip', roundtrip)
    try:
        await client.invoke('app:get-version')
        await client.guard_read('workspace:load', {'profileId': 'default'})
        await client.invoke('claude:get-session-meta', {'sessionId': 'sess-claude-0001'}, timeout=5)
        assert seen['app:get-version'] == 100 and seen['workspace:load'] == 100
        assert seen['claude:get-session-meta'] == 5  # a caller's own deadline is kept
        assert client._default_timeout('claude:start-session') == channels.timeout_for('claude:start-session') == 300
        assert client_for(mock)._default_timeout('app:get-version') == channels.timeout_for('app:get-version')
    finally:
        await client.close()


async def test_final_gate_and_send_share_one_loop_turn(mock, client_send_grant):
    """A pause or revocation that commits in another task must not fit between the last check and the frame."""
    client = client_for(mock, writes=True)
    await client.connect()
    order = []
    send = client._ws.send

    def sending(data):
        order.append('send')
        return send(data)

    client._ws.send = sending

    def gate():
        # Whatever is already runnable gets its turn at this task's next suspension.
        asyncio.get_running_loop().call_soon(order.append, 'another task')

    try:
        await client.invoke('claude:send-message', {'sessionId': 'sess-claude-0001', 'prompt': 'test'},
                            before_send=gate, on_transport=lambda: order.append('fence'), grant=client_send_grant)
        assert order[:3] == ['fence', 'send', 'another task']
    finally:
        await client.close()


async def test_transport_fence_error_leaves_no_frame_on_the_host(mock, client_send_grant):
    import sqlite3

    c = client_for(mock, writes=True)

    def fence():
        raise sqlite3.OperationalError("fixture journal storage")

    try:
        with pytest.raises(sqlite3.OperationalError):
            await c.invoke("claude:send-message", {"sessionId": "sess-claude-0001", "prompt": "test"},
                           on_transport=fence, grant=client_send_grant)
        await asyncio.sleep(0.05)
        assert not any(i["channel"] == "claude:send-message" for i in mock.invokes)
        assert await c.invoke("git:branch", {"cwd": "/fixture"}) is not None
    finally:
        await c.close()
