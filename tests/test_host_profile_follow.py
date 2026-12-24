"""A central host that follows the application's remote profile.

Temporary application data directories on disk and the mock BAT only.
"""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest

from bat_agent_connector import connection_sources, inventory, platform_files, service
from bat_agent_connector.client import BatClient
from bat_agent_connector.config import parse_config
from bat_agent_connector.errors import (
    ConfigError,
    ConnectionLost,
    FingerprintMismatch,
    ProfileOutOfStep,
    TokenUnavailable,
)

PIN = "AB" * 32


def write_profiles(directory: Path, profiles: list[dict], *, replace: bool = True) -> None:
    """Write index.json the way the application does: a new file renamed over the old one."""
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    data = json.dumps({"profiles": profiles, "activeProfileIds": []})
    if replace:
        platform_files.atomic_write(directory / "index.json", data.encode())
    else:
        (directory / "index.json").write_text(data)


def write_tokens(directory: Path, tokens: dict[str, str]) -> None:
    platform_files.atomic_write(directory / "remote-tokens.enc.json", json.dumps(
        {"enc": False, "data": json.dumps({"tokens": tokens})}).encode())


def remote(ident="build-box", host="127.0.0.1", port=9876, pin=PIN, **extra) -> dict:
    return {"id": ident, "name": "Build box", "type": "remote", "remoteHost": host, "remotePort": port,
            "remoteFingerprint": pin, "remoteProfileId": "default", **extra}


def host_config(directory: Path, *, url="wss://127.0.0.1:9876/", fingerprint=PIN, ident="build-box", **extra):
    entry = {"url": url, "fingerprint": fingerprint, "token_ref": f"bat-profile:{ident}",
             "bat_profiles_dir": str(directory), **extra}
    return parse_config({"hosts": {"h1": entry}}).host("h1")


# ---------------------------------------------------------------- configuration

def test_document_without_the_key_parses_as_before():
    host = parse_config({"hosts": {"h1": {"url": "wss://127.0.0.1:9876/", "fingerprint": PIN,
                                          "token_ref": "bat-profile:build-box"}}}).host("h1")
    assert host.follow_profile is False
    assert repr(host) == "HostConfig(name='h1', url='wss://127.0.0.1:9876/', writes=False, orchestrate=False)"


@pytest.mark.parametrize("value", ["true", 1, "yes", [True]])
def test_follow_profile_must_be_a_boolean(value):
    with pytest.raises(ConfigError, match="host 'h1': follow_profile must be true or false"):
        parse_config({"hosts": {"h1": {"url": "wss://127.0.0.1:9876/", "fingerprint": PIN,
                                       "token_ref": "bat-profile:build-box", "follow_profile": value}}})


@pytest.mark.parametrize("ref", ["env:SECRET_TOKEN_NAME", "file:/private/token-file"])
def test_follow_profile_requires_a_profile_token_reference(ref):
    with pytest.raises(ConfigError) as error:
        parse_config({"hosts": {"h1": {"url": "wss://127.0.0.1:9876/", "fingerprint": PIN,
                                       "token_ref": ref, "follow_profile": True}}})
    message = str(error.value)
    assert "host 'h1'" in message and "follow_profile = true requires a bat-profile token_ref" in message
    assert ref.split(":", 1)[1] not in message


def test_follow_profile_true_parses_and_repr_stays_free_of_references(tmp_path):
    host = host_config(tmp_path / "profiles", follow_profile=True)
    assert host.follow_profile is True
    assert "bat-profile" not in repr(host) and str(tmp_path) not in repr(host)
    assert host_config(tmp_path / "profiles", follow_profile=False).follow_profile is False


# ---------------------------------------------------------------- the check

def state(host):
    return connection_sources.profile_source(host).state


def test_matching_profile_has_an_empty_state_and_its_name(tmp_path):
    directory = tmp_path / "profiles"
    write_profiles(directory, [remote()])
    source = connection_sources.profile_source(host_config(directory))
    assert (source.profile_id, source.name, source.state) == ("build-box", "Build box", "")


def test_url_and_pin_compare_in_normalized_form(tmp_path):
    directory = tmp_path / "profiles"
    write_profiles(directory, [remote(pin=":".join(["ab"] * 32))])
    assert state(host_config(directory, url="wss://127.0.0.1:9876", fingerprint="SHA256:" + PIN)) == ""


