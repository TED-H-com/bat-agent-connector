"""Setup, state and API for a host that follows the application's profile (mock BAT only)."""
from __future__ import annotations

import asyncio
import json
from urllib.parse import urlsplit

import pytest

from bat_agent_connector import managed_setup as setup
from bat_agent_connector import platform_files
from bat_agent_connector.config import tomllib
from bat_agent_connector.operations import OperationError
from tests import test_managed_setup as producer
from tests.test_api_v1 import http, token
from tests.test_host_profile_follow import moved as moved
from tests.test_host_profile_follow import write_profiles, write_tokens

installed = producer.installed
create, settle, host_params = producer.create, producer.settle, producer.host_params


def app_profile(mock, ident="build-box", **extra):
    endpoint = urlsplit(mock.url)
    return {"id": ident, "name": "Build box", "type": "remote", "remoteHost": endpoint.hostname,
            "remotePort": endpoint.port, "remoteFingerprint": mock.fingerprint, "remoteProfileId": "default", **extra}


def bind_profiles(installed, mock, profiles=None):
    """A temporary application data directory pointing at the mock, named by [bat].profiles_dir."""
    _, _, root = installed
    directory = root / "app-data" / "profiles"
    write_profiles(directory, [app_profile(mock)] if profiles is None else profiles)
    write_tokens(directory, {"build-box": mock.token, "routed": mock.token})
    path = root / "config/hosts.toml"
    document = tomllib.loads(path.read_text())
    document["bat"] = {"profiles_dir": str(directory)}
    platform_files.atomic_write(path, setup._encode(document))
    return directory


def preview(installed, params, host="fixture"):
    daemon, principal, _ = installed
    return setup.preview(daemon, principal, {"action": "setup.host", "target": {"host": host}, "params": params,
        "preconditions": {"config_revision": setup.state(daemon, principal)["revision"]}})["preview"]


def refused(installed, params, host="fixture"):
    with pytest.raises(OperationError) as error:
        preview(installed, params, host)
    return error.value.code, error.value.status


def config_bytes(installed):
    return (installed[2] / "config/hosts.toml").read_bytes()


async def test_follow_parameter_is_a_boolean_and_only_for_profile_hosts(installed, mock):
    daemon, principal, _ = installed
    bind_profiles(installed, mock)
    assert refused(installed, {"import_profile_id": "build-box", "follow_profile": "yes"}) == ("INVALID_PARAMS", 422)
    assert refused(installed, host_params(daemon, principal, mock, follow_profile=True)) == ("INVALID_PARAMS", 422)
    # An existing manual host cannot start following either.
    manual = await settle(installed, create(installed, "setup.host", {"host": "manual"}, host_params(daemon, principal, mock)))
    assert manual["status"] == "succeeded", manual
    assert refused(installed, {"follow_profile": True}, host="manual") == ("INVALID_PARAMS", 422)


async def test_import_with_follow_refuses_an_ssh_route(installed, mock):
    bind_profiles(installed, mock, [app_profile(mock), app_profile(mock, "routed", sshTarget="user@jump")])
    original = config_bytes(installed)
    assert refused(installed, {"import_profile_id": "routed", "follow_profile": True}) == ("PROFILE_ROUTE_UNSUPPORTED", 409)
    # Without follow, the import behaves as it does today.
    assert preview(installed, {"import_profile_id": "routed"})["changes"]
    assert config_bytes(installed) == original


async def test_import_with_follow_writes_the_entry_plus_the_key_and_preview_shows_it(installed, mock):
    daemon, principal, root = installed
    directory = bind_profiles(installed, mock)
    shown = preview(installed, {"import_profile_id": "build-box", "follow_profile": True})
    assert {"field": "follow_profile", "before": None, "after": True} in shown["changes"]
    assert shown["source"] == {"kind": "bat_profile", "reference": "build-box", "available": True, "follow": True}
    plain = preview(installed, {"import_profile_id": "build-box"})
    assert "follow_profile" not in {change["field"] for change in plain["changes"]} and "follow" not in plain["source"]
    assert shown["review_digest"] != plain["review_digest"]
    result = await settle(installed, create(installed, "setup.host", {"host": "fixture"},
                                            {"import_profile_id": "build-box", "follow_profile": True}))
    assert result["status"] == "succeeded", result
    entry = tomllib.loads((root / "config/hosts.toml").read_text())["hosts"]["fixture"]
    assert entry["follow_profile"] is True
    assert (entry["token_ref"], entry["bat_profiles_dir"]) == ("bat-profile:build-box", str(directory))
    assert (entry["url"], entry["fingerprint"], entry["profile_id"]) == (mock.url, mock.fingerprint, "default")
    assert daemon.fleet.config.host("fixture").follow_profile is True


