"""Application sharing through authenticated setup, TLS and the durable service."""
import asyncio
import json

import pytest

from bat_agent_connector import connection_sources, platform_files, service
from bat_agent_connector import managed_setup as setup
from bat_agent_connector.cli import r_hosts
from bat_agent_connector.client import BatClient
from bat_agent_connector.errors import FingerprintMismatch
from tests import test_setup_connections as connections
from tests.conftest import make_config
from tests.mockbat import MockBat
from tests.operation_helpers import settle_operations
from tests.test_host_profile_follow import connect_once, mock_profile, write_profiles, write_tokens
from tests.test_host_profile_follow import moved as moved
from tests.test_local_host import publish
from tests.test_managed_setup import create, host_params, settle
from tests.test_managed_setup_follow import bind_profiles
from tests.test_managed_setup_preview import reviewed

installed = connections.installed
served_setup = connections.served_setup
STATE = "/api/v1/managed/setup"
DISCOVER = STATE + "/discover"
PREVIEW = STATE + "/preview"
APPLY = "/api/v1/operations"
LOCAL = {"import_local_host": True}
TARGET = {"host": "local"}


def descriptor(mock):
    return {"schema": 1, "url": mock.url.rstrip("/"), "fingerprint": mock.fingerprint}


@pytest.fixture
def shared(installed, mock, monkeypatch):
    directory = installed[2] / "application"
    monkeypatch.setenv("BAT_TAURI_DATA_DIR", str(directory))
    publish(directory / "bac", descriptor(mock), mock.token.encode())
    return directory / "bac"


@pytest.fixture
def call(served_setup, mock, caplog, installed):
    tokens = [mock.token]
    async def request(method, path, body=None, **kwargs):
        result = await served_setup(method, path, body, **kwargs)
        assert "local-host.token" not in json.dumps(result)
        assert all(value not in json.dumps(result) for value in tokens)
        return result
    request.tokens = tokens
    yield request
    dump = "\n".join(installed[0].journal.db.iterdump())
    for value in tokens:
        assert value not in dump
        assert all(value not in record.getMessage() for record in caplog.records)


async def discover(call, **extra):
    status, state = await call("GET", STATE)
    assert status == 200
    status, result = await call("POST", DISCOVER, {"revision": state["revision"], **LOCAL, **extra})
    assert status == 200, result
    source = result["source"]
    assert source["kind"] == "bat_local_host" and source["profile_reference"] is None
    return {"action": "setup.host", "target": TARGET, "params": {
        **LOCAL, "profile_id": result["profile_id"], "source_digest": source["source_digest"]},
        "preconditions": {"config_revision": state["revision"]}}


async def apply(call, installed, request):
    status, response = await call("POST", APPLY, request, key="apply-shared")
    assert status == 202, response
    operation = await settle(installed, response["operation"])
    assert operation["status"] == "succeeded", operation
    assert all(value not in json.dumps(operation) for value in call.tokens)
    return operation


async def test_shared_port_changes_on_the_next_connection(installed, mock, moved, shared, call):
    daemon, _, root = installed
    request, _ = await reviewed(call, await discover(call))
    await apply(call, installed, request)
    path = root / "config/hosts.toml"
    saved = path.read_bytes()
    client = daemon.fleet.client("local")
    async with client:
        publish(shared, descriptor(moved), moved.token.encode())
        await client.connect()
        assert await client.invoke("app:get-version") == "9.9.9"
        assert not moved.connections
    seen = mock.connections
    assert await connect_once(client) == "9.9.9"
    assert mock.connections == seen and len(moved.auth_frames) == 1
    assert path.read_bytes() == saved
    assert (client.host.url, client.host.fingerprint) == (mock.url, mock.fingerprint)
    assert len(daemon.ops.list()["operations"]) == 1


async def test_shared_port_in_setup_inventory_and_cli(installed, mock, moved, shared, call, capsys):
    request, _ = await reviewed(call, await discover(call))
    await apply(call, installed, request)
    publish(shared, descriptor(moved), moved.token.encode())
    _, state = await call("GET", STATE)
    _, inventory = await call("GET", "/api/v1/hosts")
    rows = await service.hosts_list(installed[0].fleet, probe=False)
    assert state["hosts"][0]["url"] == rows["hosts"][0]["url"] == mock.url
    for document in (state, inventory, rows):
        assert document["hosts"][0]["source"] == {"kind": "manual", "url": moved.url}
    r_hosts(rows)
    output = capsys.readouterr().out
    assert moved.url in output and "BAT profile" not in output
    assert not moved.connections