@pytest.mark.parametrize("change", [{"port": 9877}, {"host": "localhost"}, {"pin": "CD" * 32}])
def test_address_or_pin_change_is_drift(tmp_path, change):
    directory = tmp_path / "profiles"
    write_profiles(directory, [remote(**change)])
    assert state(host_config(directory)) == "PROFILE_DRIFT"


def test_remote_profile_choice_is_not_compared(tmp_path):
    directory = tmp_path / "profiles"
    write_profiles(directory, [remote(remoteProfileId="elsewhere")])
    assert state(host_config(directory, profile_id="default")) == ""


@pytest.mark.parametrize("target,expected", [("user@jump", "PROFILE_ROUTE_UNSUPPORTED"),
                                             (7, "PROFILE_ROUTE_UNSUPPORTED"), ("", ""), ("  ", ""), (None, "")])
def test_ssh_route_is_refused_before_the_address(tmp_path, target, expected):
    directory = tmp_path / "profiles"
    write_profiles(directory, [remote(sshTarget=target)])
    assert state(host_config(directory)) == expected
    # Even an unchanged address seen from the SSH server is never accepted.
    write_profiles(directory, [remote(port=1, sshTarget=target)])
    assert state(host_config(directory)) == (expected or "PROFILE_DRIFT")


def test_catalog_exposes_route_presence_but_never_its_value(tmp_path):
    directory = tmp_path / "profiles"
    write_profiles(directory, [remote(sshTarget="user@jump-host"), remote("other", sshTarget=None)])
    catalog = connection_sources.read_profile_catalog(directory)
    assert catalog.ssh_routes == frozenset({"build-box"})
    assert [p["id"] for p in catalog.listing.profiles] == ["build-box", "other"]
    assert "jump-host" not in repr(catalog) + json.dumps(catalog.listing.profiles)
    # The shared listing shape is unchanged.
    assert connection_sources.read_profile_index(directory) == catalog.listing


@pytest.mark.parametrize("profiles", [[], [remote("another")], [remote(pin="")], [{"id": "build-box", "type": "local"}],
                                      [remote(), remote("BUILD-BOX")]])
def test_absent_incomplete_or_ambiguous_profile_is_missing(tmp_path, profiles):
    directory = tmp_path / "profiles"
    write_profiles(directory, profiles)
    assert state(host_config(directory)) == "PROFILE_MISSING"


def test_reader_reasons_pass_through_unchanged(tmp_path):
    directory = tmp_path / "profiles"
    directory.mkdir()
    assert state(host_config(directory)) == "PROFILE_INDEX_UNAVAILABLE"
    (directory / "index.json").write_text("{not json")
    assert state(host_config(directory)) == "PROFILE_INDEX_INVALID"
    file = tmp_path / "a-file"
    file.write_text("")
    assert state(host_config(file)) == "DATA_DIRECTORY_INVALID"


def test_host_without_a_profile_reference_has_no_source(tmp_path):
    host = parse_config({"hosts": {"h1": {"url": "wss://127.0.0.1:9876/", "fingerprint": PIN,
                                          "token_ref": "env:BATC_TEST_TOKEN"}}}).host("h1")
    assert connection_sources.profile_source(host) is None


@pytest.mark.parametrize("replace", [True, False])
def test_an_index_edited_between_two_checks_is_seen(tmp_path, replace):
    directory = tmp_path / "profiles"
    host = host_config(directory)
    write_profiles(directory, [remote()], replace=replace)
    assert state(host) == ""
    write_profiles(directory, [remote(port=9877)], replace=replace)  # same size as before
    assert state(host) == "PROFILE_DRIFT"
    write_profiles(directory, [remote()], replace=replace)
    assert state(host) == ""
    (directory / "index.json").unlink()
    assert state(host) == "PROFILE_INDEX_UNAVAILABLE"