async def test_follow_on_an_existing_imported_host_writes_and_removes_only_the_key(installed, mock):
    daemon, principal, root = installed
    directory = bind_profiles(installed, mock)
    first = await settle(installed, create(installed, "setup.host", {"host": "fixture"}, {"import_profile_id": "build-box"}))
    assert first["status"] == "succeeded", first
    before_bytes = config_bytes(installed)
    before = tomllib.loads(before_bytes.decode())
    shown = preview(installed, {"follow_profile": True})
    assert shown["changes"] == [{"field": "follow_profile", "before": False, "after": True}]
    on = await settle(installed, create(installed, "setup.host", {"host": "fixture"}, {"follow_profile": True}, key="follow-on"))
    assert on["status"] == "succeeded", on
    after = tomllib.loads(config_bytes(installed).decode())
    assert list(after["hosts"]) == ["fixture"]
    assert after["hosts"]["fixture"].pop("follow_profile") is True
    assert after == before
    # Absent: a no-op keeps the key and the bytes.
    following = config_bytes(installed)
    assert setup._candidate(daemon, "setup.host", {"host": "fixture"}, {})[2] == following
    off = await settle(installed, create(installed, "setup.host", {"host": "fixture"}, {"follow_profile": False}, key="follow-off"))
    assert off["status"] == "succeeded", off
    assert config_bytes(installed) == before_bytes
    # Turning it on requires the profile to match now.
    write_profiles(directory, [app_profile(mock, remoteFingerprint="CD" * 32)])
    assert refused(installed, {"follow_profile": True}) == ("PROFILE_DRIFT", 409)
    write_profiles(directory, [])
    assert refused(installed, {"follow_profile": True}) == ("PROFILE_MISSING", 409)
    assert config_bytes(installed) == before_bytes


