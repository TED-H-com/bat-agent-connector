from __future__ import annotations

import json
import time

import pytest

from bat_agent_connector import api_auth
from bat_agent_connector import product_preferences as preferences
from bat_agent_connector.operations import OperationError
from bat_agent_connector.task_daemon import TaskDaemon
from tests.conftest import make_config
from tests.operation_helpers import settle_operations

PERSON = api_auth.Principal("person", frozenset({"observe"}), credential_id="old")


@pytest.fixture
async def daemon(mock, tmp_path):
    daemon = TaskDaemon(make_config(mock), tmp_path / "journal" / "tasks.sqlite3")
    daemon.acquire_owner()
    preferences.install(daemon.ops)
    await daemon.inventory.refresh_host("h1")
    try:
        yield daemon
    finally:
        await daemon.artifact_store.close_reaper()
        await daemon.api.session_observation.close()
        await daemon.inventory.close()
        await daemon.fleet.close()
        daemon.journal.close()


async def test_catalogs_come_from_host_and_preserve_unknown_preferences(daemon, monkeypatch):
    calls = []
    async def invoke(channel, params):
        calls.append((channel, params))
        if channel == "agent:list-presets":
            return [{"id": "claude-code", "name": "Host Claude", "command": "secret-local-command"},
                    {"id": "bogus-engine", "name": "not a supported central engine"}]
        if channel == "agent:usage-snapshot":
            return {"claude": {"provider": "claude", "fiveHour": {"utilization": .4, "resetsAt": 1700000000000},
                               "fetchedAt": time.time() * 1000, "secret": "do-not-forward"}}
        assert channel == "claude:get-supported-models"
        assert params["sessionId"]
        return [{"value": "host:model", "displayName": "A real host model", "source": "sdk"}]
    monkeypatch.setattr(daemon.fleet.client("h1"), "invoke", invoke)
    op, _ = daemon.ops.create(PERSON, action="preferences.models.update", target={"host": "h1"}, params={
        "initial_agent": "claude", "initial_model": "retired-model", "last_agent": "claude",
        "last_model": "host:model", "hidden": ["codex:retired-model"], "order": ["claude:host:model"]},
        preconditions={"expected_revision": 0}, idempotency_key="save-pref")
    await settle_operations(daemon.ops)
    assert daemon.ops.get(op["operation_id"])["status"] == "succeeded"
    result = await preferences.read(daemon.ops, PERSON, "h1", agent="claude")
    assert result["model_catalog"]["models"] == [{"agent": "claude", "id": "host:model",
        "label": "A real host model", "source": "sdk", "available": True}]
    assert result["model_preferences"]["initial_model"] == "retired-model"
    assert result["unknown_models"] == [{"agent": "claude", "id": "retired-model"}]
    assert result["usage"]["providers"][0]["five_hour"]["utilization"] == .4
    assert result["usage"]["providers"][0]["kind"] == "subscription"
    assert "do-not-forward" not in json.dumps(result)
    assert "secret-local-command" not in json.dumps(result)
    assert len(calls) == 3


async def test_host_failure_retains_explicit_stale_usage_without_zero_balance(daemon, monkeypatch):
    async def invoke(channel, params):
        if channel == "agent:usage-snapshot":
            return {"codex": {"provider": "codex", "sevenDay": {"utilization": .9}, "fetchedAt": time.time() * 1000}}
        return []
    monkeypatch.setattr(daemon.fleet.client("h1"), "invoke", invoke)
    first = await preferences.read(daemon.ops, PERSON, "h1")
    async def offline(*args):
        raise OSError("PRIVATE HOST ERROR")
    monkeypatch.setattr(daemon.fleet.client("h1"), "invoke", offline)
    stale = await preferences.read(daemon.ops, PERSON, "h1", refresh=True)
    assert stale["usage"]["stale"] and stale["usage"]["reason"] == "host_unavailable"
    assert stale["usage"]["providers"] == first["usage"]["providers"]
    assert "PRIVATE HOST ERROR" not in json.dumps(stale)