def test_one_request_reads_each_directory_once(tmp_path, monkeypatch):
    directory = tmp_path / "profiles"
    write_profiles(directory, [remote(), remote("second", port=9877)])
    reads = []
    original = connection_sources.read_profile_catalog
    monkeypatch.setattr(connection_sources, "read_profile_catalog", lambda d: reads.append(d) or original(d))
    catalogs: dict = {}
    first = connection_sources.profile_source(host_config(directory), catalogs=catalogs)
    second = connection_sources.profile_source(host_config(directory, ident="second", url="wss://127.0.0.1:9877/"),
                                               catalogs=catalogs)
    assert (first.state, second.state, len(reads)) == ("", "", 1)


def test_refusal_is_classified_by_its_code():
    error = ProfileOutOfStep("h1", "PROFILE_DRIFT")
    assert isinstance(error, ConnectionLost) and error.code == "PROFILE_DRIFT"
    assert "h1" in str(error) and "PROFILE_DRIFT" in str(error) and "certificate" in str(error)
    assert inventory._failure_reason(error) == "PROFILE_DRIFT"
    assert inventory._failure_reason(ConnectionLost("h1: connect failed")) == "transport"


# ---------------------------------------------------------------- with the mock BAT

def mock_profile(mock, **extra) -> dict:
    endpoint = urlsplit(mock.url)
    return remote(host=endpoint.hostname, port=endpoint.port, pin=mock.fingerprint, **extra)


def mock_host(mock, directory: Path, *, follow: bool) -> BatClient:
    entry = {"url": mock.url, "fingerprint": mock.fingerprint, "token_ref": "bat-profile:build-box",
             "bat_profiles_dir": str(directory), "follow_profile": follow}
    return BatClient(parse_config({"hosts": {"h1": entry}}).host("h1"), device_id="dev-test")


async def connect_once(client: BatClient):
    try:
        await client.connect()
        return await client.invoke("app:get-version", {})
    finally:
        await client.close()


def edits(mock):
    endpoint = urlsplit(mock.url)
    return {"port": mock_profile(mock) | {"remotePort": endpoint.port + 1 if endpoint.port < 65535 else 1},
            "host": mock_profile(mock) | {"remoteHost": "localhost"},
            "pin": mock_profile(mock) | {"remoteFingerprint": "CD" * 32}}


async def test_following_host_connects_only_while_the_pin_matches(mock, tmp_path):
    directory = tmp_path / "profiles"
    write_profiles(directory, [mock_profile(mock)])
    write_tokens(directory, {"build-box": mock.token})
    assert await connect_once(mock_host(mock, directory, follow=True)) == "9.9.9"
    seen = mock.connections
    write_profiles(directory, [edits(mock)["pin"]])
    with pytest.raises(ProfileOutOfStep) as refused:
        await connect_once(mock_host(mock, directory, follow=True))
    assert refused.value.code == "PROFILE_DRIFT" and "h1" in str(refused.value)
    assert mock.connections == seen  # no new TLS connection was opened
    write_profiles(directory, [mock_profile(mock)])
    assert await connect_once(mock_host(mock, directory, follow=True)) == "9.9.9"
    assert mock.connections == seen + 1


@pytest.mark.parametrize("profiles,code", [("route", "PROFILE_ROUTE_UNSUPPORTED"), ("removed", "PROFILE_MISSING")])
async def test_route_or_removed_profile_is_refused_without_a_dial_or_token_read(mock, tmp_path, profiles, code):
    directory = tmp_path / "profiles"
    write_profiles(directory, [mock_profile(mock, sshTarget="user@jump")] if profiles == "route" else [])
    # The token is not read for a refused host: an unreadable store would fail differently.
    (directory / "remote-tokens.enc.json").write_text("not a token store")
    os.chmod(directory / "remote-tokens.enc.json", 0o644)
    with pytest.raises(ProfileOutOfStep) as refused:
        await connect_once(mock_host(mock, directory, follow=True))
    assert refused.value.code == code
    assert mock.connections == 0 and not mock.auth_frames


@pytest.mark.parametrize("edit", ["port", "host", "pin", "route", "removed"])
async def test_host_that_does_not_follow_ignores_profile_edits_as_before(mock, tmp_path, edit):
    directory = tmp_path / "profiles"
    write_tokens(directory, {"build-box": mock.token})
    profiles = {"route": [mock_profile(mock, sshTarget="user@jump")], "removed": []}
    write_profiles(directory, profiles[edit] if edit in profiles else [edits(mock)[edit]])
    assert await connect_once(mock_host(mock, directory, follow=False)) == "9.9.9"
    assert mock.connections == 1