async def test_changed_certificate_keeps_the_saved_route(mock, moved, shared):
    other = MockBat()
    await other.start()
    try:
        host = make_config(mock, url=other.url, token_ref=f"file:{shared / 'local-host.token'}").host("h1")
        client = BatClient(host, device_id="dev-test")
        publish(shared, {**descriptor(moved), "fingerprint": other.fingerprint}, mock.token.encode())
        with pytest.raises(FingerprintMismatch):
            await connect_once(client)
        assert other.connections == 1 and not other.auth_frames and not moved.connections
        assert connection_sources.host_source(host) == {"kind": "manual"}
        publish(shared, descriptor(moved), mock.token.encode())
        assert await connect_once(client) == "9.9.9"
        assert len(moved.auth_frames) == 1
        # Even a matching descriptor cannot authorize a different TLS peer.
        publish(shared, {**descriptor(mock), "url": other.url.rstrip("/")}, mock.token.encode())
        with pytest.raises(FingerprintMismatch):
            await connect_once(BatClient(make_config(mock, token_ref=host.token_ref).host("h1"), device_id="dev-test"))
        assert other.connections == 2 and not other.auth_frames
    finally:
        await other.stop()


@pytest.mark.parametrize("problem", ["missing", "invalid", "link", "invalid_token"])
async def test_unusable_share_keeps_the_saved_route(mock, moved, shared, problem):
    publish(shared, descriptor(moved), mock.token.encode())
    path = shared / "local-host.json"
    if problem == "missing":
        path.unlink()
    elif problem == "invalid":
        publish(shared, {**descriptor(moved), "schema": 2}, mock.token.encode())
    elif problem == "link":
        path.symlink_to(path.rename(shared / "original"))
    else:
        # A short credential is valid for a generic file reference only.
        mock.token = "short"
        publish(shared, descriptor(moved), mock.token.encode())
    host = make_config(mock, token_ref=f"file:{shared / 'local-host.token'}").host("h1")
    client = BatClient(host, device_id="dev-test")
    assert await connect_once(client) == "9.9.9"
    assert mock.connections == 1 and not moved.connections
    assert connection_sources.host_source(host) == {"kind": "manual"}
    publish(shared, descriptor(moved), moved.token.encode())
    assert await connect_once(client) == "9.9.9"
    assert mock.connections == 1 and len(moved.auth_frames) == 1


async def test_only_the_shared_token_reference_uses_the_shared_port(mock, moved, shared):
    publish(shared, descriptor(moved), mock.token.encode())
    profiles = shared.parent / "profiles"
    write_profiles(profiles, [mock_profile(mock)])
    write_tokens(profiles, {"build-box": mock.token})
    publish(shared.parent / "other", descriptor(moved), mock.token.encode())
    platform_files.atomic_write(shared / "private.token", mock.token.encode())
    for options in ({}, {"token_ref": f"file:{shared / 'private.token'}"},
                    {"token_ref": f"file:{shared.parent / 'other/local-host.token'}"},
                    {"token_ref": "bat-profile:build-box", "bat_profiles_dir": str(profiles), "follow_profile": True}):
        host = make_config(mock, **options).host("h1")
        assert await connect_once(BatClient(host, device_id="dev-test")) == "9.9.9"
        assert connection_sources.host_source(host).get("url", host.url) == mock.url
    assert mock.connections == 4 and not moved.connections
    host = make_config(mock, token_ref=f"file:{shared / 'local-host.token'}",
                       fingerprint="SHA256:" + mock.fingerprint.lower()).host("h1")
    assert await connect_once(BatClient(host, device_id="dev-test")) == "9.9.9"
    assert mock.connections == 4 and len(moved.auth_frames) == 1