async def test_reconfigured_host_never_inherits_the_previous_source_cache(daemon, monkeypatch):
    async def invoke(channel, params):
        if channel == "agent:usage-snapshot":
            return {"claude": {"provider": "claude", "fiveHour": {"utilization": .4},
                               "accountEmail": "prior@example.test", "fetchedAt": time.time() * 1000}}
        return []
    client = daemon.fleet.client("h1")
    monkeypatch.setattr(client, "invoke", invoke)
    first = await preferences.read(daemon.ops, PERSON, "h1")
    assert first["usage"]["providers"][0]["account_email"] == "prior@example.test"
    assert "_source_binding" not in json.dumps(first)
    daemon.fleet.config.host("h1").profile_id = "different-profile"
    async def offline(*args):
        raise OSError("unavailable")
    monkeypatch.setattr(client, "invoke", offline)
    changed = await preferences.read(daemon.ops, PERSON, "h1")
    assert changed["usage"]["status"] == "unavailable" and changed["usage"]["providers"] == []
    assert "prior@example.test" not in json.dumps(changed)


async def test_source_change_during_observation_cannot_publish_under_new_host(daemon, monkeypatch):
    async def racing(channel, params):
        daemon.fleet.config.host("h1").profile_id = "changed-during-read"
        return [{"id": "claude-code", "name": "Old source"}]
    monkeypatch.setattr(daemon.fleet.client("h1"), "invoke", racing)
    value = await preferences._observe(daemon.ops, "h1", "agents", "", "agent:list-presets", {}, preferences._agents)
    assert value["status"] == "unavailable" and value["reason"] == "host_binding_changed"
    assert not daemon.ops.db.execute("SELECT 1 FROM product_host_observations").fetchone()


async def test_model_preferences_are_rotation_stable_but_scope_isolated(daemon):
    from bat_agent_connector import host_git

    assert isinstance(daemon.ops.context["git_runner"], host_git.HostGitRunner)
    op, _ = daemon.ops.create(PERSON, action="preferences.models.update", target={"host": "h1"},
        params={"initial_agent": "codex"}, preconditions={"expected_revision": 0}, idempotency_key="personal")
    assert "git_execution" not in op["external_refs"]["admission_binding"]
    await settle_operations(daemon.ops)
    assert daemon.ops.get(op["operation_id"])["status"] == "succeeded"
    replayed, created = daemon.ops.create(PERSON, action="preferences.models.update", target={"host": "h1"},
        params={"initial_agent": "codex"}, preconditions={"expected_revision": 0}, idempotency_key="personal")
    assert not created and replayed["operation_id"] == op["operation_id"] and replayed["status"] == "succeeded"
    rotated = api_auth.Principal("person", PERSON.scopes, credential_id="replacement")
    rotated_replay, rotated_created = daemon.ops.create(rotated, action="preferences.models.update", target={"host": "h1"},
        params={"initial_agent": "codex"}, preconditions={"expected_revision": 0}, idempotency_key="personal")
    assert not rotated_created and rotated_replay["operation_id"] == op["operation_id"] and rotated_replay["status"] == "succeeded"
    a = preferences.dashboard_sync.identity(daemon.journal, PERSON)["principal_id"]
    b = preferences.dashboard_sync.identity(daemon.journal, rotated)["principal_id"]
    assert a == b
    assert preferences.preferences(daemon.ops.db, b, "h1")["initial_agent"] == "codex"
    for other in (api_auth.Principal("other", PERSON.scopes), api_auth.Principal("person", frozenset({"observe", "manage"})),
                  api_auth.Principal("person", PERSON.scopes, admin=True)):
        identity = preferences.dashboard_sync.identity(daemon.journal, other)["principal_id"]
        assert preferences.preferences(daemon.ops.db, identity, "h1")["revision"] == 0
        with pytest.raises(OperationError, match="original effective principal"):
            preferences._authorize(daemon.ops, other, daemon.ops.get(op["operation_id"]), "read")
    with pytest.raises(OperationError, match="changed"):
        daemon.ops.create(PERSON, action="preferences.models.update", target={"host": "h1"},
            params={"initial_agent": "claude"}, preconditions={"expected_revision": 0}, idempotency_key="stale-edit")