async def test_following_host_still_reports_a_missing_token_after_the_check(mock, tmp_path):
    directory = tmp_path / "profiles"
    write_profiles(directory, [mock_profile(mock)])
    write_tokens(directory, {})
    with pytest.raises(TokenUnavailable):
        await connect_once(mock_host(mock, directory, follow=True))
    assert mock.connections == 0


async def _lost_while_following(mock, directory: Path) -> BatClient:
    """A following client that was connected, then lost its connection after the profile changed."""
    write_profiles(directory, [mock_profile(mock)])
    write_tokens(directory, {"build-box": mock.token})
    client = mock_host(mock, directory, follow=True)
    await client.connect()
    write_profiles(directory, [edits(mock)["pin"]])
    await mock.drop_all()
    for _ in range(500):
        if client._disconnected_at is not None:
            break
        await asyncio.sleep(.01)
    assert not client.connected
    return client


def _record_pauses(monkeypatch) -> list:
    pauses = []

    async def pause(delay):
        pauses.append(delay)
        await asyncio.sleep(0)

    monkeypatch.setattr("bat_agent_connector.client._retry_pause", pause)
    return pauses


async def test_a_waiting_caller_gets_the_refusal_at_once_and_a_later_call_checks_again(mock, tmp_path, monkeypatch):
    directory = tmp_path / "profiles"
    client = await _lost_while_following(mock, directory)
    pauses, seen = _record_pauses(monkeypatch), mock.connections
    try:
        with pytest.raises(ProfileOutOfStep) as refused:
            await asyncio.wait_for(client.reconnect(within_s=60), 10)
        assert refused.value.code == "PROFILE_DRIFT"
        assert pauses == [] and mock.connections == seen
        write_profiles(directory, [mock_profile(mock)])
        await client.reconnect(within_s=60)
        assert client.connected and mock.connections == seen + 1 and pauses == []
    finally:
        await client.close()


async def test_a_session_wait_ends_with_the_refusal_instead_of_waiting(mock, tmp_path, monkeypatch):
    client = await _lost_while_following(mock, tmp_path / "profiles")
    pauses, seen = _record_pauses(monkeypatch), mock.connections

    async def resolve(*args):
        return {"id": "fixture-session"}, None

    async def meta(*args):
        return {"isStreaming": True}

    monkeypatch.setattr(service, "_resolve_session", resolve)
    monkeypatch.setattr(service, "_meta", meta)
    try:
        with pytest.raises(ProfileOutOfStep) as refused:
            await asyncio.wait_for(service.session_wait(SimpleNamespace(client=lambda host: client), "h1",
                                                        "fixture-session", require_new=True), 20)
        assert refused.value.code == "PROFILE_DRIFT"
        assert pauses == [] and mock.connections == seen
    finally:
        await client.close()


@pytest.mark.parametrize("method", ["invoke", "bac", "append"])
@pytest.mark.parametrize("follow", [False, True])
async def test_request_retries_only_transport_losses(mock, tmp_path, monkeypatch, controller_context, method, follow):
    from tests.conftest import make_config
    from tests.test_bac_append import tab_grant

    directory = tmp_path / "profiles"
    write_profiles(directory, [edits(mock)["pin"]])
    config = make_config(mock, writes=True, orchestrate=True, tabs=True, token_ref="bat-profile:build-box",
                         bat_profiles_dir=str(directory), follow_profile=follow)
    client = BatClient(config.host("h1"), device_id="dev-test")
    checks, records, pauses = [], [], _record_pauses(monkeypatch)

    def check(host):
        checks.append(host)
        return connection_sources.profile_source(host)

    async def lost():
        checks.append(client.host)
        raise ConnectionLost("disconnected")

    monkeypatch.setattr("bat_agent_connector.client.profile_source", check)
    monkeypatch.setattr("bat_agent_connector.client.log_error", lambda component, event, error: records.append(event))
    if not follow:
        monkeypatch.setattr(client, "connect", lost)
    try:
        with pytest.raises(ProfileOutOfStep if follow else ConnectionLost):
            if method == "invoke":
                await client.invoke("app:get-version")
            elif method == "bac":
                await client.bac_agents()
            else:
                await client.append_workspace_terminal("default", {"id": "new-tab"}, grant=tab_grant("new-tab"))
        if follow:
            assert (len(checks), pauses) == (1, [])
            assert not any(event.endswith(".reconnect.failed") for event in records)
        else:
            assert len(checks) == 3 + (method == "append")
            assert len(pauses) == 2
            assert records == ["connector.reconnect.failed"] * 3
    finally:
        await client.close()


