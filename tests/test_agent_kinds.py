"""The agent kinds the Connector accepts, at every door that names one.

A kind that is not listed is refused before anything is sent, with the door's own error. The CLI and
the MCP tools publish the same names in the same order.
"""

import argparse
import json

import pytest

from bat_agent_connector import (
    agent_kinds,
    bac,
    confinement,
    fanout_operations,
    orchestrate,
    pm_work_profiles,
    service,
    session_start_operations,
)
from bat_agent_connector.api_auth import SCOPES, Principal
from bat_agent_connector.cli import build_parser
from bat_agent_connector.errors import WriteRefused
from bat_agent_connector.mcp_server import build_server
from bat_agent_connector.operations import OperationError
from bat_agent_connector.session_permissions import PermissionsRefused, _loaded
from bat_agent_connector.task_core import TaskCoordinator
from bat_agent_connector.task_journal import Journal
from tests.conftest import make_config

OPERATOR = Principal("fixture", frozenset(SCOPES))
UNLISTED = ["gemini", "Claude", "codex ", "", None, 7, ["claude"], {"claude": True}]
PROFILE = {"version": 1, "binding": {"repository": "o/r", "host": "h1", "workspace_id": "ws-1"}, "agent": "claude"}


def test_presets_of_a_managed_session():
    assert agent_kinds.PROGRAM_KINDS == ("agy", "grok")
    assert agent_kinds.SIDECAR_KINDS == ("claude", "agy", "grok")
    assert agent_kinds.PRESETS == {
        ("agy", True): "agy-agent-worktree", ("agy", False): "agy-agent",
        ("grok", True): "grok-agent-worktree", ("grok", False): "grok-agent",
        ("claude", True): "claude-code-worktree", ("claude", False): "claude-code",
        ("codex", True): "codex-agent-worktree", ("codex", False): "codex-agent"}
    assert sorted(bac.AGENT_PRESETS) == sorted(agent_kinds.PRESETS.values())
    assert confinement.CONFINED_OPTIONS == {
        "agy": {"permissionMode": "default"},
        "grok": {"permissionMode": "default"},
        "claude": {"permissionMode": "default"},
        "codex": {"codexSandboxMode": "workspace-write", "codexApprovalPolicy": "on-request"}}


@pytest.mark.parametrize("preset,kind", [
    ("claude-code", "claude"), ("claude-code-worktree", "claude"), ("Claude-Code", "claude"),
    ("codex-agent", "codex"), ("codex-agent-worktree", "codex"), ("codex-fugu", "codex"),
    # Any other preset is its own kind, so a session list can still name what it found.
    ("gemini-cli", "gemini-cli"), ("OpenCode", "opencode"), ("", None), (None, None)])
def test_kind_of_a_preset(preset, kind):
    assert service.agent_kind(preset) == kind


@pytest.mark.parametrize("agent", ["claude", "codex", "agy", "grok"])
def test_registration_accepts_only_the_presets_of_a_managed_session(agent):
    terminal = {"id": "s-1", "workspaceId": "ws-1", "title": "t", "type": "terminal", "cwd": "/srv/demo"}
    for preset in (agent_kinds.PRESETS[(agent, True)], agent_kinds.PRESETS[(agent, False)]):
        assert bac._registration_shape_error({**terminal, "agentPreset": preset}) != "params.terminal.agentPreset"
    for preset in (agent, f"{agent}-cli", "gemini-cli", None, 7):
        assert bac._registration_shape_error({**terminal, "agentPreset": preset}) == "params.terminal.agentPreset"


@pytest.mark.parametrize("agent", UNLISTED[:4])
async def test_session_start_refuses_an_unlisted_agent_before_any_frame(fleet_factory, mock, agent):
    fleet = fleet_factory(writes=True, orchestrate=True)
    before = list(mock.channels())

    with pytest.raises(WriteRefused, match="agent must be claude, codex, agy or grok"):
        await orchestrate.session_start(fleet, "h1", "demo-project", agent, confirm=True)

    assert list(mock.channels()) == before


@pytest.mark.parametrize("agent", UNLISTED)
def test_durable_start_refuses_an_unlisted_agent(agent):
    with pytest.raises(OperationError, match="agent must be claude, codex, agy or grok") as refused:
        session_start_operations.admit(None, OPERATOR, {"host": "h1", "workspace": "demo"}, {"agent": agent}, {})
    assert (refused.value.code, refused.value.status) == ("INVALID_PARAMS", 422)


@pytest.mark.parametrize("agent", UNLISTED)
def test_fanout_refuses_an_unlisted_agent(agent):
    with pytest.raises(OperationError, match="agent must be claude, codex, agy or grok") as refused:
        fanout_operations.validate("fanout.start", {"host": "h1", "session_id": "s-1"}, {"agent": agent}, {})
    assert (refused.value.code, refused.value.status) == ("INVALID_PARAMS", 422)


@pytest.mark.parametrize("agent", ["claude", "codex", "agy", "grok"])
def test_fanout_and_durable_start_accept_each_listed_agent(agent):
    fanout_operations.validate("fanout.start", {"host": "h1", "session_id": "s-1"}, {"agent": agent}, {})
    with pytest.raises(OperationError) as later:  # the next check: a durable start needs a worktree
        session_start_operations.admit(None, OPERATOR, {"host": "h1", "workspace": "demo"},
                                       {"agent": agent, "use_worktree": False}, {})
    assert later.value.code == "START_WORKTREE_REQUIRED"