async def test_review_apply_rotate_and_withdraw(installed, mock, shared, call):
    daemon, _, root = installed
    request, review = await reviewed(call, await discover(call))
    assert review["source"] == {"kind": "bat_local_host", "reference": "local-host", "available": True}
    assert review["effects"]["credential_staged"] is False
    operation = await apply(call, installed, request)
    assert operation["external_refs"]["admission_binding"]["local_confirmation"] is False
    entry = setup.tomllib.loads((root / "config/hosts.toml").read_text())["hosts"]["local"]
    assert entry == {"url": mock.url, "fingerprint": mock.fingerprint, "profile_id": "default",
                     "token_ref": f"file:{shared / 'local-host.token'}", "managed_roots": [],
                     "writes": False, "orchestrate": False, "shared_clone_worktrees": False}
    assert daemon.fleet.config.host("local").git == "ssh"
    mock.token = "updated-synthetic-credential"
    call.tokens.append(mock.token)
    publish(shared, descriptor(mock), mock.token.encode() + b"\n")
    count = len(mock.auth_frames)
    await daemon.inventory._refresh_scheduled("local")
    assert len(mock.auth_frames) > count and mock.auth_frames[count]["token"] == mock.token
    assert daemon.journal.db.execute("SELECT count(*) FROM operations").fetchone()[0] == 1

    count = len(mock.auth_frames)
    for code in ("", "LOCAL_HOST_TOKEN_UNREADABLE", "LOCAL_HOST_INVALID", "LOCAL_HOST_UNAVAILABLE"):
        if code == "LOCAL_HOST_TOKEN_UNREADABLE":
            (shared / "local-host.token").unlink()
        if code == "LOCAL_HOST_INVALID":
            (shared / "local-host.json").write_bytes(b"{}")
        if code == "LOCAL_HOST_UNAVAILABLE":
            (shared / "local-host.json").unlink()
        valid = code in ("", "LOCAL_HOST_TOKEN_UNREADABLE")
        status, state = await call("GET", STATE)
        assert status == 200 and state["local_host_contract_version"] == 1
        assert state["local_host"] == {"code": code, "url": mock.url[:-1] if valid else None,
            "fingerprint": mock.fingerprint if valid else None, "hosts": ["local"]}
    assert len(mock.auth_frames) == count


@pytest.mark.parametrize("code", ["LOCAL_HOST_UNAVAILABLE", "LOCAL_HOST_INVALID", "LOCAL_HOST_TOKEN_UNREADABLE"])
async def test_reader_refusal_at_each_boundary(installed, mock, shared, call, code):
    request, _ = await reviewed(call, await discover(call))
    if code == "LOCAL_HOST_UNAVAILABLE":
        (shared / "local-host.json").unlink()
    elif code == "LOCAL_HOST_INVALID":
        (shared / "local-host.json").write_bytes(b"{}")
    else:
        (shared / "local-host.token").unlink()
    count = len(mock.auth_frames)
    _, state = await call("GET", STATE)
    assert state["local_host"]["code"] == code and state["local_host"]["hosts"] == []
    for route, body in [(DISCOVER, {"revision": state["revision"], **LOCAL}),
                        (PREVIEW, {**request, "preconditions": {"config_revision": state["revision"]}}),
                        (APPLY, request)]:
        status, result = await call("POST", route, body, key="unreadable")
        assert (status, result["error"]["code"]) == (409, code)
    assert len(mock.auth_frames) == count and not installed[0].ops.list()["operations"]


@pytest.mark.parametrize("patch", [{"import_profile_id": "p"}, {"url": "wss://127.0.0.1:1"},
    {"fingerprint": "A" * 64}, {"secret_ref": "setup_" + "a" * 32}, {"follow_profile": True},
    {"import_local_host": False}, {"import_local_host": 1}, {"import_local_host": "true"}])
async def test_exclusive_selector(mock, shared, call, patch):
    _, state = await call("GET", STATE)
    params = {**LOCAL, **patch}
    request = {"action": "setup.host", "target": TARGET, "params": params,
               "preconditions": {"config_revision": state["revision"]}}
    for route, body in [(DISCOVER, {"revision": state["revision"], **params}), (PREVIEW, request), (APPLY, request)]:
        status, result = await call("POST", route, body, key="mixed")
        assert status == 422 and result["error"]["code"] == "INVALID_PARAMS"
        assert "exactly one connection source" in result["error"]["message"]
    assert not mock.auth_frames