async def test_refusal_after_a_lost_send_preserves_the_loss(mock, tmp_path, monkeypatch):
    directory = tmp_path / "profiles"
    write_profiles(directory, [mock_profile(mock)])
    write_tokens(directory, {"build-box": mock.token})
    client = mock_host(mock, directory, follow=True)
    pauses = _record_pauses(monkeypatch)

    async def drop(channel, params):
        write_profiles(directory, [edits(mock)["pin"]])
        await mock.drop_all()

    monkeypatch.setattr(mock, "dispatch", drop)
    try:
        with pytest.raises(ConnectionLost) as lost:
            await client._invoke_checked("claude:send-message", {"clientMessageId": "fixture"}, None,
                                         retry_on_disconnect=True)
        assert type(lost.value) is ConnectionLost
        assert isinstance(lost.value.__cause__, ProfileOutOfStep)
        with pytest.raises(ProfileOutOfStep):
            await client.invoke("app:get-version")
        assert len(pauses) == 1
        assert mock.channels() == ["claude:send-message"]
    finally:
        await client.close()


@pytest.mark.parametrize("url,host,port,expected", [
    ("wss://bat.example.com/", "bat.example.com", 443, ""),
    ("wss://bat.example.com/", "bat.example.com", 9876, "PROFILE_DRIFT"),
    ("wss://BAT.example.com:443/", "bat.EXAMPLE.com", 443, ""),
    ("wss://[::1]:9876/", "[::1]", 9876, ""),
    ("wss://other.example.com:443/", "bat.example.com", 443, "PROFILE_DRIFT"),
    ("wss://bat.example.com:9876/", "bat.example.com", 443, "PROFILE_DRIFT"),
    ("wss://user:pass@bat.example.com:443/", "bat.example.com", 443, "PROFILE_DRIFT"),
    ("wss://@bat.example.com:443/", "bat.example.com", 443, "PROFILE_DRIFT"),
    ("wss://bat.example.com:443/path", "bat.example.com", 443, "PROFILE_DRIFT"),
    ("wss://bat.example.com:443/?q", "bat.example.com", 443, "PROFILE_DRIFT"),
    ("wss://[::1", "[::1]", 443, "PROFILE_DRIFT"),
    ("wss://bat.example.com:bad/", "bat.example.com", 443, "PROFILE_DRIFT"),
])
def test_copied_endpoint_matches_by_host_and_port(tmp_path, url, host, port, expected):
    directory = tmp_path / "profiles"
    write_profiles(directory, [remote(host=host, port=port)])
    assert state(host_config(directory, url=url, follow_profile=False)) == expected


def test_setup_still_requires_a_port_and_keeps_host_case():
    from bat_agent_connector.connection_endpoints import setup_endpoint

    with pytest.raises(ValueError):
        setup_endpoint("wss://bat.example.com/")
    assert setup_endpoint("wss://BAT.example.com:443") == "wss://BAT.example.com:443/"


@pytest.fixture
async def moved(mock):
    from tests.mockbat import MockBat

    second = MockBat()
    second.ssl_ctx, second.fingerprint = mock.ssl_ctx, mock.fingerprint
    await second.start()
    try:
        yield second
    finally:
        await second.stop()


@pytest.mark.parametrize("follow", [True, False])
async def test_open_connection_survives_a_move(mock, moved, tmp_path, follow):
    directory = tmp_path / "profiles"
    write_tokens(directory, {"build-box": mock.token})
    write_profiles(directory, [mock_profile(mock)])
    client = mock_host(mock, directory, follow=follow)
    async with client:
        write_profiles(directory, [mock_profile(moved)])
        await client.connect()
        assert await client.invoke("app:get-version") == "9.9.9"
        assert (mock.connections, moved.connections) == (1, 0)
    assert await connect_once(client) == "9.9.9"
    if follow:
        assert (mock.connections, moved.connections) == (1, 1)
        assert len(moved.auth_frames) == 1
    else:
        assert (mock.connections, moved.connections) == (2, 0)