@pytest.mark.parametrize("agent", UNLISTED)
def test_work_profile_refuses_an_unlisted_agent(agent):
    with pytest.raises(OperationError, match="agent must be claude, codex, agy or grok") as refused:
        pm_work_profiles.normalize_document({**PROFILE, "agent": agent})
    assert refused.value.code == "INVALID_PARAMS"


@pytest.mark.parametrize("agent", ["claude", "codex", "agy", "grok"])
def test_work_profile_accepts_each_listed_agent(agent):
    assert pm_work_profiles.normalize_document({**PROFILE, "agent": agent})["agent"] == agent


@pytest.mark.parametrize("kind", ["gemini-cli", "opencode", None])
def test_permission_change_refuses_a_session_of_another_kind(kind):
    with pytest.raises(PermissionsRefused) as refused:
        _loaded({"cwd": "/srv/demo", "isStreaming": False}, kind)
    assert refused.value.code == "PERMISSIONS_AGENT_UNSUPPORTED"


@pytest.mark.parametrize("lead", ["gemini", "Codex", "", None, "agy", "grok"])
def test_task_refuses_an_unlisted_lead_agent(tmp_path, lead):
    journal = Journal(tmp_path / "tasks.db")
    try:
        with pytest.raises(ValueError, match="lead_agent must be codex or claude"):
            journal.submit(project="p", host="h1", workspace="demo", original_words="do it",
                           idempotency_key="k-1", lead_agent=lead)
        assert journal.db.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 0
    finally:
        journal.close()


@pytest.mark.parametrize("found,available", [
    (["claude", "gemini", "agy", "grok"], {"claude", "codex"}), (["gemini"], {"codex"}), (None, {"codex"}),
    (["codex"], {"codex"}), (["claude"], {"claude", "codex"})])
async def test_task_agents_are_the_listed_ones_and_always_include_codex(found, available):
    class Adapter:
        async def available_agents(self, _task):
            return found

    coordinator = TaskCoordinator.__new__(TaskCoordinator)
    coordinator.adapter = Adapter()

    assert await coordinator._available_agents({}) == frozenset(available)


def _agent_options(parser, path=()):
    """(subcommand path, choices, default) of every --agent option of the CLI."""
    found = []
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            for name, child in action.choices.items():
                found.extend(_agent_options(child, (*path, name)))
        elif "--agent" in action.option_strings:
            found.append((" ".join(path), action.choices, action.default))
    return found


def test_cli_publishes_the_listed_agents_in_one_order():
    options = _agent_options(build_parser())

    assert len(options) >= 9
    for path, choices, default in options:
        assert list(choices or ()) == ["claude", "codex", "agy", "grok"], path
        assert default in (None, "claude", "codex"), path


def test_cli_start_help_marks_antigravity_and_grok_as_previews_the_host_must_offer():
    helps = []

    def walk(parser):
        for action in parser._actions:
            if isinstance(action, argparse._SubParsersAction):
                for child in action.choices.values():
                    walk(child)
            elif "--agent" in action.option_strings and action.default is not None:
                helps.append(action.help)

    walk(build_parser())
    assert len(helps) >= 6
    for text in helps:
        assert text.startswith("Antigravity (agy) and Grok (grok) are previews; "), text
        assert "the host's Better Agent Terminal must offer them" in text
        assert text.endswith("Confined starts of either require a verified host account."), text


def _enums(schema, name):
    """Every enum that a tool schema gives the property ``name``, wherever the schema nests it."""
    found = []
    if isinstance(schema, dict):
        prop = (schema.get("properties") or {}).get(name)
        if isinstance(prop, dict):
            found.extend(item["enum"] for item in (prop, *(prop.get("anyOf") or ())) if "enum" in item)
        for value in schema.values():
            found.extend(_enums(value, name))
    elif isinstance(schema, list):
        for value in schema:
            found.extend(_enums(value, name))
    return found


async def test_mcp_tools_publish_the_listed_agents_in_one_order(mock, tmp_path, monkeypatch):
    monkeypatch.setenv("BATC_TEST_TOKEN", "fixture-token")
    server, fleet = build_server(make_config(mock, writes=True, orchestrate=True))
    try:
        tools = {tool.name: json.loads(json.dumps(tool.input_schema)) for tool in await server.list_tools()}
    finally:
        await fleet.close()

    agents = {name: enums for name, schema in tools.items() if (enums := _enums(schema, "agent"))}
    leads = {name: enums for name, schema in tools.items() if (enums := _enums(schema, "lead_agent"))}

    assert len(agents) >= 6 and all(enum == ["claude", "codex", "agy", "grok"] for enums in agents.values() for enum in enums), agents
    assert leads and all(enum == ["codex", "claude"] for enums in leads.values() for enum in enums), leads


def test_every_listed_kind_has_its_presets_and_confined_start_options():
    kinds = set(agent_kinds.SESSION_KINDS)

    assert {kind for kind, _ in agent_kinds.PRESETS} == kinds == set(confinement.CONFINED_OPTIONS)
    assert set(agent_kinds.PRESETS) == {(kind, worktree) for kind in kinds for worktree in (True, False)}
    assert len(set(agent_kinds.PRESETS.values())) == len(agent_kinds.PRESETS)
    for (kind, _), preset in agent_kinds.PRESETS.items():
        assert service.agent_kind(preset) == kind
    # A task can only be led by an agent that a managed session can run.
    assert set(agent_kinds.LEAD_KINDS) <= kinds


@pytest.mark.parametrize("kinds,text", [
    (("claude",), "claude"), (("claude", "codex"), "claude or codex"), (("a", "b", "c"), "a, b or c")])
def test_refusal_names_the_listed_kinds(kinds, text):
    assert agent_kinds.listed(kinds) == text