async def test_state_rows_and_capabilities_describe_the_source(installed, mock):
    daemon, principal, root = installed
    directory = bind_profiles(installed, mock, [app_profile(mock), app_profile(mock, "routed", sshTarget="user@jump")])
    for host, params in (("followed", {"import_profile_id": "build-box", "follow_profile": True}),
                         ("copied", {"import_profile_id": "routed"}),
                         ("manual", host_params(daemon, principal, mock))):
        result = await settle(installed, create(installed, "setup.host", {"host": host}, params, key="create-" + host))
        assert result["status"] == "succeeded", result
    state = setup.state(daemon, principal)
    assert state["profile_follow_contract_version"] == 1
    assert {p["id"]: (p["ssh_route"], p["hosts"]) for p in state["profiles"]} == {
        "build-box": (False, ["followed"]), "routed": (True, ["copied"])}
    assert "user@jump" not in json.dumps(state) and str(directory) not in json.dumps(state)
    sources = {row["name"]: row["source"] for row in state["hosts"]}
    assert sources == {
        "followed": {"kind": "bat_profile", "profile_id": "build-box", "profile_name": "Build box", "follow": True, "state": "", "url": mock.url},
        "copied": {"kind": "bat_profile", "profile_id": "routed", "profile_name": "Build box", "follow": False,
                   "state": "PROFILE_ROUTE_UNSUPPORTED"},
        "manual": {"kind": "manual"}}
    bearer = token(daemon, principal.actor, *principal.scopes)
    server = await asyncio.start_server(daemon._handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    try:
        status, capabilities = await http(port, "GET", "/api/v1/capabilities", tok=bearer)
        assert status == 200 and capabilities["profile_follow_contract_version"] == 1
        status, hosts = await http(port, "GET", "/api/v1/hosts", tok=bearer)
        assert status == 200
        assert {row["host"]: row["source"] for row in hosts["hosts"]} == sources
    finally:
        server.close()
        await server.wait_closed()


async def test_out_of_step_host_is_recognisable_by_its_code(installed, mock):
    daemon, principal, _ = installed
    directory = bind_profiles(installed, mock)
    result = await settle(installed, create(installed, "setup.host", {"host": "fixture"},
                                            {"import_profile_id": "build-box", "follow_profile": True}))
    assert result["status"] == "succeeded", result
    await daemon.inventory._refresh_scheduled("fixture")
    assert daemon.inventory.hosts()[0]["reachable"] is True
    seen = mock.connections
    write_profiles(directory, [app_profile(mock, remoteFingerprint="CD" * 32)])
    await daemon.inventory._refresh_scheduled("fixture")
    row = daemon.inventory.hosts()[0]
    assert (row["reachable"], row["failure_reason"], row["source"]["state"]) == (False, "PROFILE_DRIFT", "PROFILE_DRIFT")
    assert mock.connections == seen
    host = setup.state(daemon, principal)["hosts"][0]
    transport = host["connection_observation"]["facets"]["transport"]
    assert (transport["value"], transport["reason"]) == ("unavailable", "PROFILE_DRIFT")
    assert host["source"]["state"] == "PROFILE_DRIFT"


async def following_host(installed, mock, **extra):
    directory = bind_profiles(installed, mock, [app_profile(mock), app_profile(mock, "routed", **extra)])
    result = await settle(installed, create(installed, "setup.host", {"host": "fixture"},
                                            {"import_profile_id": "build-box", "follow_profile": True}))
    assert result["status"] == "succeeded", result
    return directory


@pytest.mark.parametrize("replacement", ["secret", "different", "explicit", "same", "permissions"])
async def test_following_belongs_to_the_selected_profile(installed, mock, replacement):
    daemon, principal, _ = installed
    await following_host(installed, mock)
    before = config_bytes(installed)
    if replacement == "secret":
        params = {"secret_ref": host_params(daemon, principal, mock)["secret_ref"]}
        assert refused(installed, dict(params, follow_profile=True)) == ("INVALID_PARAMS", 422)
    elif replacement == "permissions":
        params = {"writes": True}
    else:
        params = {"import_profile_id": "build-box" if replacement == "same" else "routed"}
        if replacement == "explicit":
            params["follow_profile"] = True
    shown = preview(installed, params)
    ends = replacement in {"secret", "different"}
    assert [row for row in shown["changes"] if row["field"] == "follow_profile"] == (
        [{"field": "follow_profile", "before": True, "after": False}] if ends else [])
    operation, _ = daemon.ops.create(principal, action="setup.host", target={"host": "fixture"}, params=params,
        preconditions={key: shown[key] for key in ("config_revision", "review_digest")}, idempotency_key="edit")
    result = await settle(installed, operation)
    assert result["status"] == "succeeded", result
    entry = tomllib.loads(config_bytes(installed).decode())["hosts"]["fixture"]
    if ends:
        assert "follow_profile" not in entry
    else:
        assert entry["follow_profile"] is True
    if replacement == "secret":
        assert entry["token_ref"].startswith("file:")
    else:
        assert entry["token_ref"] == "bat-profile:" + params.get("import_profile_id", "build-box")
    if replacement == "same":
        assert config_bytes(installed) == before


@pytest.mark.parametrize("stage", ["preview", "admission", "apply"])
async def test_permission_edit_rechecks_inherited_following(installed, mock, stage):
    directory = await following_host(installed, mock)
    before = config_bytes(installed)
    params = {"writes": True}
    if stage == "apply":
        operation = create(installed, "setup.host", {"host": "fixture"}, params, key="edit")
    write_profiles(directory, [app_profile(mock, remoteFingerprint="CD" * 32)])
    if stage == "apply":
        result = await settle(installed, operation)
        assert (result["status"], result["error_code"]) == ("failed", "PROFILE_DRIFT")
    else:
        if stage == "preview":
            assert refused(installed, params) == ("PROFILE_DRIFT", 409)
        else:
            with pytest.raises(OperationError) as error:
                create(installed, "setup.host", {"host": "fixture"}, params, key="edit")
            assert (error.value.code, error.value.status) == ("PROFILE_DRIFT", 409)
        assert len(installed[0].ops.list()["operations"]) == 1
    assert config_bytes(installed) == before
    params["follow_profile"] = False
    assert preview(installed, params)["changes"]
    result = await settle(installed, create(installed, "setup.host", {"host": "fixture"}, params, key="stop"))
    assert result["status"] == "succeeded", result
    host = tomllib.loads(config_bytes(installed).decode())["hosts"]["fixture"]
    assert host["writes"] and "follow_profile" not in host


async def test_switch_to_routed_profile_cannot_keep_following(installed, mock):
    await following_host(installed, mock, sshTarget="user@jump")
    params = {"import_profile_id": "routed", "follow_profile": True}
    assert refused(installed, params) == ("PROFILE_ROUTE_UNSUPPORTED", 409)


@pytest.mark.parametrize("following,reselect", [(True, True), (False, True), (False, False)])
@pytest.mark.parametrize("stage", ["preview", "admission", "apply"])
async def test_review_changed_certificate(installed, mock, following, reselect, stage):
    directory = bind_profiles(installed, mock)
    target = {"host": "fixture"}
    initial = {"import_profile_id": "build-box", "follow_profile": following}
    first = await settle(installed, create(installed, "setup.host", target, initial))
    assert first["status"] == "succeeded"
    before = config_bytes(installed)
    params = {} if following else {"follow_profile": True}
    if reselect:
        params["import_profile_id"] = "build-box"
    if stage != "preview":
        preview(installed, params)
    if stage == "apply":
        operation = create(installed, "setup.host", target, params, key="edit")
    write_profiles(directory, [app_profile(mock, remoteFingerprint="CD" * 32)])
    code = "HOST_IDENTITY_CHANGED" if reselect else "PROFILE_DRIFT"
    if stage == "preview":
        with pytest.raises(OperationError, match="certificate") as error:
            preview(installed, params)
        assert (error.value.code, error.value.status) == (code, 409)
    elif stage == "admission":
        with pytest.raises(OperationError) as error:
            create(installed, "setup.host", target, params, key="edit")
        assert (error.value.code, error.value.status) == (code, 409)
    else:
        result = await settle(installed, operation)
        assert (result["status"], result["error_code"]) == ("failed", code)
    assert config_bytes(installed) == before


@pytest.mark.parametrize("following,reselect", [(True, True), (False, True), (False, False)])
@pytest.mark.parametrize("stage", ["preview", "admission", "apply"])
async def test_review_moved_profile(installed, mock, moved, following, reselect, stage):
    directory = bind_profiles(installed, mock)
    daemon, principal, _ = installed
    target = {"host": "fixture"}
    initial = {"import_profile_id": "build-box", "follow_profile": following}
    first = await settle(installed, create(installed, "setup.host", target, initial))
    assert first["status"] == "succeeded"
    before = config_bytes(installed)
    params = {} if following else {"follow_profile": True}
    if reselect:
        params["import_profile_id"] = "build-box"
    if stage == "preview":
        write_profiles(directory, [app_profile(moved)])
    shown = preview(installed, params)
    assert [change["field"] for change in shown["changes"]] == ([] if following else ["follow_profile"])
    if stage == "admission":
        write_profiles(directory, [app_profile(moved)])
    operation, _ = daemon.ops.create(principal, action="setup.host", target=target, params=params,
        preconditions={key: shown[key] for key in ("config_revision", "review_digest")}, idempotency_key="edit")
    if stage == "apply":
        write_profiles(directory, [app_profile(moved)])
    result = await settle(installed, operation)
    assert result["status"] == "succeeded", result
    assert moved.auth_frames
    after = config_bytes(installed)
    if following:
        assert after == before
    expected = tomllib.loads(before.decode())["hosts"]["fixture"]
    assert tomllib.loads(after.decode())["hosts"]["fixture"] == dict(expected, follow_profile=True)