@pytest.mark.parametrize("change,code", [("pin", "PROFILE_DRIFT"), ("invalid", "PROFILE_MISSING")])
@pytest.mark.parametrize("follow", [True, False])
async def test_changed_pin_or_invalid_address(mock, moved, tmp_path, follow, change, code):
    directory = tmp_path / "profiles"
    write_tokens(directory, {"build-box": mock.token})
    edit = {"remoteFingerprint": "CD" * 32} if change == "pin" else {"remoteHost": "bad/path"}
    write_profiles(directory, [mock_profile(moved, **edit)])
    client = mock_host(mock, directory, follow=follow)
    source = connection_sources.host_source(client.host)
    assert source["state"] == code and "url" not in source
    if follow:
        with pytest.raises(ProfileOutOfStep, match=code):
            await connect_once(client)
        assert mock.connections == moved.connections == 0
    else:
        assert await connect_once(client) == "9.9.9"
        assert (mock.connections, moved.connections) == (1, 0)


async def test_moved_server_must_present_the_accepted_certificate_before_auth(mock, tmp_path):
    from tests.mockbat import MockBat

    other = MockBat()
    await other.start()
    try:
        write_profiles(tmp_path, [mock_profile(other, remoteFingerprint=mock.fingerprint)])
        write_tokens(tmp_path, {"build-box": mock.token})
        with pytest.raises(FingerprintMismatch):
            await connect_once(mock_host(mock, tmp_path, follow=True))
    finally:
        await other.stop()
    assert other.connections == 1 and not other.auth_frames and not other.frames
    assert mock.connections == 0


async def test_address_comes_from_the_checked_read(mock, moved, tmp_path, monkeypatch):
    write_profiles(tmp_path, [mock_profile(moved)])
    write_tokens(tmp_path, {"build-box": mock.token})
    reads = []
    original = connection_sources.read_profile_catalog

    def read(directory):
        reads.append(directory)
        catalog = original(directory)
        write_profiles(directory, [mock_profile(mock)])
        return catalog

    monkeypatch.setattr(connection_sources, "read_profile_catalog", read)
    assert await connect_once(mock_host(mock, tmp_path, follow=True)) == "9.9.9"
    assert reads == [tmp_path] and moved.auth_frames and not mock.connections


async def test_invalid_listed_endpoint_is_missing_before_dial(mock, tmp_path, monkeypatch):
    # Exercise the setup boundary independently of the listing's own input checks.
    catalog = connection_sources.parse_profile_catalog(json.dumps({"profiles": [mock_profile(mock)]}))
    catalog.listing.profiles[0]["endpoint"]["url"] = "wss://127.0.0.1/"
    monkeypatch.setattr(connection_sources, "read_profile_catalog", lambda directory: catalog)
    with pytest.raises(ProfileOutOfStep, match="PROFILE_MISSING"):
        await connect_once(mock_host(mock, tmp_path, follow=True))
    assert not mock.connections


@pytest.mark.parametrize("follow,change", [(True, "address"), (True, "pin"), (False, "address")])
async def test_hosts_table_explains_profile_changes(mock, moved, tmp_path, fleet_factory, capsys, follow, change):
    from bat_agent_connector.cli import r_hosts

    profile = mock_profile(moved)
    if change == "pin":
        profile["remoteFingerprint"] = "CD" * 32
    write_profiles(tmp_path, [profile])
    write_tokens(tmp_path, {"build-box": mock.token})
    fleet = fleet_factory(token_ref="bat-profile:build-box", bat_profiles_dir=str(tmp_path), follow_profile=follow)
    rows = await service.hosts_list(fleet, probe=False)
    assert rows["hosts"][0]["url"] == mock.url
    r_hosts(rows)
    out = capsys.readouterr().out
    if not follow:
        assert "address or certificate" in out and moved.url not in out
    elif change == "pin":
        assert "certificate" in out and "new host" in out and moved.url not in out
    else:
        assert moved.url in out and mock.url in out