@pytest.mark.parametrize("at", ["preview", "admission", "execution", "publication"])
@pytest.mark.parametrize("leaf", ["local-host.token", "local-host.json"])
async def test_changed_bytes_refuse_publication(installed, mock, shared, call, at, leaf, monkeypatch):
    request = await discover(call)
    if at != "preview":
        request, _ = await reviewed(call, request)
    path = shared / leaf
    def change():
        platform_files.atomic_write(path, path.read_bytes() + b"\n")
    if at in ("preview", "admission"):
        change()
        status, result = await call("POST", PREVIEW if at == "preview" else APPLY, request, key="changed")
        assert status == 409 and result["error"]["code"] == "SETUP_REVIEW_CHANGED"
    else:
        if at == "publication":
            probe = setup._probe_host
            async def rotate(*args):
                result = await probe(*args)
                change()
                return result
            monkeypatch.setattr(setup, "_probe_host", rotate)
        else:
            lock = installed[0].ops.context["managed_setup_lock"] = asyncio.Lock()
            await lock.acquire()
        try:
            status, result = await call("POST", APPLY + "?wait=0", request, key="changed")
            assert status == 202, result
        finally:
            if at == "execution":
                change()
                lock.release()
        operation = await settle(installed, result["operation"])
        assert operation["error_code"] == "SETUP_REVIEW_CHANGED", operation
    assert not installed[0].fleet.config.hosts


async def test_pin_mismatch_sends_no_authentication(mock, shared, call):
    publish(shared, {**descriptor(mock), "fingerprint": "0" * 64}, mock.token.encode())
    _, state = await call("GET", STATE)
    status, response = await call("POST", DISCOVER, {**LOCAL, "revision": state["revision"]})
    assert status == 409 and response["error"]["code"] == "SETUP_PROBE_FAILED"
    assert mock.connections and not mock.auth_frames


@pytest.mark.parametrize("original", ["pasted", "following"])
async def test_replace_credential_preserving_identity(installed, mock, shared, call, original):
    daemon, principal, _ = installed
    if original == "pasted":
        params = host_params(daemon, principal, mock)
    else:
        shared = bind_profiles(installed, mock).parent / "bac"
        publish(shared, descriptor(mock), mock.token.encode())
        params = {"import_profile_id": "build-box", "follow_profile": True}
    assert (await settle(installed, create(installed, "setup.host", TARGET, params)))["status"] == "succeeded"
    request, _ = await reviewed(call, await discover(call))
    await apply(call, installed, request)
    host = daemon.fleet.config.host("local")
    assert (host.url, host.fingerprint, host.token_ref) == (mock.url, mock.fingerprint, f"file:{shared / 'local-host.token'}")
    assert not host.follow_profile
    for patch in ({"url": "wss://127.0.0.1:1"}, {"fingerprint": "B" * 64}, {"profile_id": "other"}):
        params = dict(LOCAL)
        if "profile_id" in patch:
            params.update(patch)
            patch = {}
        publish(shared, {**descriptor(mock), **patch}, mock.token.encode())
        status, response = await call("POST", PREVIEW, {**request, "params": params,
            "preconditions": {"config_revision": setup.state(daemon, principal)["revision"]}})
        assert status == 409 and response["error"]["code"] == "HOST_IDENTITY_CHANGED"


async def test_direct_review_binds_token_and_requires_explicit_local_git(installed, shared, call):
    _, state = await call("GET", STATE)
    body = {"action": "setup.host", "target": TARGET, "params": {**LOCAL, "follow_profile": False},
            "preconditions": {"config_revision": state["revision"]}}
    request, _ = await reviewed(call, body)
    status, response = await call("POST", PREVIEW, {**body, "params": {**LOCAL, "git": "local"}})
    assert status == 422 and response["error"]["code"] == "LOCAL_GIT_CONFIRMATION_REQUIRED"
    platform_files.atomic_write(shared / "local-host.token", b"new-credential")
    status, response = await call("POST", APPLY, request, key="direct")
    assert status == 409 and response["error"]["code"] == "SETUP_REVIEW_CHANGED"