def test_subscription_normalization_does_not_guess_missing_fields():
    now = time.time()
    result = preferences.normalize_usage({"claude": {"provider": "claude", "fetchedAt": now * 1000,
        "fiveHour": {"utilization": 99}, "sevenDay": None, "token": "never-export"}}, now)
    assert result["status"] == "unavailable"
    assert result["providers"][0]["five_hour"] is None
    assert "never-export" not in json.dumps(result)


@pytest.fixture
def program_host(mock):
    from tests.mockbat import MockBac

    mock.bac = MockBac()
    mock.bac.enable_agents()
    mock.handlers["agent:list-presets"] = lambda _: [{"id": "claude-code", "name": "Host Claude"}]
    return mock


@pytest.mark.parametrize("turn_ids", [False, True])
async def test_program_availability_and_supported_starts_come_from_host(program_host, daemon, turn_ids):
    program_host.bac.enable_agents(turn_ids=turn_ids)
    host = program_host.bac
    host.agents[0]["presets"] = ["agy-agent-worktree"]
    host.agents[1]["available"] = False
    host.agents.append(dict(host.agents[0], id="future"))
    result = await preferences.read(daemon.ops, PERSON, "h1", agent="agy")
    assert result["agent_catalog"]["agents"] == [
        {"id": "claude", "label": "Host Claude", "turn_ids": False},
        {"id": "agy", "label": "Antigravity", "available": True, "start_modes": ["worktree"],
         "turn_ids": turn_ids, "stale": False},
        {"id": "grok", "label": "Grok", "available": False, "start_modes": ["direct", "worktree"],
         "turn_ids": turn_ids, "stale": False},
    ]
    assert result["model_catalog"]["models"] == []
    assert result["model_catalog"]["reason"] == "no_observed_session"
    assert "signIn" not in json.dumps(result) and "agy login" not in json.dumps(result)
    program_host.handlers["agent:list-presets"] = lambda _: []
    catalog = (await preferences.read(daemon.ops, PERSON, "h1", refresh=True))["agent_catalog"]
    assert catalog["status"] == "available" and catalog["reason"] is None
    assert [row["id"] for row in catalog["agents"]] == ["agy", "grok"]


@pytest.mark.parametrize(("agent_turns", "claude_turns"), [(False, False), (True, False), (False, True), (True, True)])
async def test_claude_row_says_whether_the_host_names_claude_turns(program_host, daemon, agent_turns, claude_turns):
    program_host.bac.enable_agents(turn_ids=agent_turns)
    if claude_turns:
        program_host.bac.enable_claude_turns()
    result = await preferences.read(daemon.ops, PERSON, "h1", agent="claude")
    assert result["agent_catalog"]["agents"] == [
        {"id": "claude", "label": "Host Claude", "turn_ids": claude_turns},
        {"id": "agy", "label": "Antigravity", "available": True, "start_modes": ["direct", "worktree"],
         "turn_ids": agent_turns, "stale": False},
        {"id": "grok", "label": "Grok", "available": True, "start_modes": ["direct", "worktree"],
         "turn_ids": agent_turns, "stale": False},
    ]
    assert program_host.channels().count("bac:agents") == 1
    assert "bac:claude-turn" not in program_host.channels()


async def test_claude_turn_ids_share_the_program_cache_and_are_withheld_when_stale(program_host, daemon):
    async def catalog(**options):
        return (await preferences.read(daemon.ops, PERSON, "h1", **options))["agent_catalog"]

    client = daemon.fleet.client("h1")
    program_host.bac.enable_agents(turn_ids=True)
    first = await catalog()
    assert first["agents"][0] == {"id": "claude", "label": "Host Claude", "turn_ids": False}
    program_host.bac.enable_claude_turns()
    await client.close()
    assert await catalog() == first
    assert program_host.channels().count("bac:agents") == 1
    daemon.ops.db.execute("UPDATE product_host_observations SET observed_at=observed_at-31 WHERE kind='programs'")
    refreshed = await catalog()
    assert program_host.channels().count("bac:agents") == 2
    assert refreshed["agents"][0] == {"id": "claude", "label": "Host Claude", "turn_ids": True}
    program_host.bac.agents = [None]
    stale = await catalog(refresh=True)
    assert stale["stale"] and stale["reason"] == "host_unavailable"
    assert stale["agents"][0] == {"id": "claude", "label": "Host Claude"}
    assert stale["agents"][1:] == [dict(row, stale=True) for row in refreshed["agents"][1:]]