async def test_connection_selectors_and_configuration_match(installed, mock, shared, call):
    daemon, principal, _ = installed
    request = await discover(call)
    selector = {"kind": "bat_local_host"}
    source = {"source": selector, "source_reference": "source_" + request["params"]["source_digest"],
        "remote_profile_id": "default", "label": "Example", "preferences": {}, "service_ref": None, "workspace_ref": None}
    config = {key: request[key] for key in ("target", "params", "preconditions")}
    body = connections.intent({**source, "server_configuration": config}, action="setup.connection.apply")
    await connections.review(call, body)
    body["params"]["server_configuration"]["params"] = host_params(daemon, principal, mock)
    status, response = await call("POST", connections.PREVIEW, body)
    assert status == 409 and response["error"]["code"] == "SETUP_REVIEW_CHANGED"
    _, ident = await connections.accept(call, connections.intent(source))
    await settle_operations(daemon.ops)
    connection = daemon.ops.get(ident)["result"]["connection_id"]
    (shared / "local-host.json").unlink()
    update = connections.intent({"source": selector, "label": "Renamed"}, connection=connection)
    update["preconditions"]["expected_revision"] = 1
    await connections.review(call, update)


async def test_presented_descriptor_of_this_computer_with_remote_address(installed, call):
    daemon = installed[0]
    digest = "a" * 64
    presented = {"reference": "source_" + digest, "source_digest": digest, "kind": "bat_local_host",
        "policy_version": 1, "profile_reference": None,
        "association": {"url": "wss://bat.example:9876/", "fingerprint": "A" * 64},
        "availability_reason": "SOURCE_AVAILABLE"}
    body = connections.intent({"source": presented, "source_reference": presented["reference"],
        "remote_profile_id": "default", "label": "Example", "preferences": {}, "service_ref": None, "workspace_ref": None})
    status, response = await call("POST", connections.PREVIEW, body)
    assert status == 422 and response["error"]["code"] == "INVALID_PARAMS"
    status, response = await call("POST", APPLY, body, key="presented-remote")
    assert status == 422 and response["error"]["code"] == "INVALID_PARAMS"
    assert daemon.journal.db.execute("SELECT count(*) FROM operations").fetchone()[0] == 0
    assert daemon.journal.db.execute("SELECT count(*) FROM connection_bindings").fetchone()[0] == 0


async def test_candidate_uses_the_exact_verified_directory(mock, call, shared, monkeypatch):
    request = await discover(call)
    alternate = shared.parent / "alternate"
    publish(alternate / "bac", descriptor(mock), mock.token.encode())
    original = setup._local_host
    monkeypatch.setenv("BAT_TAURI_DATA_DIR", str(alternate))
    def switch_back(*args, **kwargs):
        result = original(*args, **kwargs)
        monkeypatch.setenv("BAT_TAURI_DATA_DIR", str(shared.parent))
        return result
    monkeypatch.setattr(setup, "_local_host", switch_back)
    status, response = await call("POST", PREVIEW, request)
    assert status == 409 and response["error"]["code"] == "SETUP_REVIEW_CHANGED"


async def test_discovered_profile_is_saved(installed, mock, shared, call):
    mock.handlers["profile:list"] = lambda _: {"profiles": [{"id": "default"}, {"id": "work"}]}
    request, _ = await reviewed(call, await discover(call, profile_id="work"))
    await apply(call, installed, request)
    assert installed[0].fleet.config.host("local").profile_id == "work"


async def test_snapshot_has_only_digests_of_directory_and_exact_bytes(installed, shared, call, monkeypatch):
    import hashlib

    from bat_agent_connector import setup_source_discovery as discovery

    snapshots = []
    original = discovery.build_source_descriptor
    def capture(**kwargs):
        snapshots.append(kwargs["source_state"])
        return original(**kwargs)
    monkeypatch.setattr(discovery, "build_source_descriptor", capture)
    await discover(call)
    assert snapshots[0] == {
        "descriptor": hashlib.sha256((shared / "local-host.json").read_bytes()).hexdigest(),
        "credential": discovery._secret_digest(installed[0], (shared / "local-host.token").read_bytes()),
        "directory": hashlib.sha256(bytes(shared)).hexdigest(),
    }