@pytest.mark.parametrize("failure", ["unsupported", "malformed"])
async def test_missing_program_listing_preserves_preset_catalog(program_host, daemon, monkeypatch, failure):
    from unittest.mock import AsyncMock

    client = daemon.fleet.client("h1")
    if failure == "unsupported":
        del program_host.bac.features["agents"]
        await client.close()
    else:
        program_host.bac.agents[0]["available"] = 1
    listing = AsyncMock(wraps=client.bac_agents)
    monkeypatch.setattr(client, "bac_agents", listing)
    catalog = (await preferences.read(daemon.ops, PERSON, "h1"))["agent_catalog"]
    listing.assert_awaited_once_with()
    assert program_host.channels().count("bac:agents") == (failure == "malformed")
    assert catalog["agents"] == [{"id": "claude", "label": "Host Claude"}]
    assert not catalog["stale"] and catalog["reason"] is None


@pytest.mark.parametrize("failure", ["unsupported", "malformed"])
async def test_without_the_program_listing_preview_agents_are_not_offered(program_host, daemon, failure):
    program_host.handlers["agent:list-presets"] = lambda _: [
        {"id": "claude-code", "name": "Host Claude"}, {"id": "codex-agent", "name": "Host Codex"},
        {"id": "agy-agent", "name": "Host Antigravity"}, {"id": "grok-agent-worktree", "name": "Host Grok"}]
    if failure == "unsupported":
        del program_host.bac.features["agents"]
        await daemon.fleet.client("h1").close()
    else:
        program_host.bac.agents[0]["available"] = 1
    catalog = (await preferences.read(daemon.ops, PERSON, "h1"))["agent_catalog"]
    # A preset alone says nothing about whether the host can run Antigravity or Grok.
    assert catalog["agents"] == [{"id": "claude", "label": "Host Claude"}, {"id": "codex", "label": "Host Codex"}]
    assert catalog["status"] == "available" and not catalog["stale"] and catalog["reason"] is None


async def test_program_cache_expires_and_failed_refresh_preserves_stale_rows(program_host, daemon):
    async def catalog(**options):
        return (await preferences.read(daemon.ops, PERSON, "h1", **options))["agent_catalog"]

    program_host.bac.enable_agents(turn_ids=True)
    first = await catalog()
    assert program_host.channels().count("bac:agents") == 1
    program_host.bac.agents[0]["available"] = False
    assert await catalog() == first
    assert program_host.channels().count("bac:agents") == 1
    daemon.ops.db.execute("UPDATE product_host_observations SET observed_at=observed_at-31 WHERE kind='programs'")
    refreshed = await catalog()
    assert program_host.channels().count("bac:agents") == 2
    assert refreshed["agents"][1]["available"] is False
    program_host.bac.agents = [None]
    stale = await catalog(refresh=True)
    assert stale["stale"] and stale["reason"] == "host_unavailable"
    assert all(row["turn_ids"] is True for row in stale["agents"][1:])
    assert stale["agents"][1:] == [dict(row, stale=True) for row in refreshed["agents"][1:]]
    daemon.fleet.config.host("h1").profile_id = "replacement"
    changed = await catalog()
    assert changed["agents"] == [{"id": "claude", "label": "Host Claude"}]


async def test_program_source_change_during_read_discards_rows(program_host, daemon, monkeypatch):
    client = daemon.fleet.client("h1")
    original = client.bac_agents

    async def racing():
        result = await original()
        daemon.fleet.config.host("h1").profile_id = "changed-during-listing"
        return result

    monkeypatch.setattr(client, "bac_agents", racing)
    catalog = (await preferences.read(daemon.ops, PERSON, "h1"))["agent_catalog"]
    assert program_host.channels().count("bac:agents") == 1
    assert catalog["agents"] == [] and catalog["reason"] == "host_binding_changed"
    assert not daemon.ops.db.execute("SELECT 1 FROM product_host_observations WHERE kind='programs'").fetchone()
