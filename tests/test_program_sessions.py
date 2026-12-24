"""Session channels and evidence for agents running on the host."""
import pytest

from bat_agent_connector import confinement, lifecycle, orchestrate, registry, service
from bat_agent_connector.errors import ConnectionLost
from bat_agent_connector.session_permissions import PermissionsRefused, _loaded
from tests.mockbat import MockBac
from tests.test_confinement import MANAGED, enable_programs


@pytest.fixture
async def fleet(mock, fleet_factory):
    mock.bac = MockBac()
    mock.bac.enable_agents()
    f = fleet_factory(writes=True, orchestrate=True, default_permission_mode="allow_all",
                      safety={"write_min_interval_s": 0}, **MANAGED)
    try:
        yield f
    finally:
        await f.close()


@pytest.mark.parametrize("agent", ["claude", "codex", "agy", "grok"])
@pytest.mark.parametrize("initial", [True, False])
async def test_lost_send_reply_preserves_delivery(fleet, mock, monkeypatch, agent, initial):
    client = fleet.client("h1")
    original = client._roundtrip
    replies = []

    async def lose_first(frame, timeout, **kwargs):
        reply = await original(frame, timeout, **kwargs)
        if frame["channel"] == "claude:send-message":
            replies.append(reply["result"])
            if len(replies) == 1:
                raise ConnectionLost("lost reply")
        return reply

    monkeypatch.setattr(client, "_roundtrip", lose_first)
    mock.echo_sends = agent == "claude"
    started = await orchestrate.session_start(fleet, "h1", "demo-project", agent,
                                                prompt="hello" if initial else None, confirm=True)
    sid = started["session_id"]
    if initial:
        assert started["prompt_sent"] is (agent in ("claude", "agy", "grok"))
    elif agent == "codex":
        with pytest.raises(ConnectionLost):
            await service.session_send(fleet, "h1", sid, "hello", confirm=True)
    else:
        result = await service.session_send(fleet, "h1", sid, "hello", confirm=True)
        assert result["turn_attribution"] == "exact_echo"
        assert registry.get_turn("h1", sid, result["turn_marker"])
    frames = [f["params"] for f in mock.invokes if f["channel"] == "claude:send-message"]
    assert len(frames) == (1 if agent == "codex" else 2)
    if agent == "codex":
        return
    assert frames[0] == frames[1]
    if agent in ("agy", "grok"):
        assert replies[1]["duplicate"] is True
    assert [m["id"] for m in mock.states[sid]["messages"]] == [frames[0]["clientMessageId"]]


@pytest.mark.parametrize("agent", ["claude", "codex", "agy", "grok"])
async def test_session_controls(fleet, mock, agent):
    sid = (await orchestrate.session_start(fleet, "h1", "demo-project", agent, confirm=True))["session_id"]
    soft = await service.session_interrupt(fleet, "h1", sid, "soft", confirm=True)
    hard = await service.session_interrupt(fleet, "h1", sid, "hard", confirm=True)
    assert hard["channel"] == "claude:abort-session"
    if agent == "codex":
        assert soft["channel"] == hard["channel"] and "Codex" in soft["note"]
        assert service._state_safe(agent, {"isStreaming": True})
        _loaded({"isStreaming": True}, agent)
    else:
        assert soft["channel"] == "claude:interrupt-turn" and soft["note"] is None
        assert not service._state_safe(agent, {"isStreaming": True})
        for meta, code in [({}, "PERMISSIONS_IDLE_UNPROVEN"), ({"isStreaming": True}, "PERMISSIONS_STREAMING")]:
            with pytest.raises(PermissionsRefused) as exc:
                _loaded(meta, agent)
            assert exc.value.code == code
        mock.metas[sid]["isStreaming"] = True
        with pytest.raises(lifecycle.TurnInFlight):
            await lifecycle.session_set_permissions(fleet, "h1", sid, mode="default", confirm=True)
        assert not mock.perm_calls
    mock.metas[sid]["isStreaming"] = False
    changed = await lifecycle.session_set_permissions(fleet, "h1", sid, mode="default", confirm=True)
    if agent == "codex":
        assert changed["note"] == "applies from the next turn"
        assert [ch for ch, _ in mock.perm_calls] == ["claude:set-codex-sandbox-mode", "claude:set-codex-approval-policy"]
    else:
        assert changed["note"] == "applies now (session idle)"
        assert mock.perm_calls == [("claude:set-permission-mode", {"sessionId": sid, "mode": "default"})]
        assert mock.metas[sid]["permissionMode"] == "default"
    assert confinement.resume_options("h1", sid, agent) == confinement.CONFINED_OPTIONS[agent]


@pytest.mark.parametrize("agent", ["agy", "grok"])
@pytest.mark.parametrize("use_worktree", [True, False])
@pytest.mark.parametrize("policy", ["allow_all", "default", "confined"])
async def test_program_start_options(fleet, mock, agent, use_worktree, policy):
    hc = fleet.config.host("h1")
    hc.default_permission_mode = policy
    hc.codex_model = "codex-only"
    if policy == "confined":
        enable_programs(mock, fleet)
    model = "fixture-model" if use_worktree else None
    result = await orchestrate.session_start(fleet, "h1", "demo-project", agent, confirm=True,
                                               use_worktree=use_worktree, model=model, prompt="hello")
    options, = [f["params"]["options"] for f in mock.invokes if f["channel"] == "claude:start-session"]
    assert options["agentPreset"] == agent + ("-agent-worktree" if use_worktree else "-agent")
    assert options.get("model") == model and ("model" in options) == use_worktree
    mode = {"allow_all": "bypassPermissions", "confined": "default"}.get(policy)
    assert {k: options[k] for k in confinement.OPTION_KEYS if k in options} == (
        {"permissionMode": mode} if mode else {})
    sid = result["session_id"]
    assert mock.metas[sid]["agent"]["id"] == agent
    assert result["prompt_sent"] and mock.states[sid]["messages"][0]["content"] == "hello"
    assert mock.channels().count("bac:agents") == 1
    if use_worktree:
        assert mock.channels().index("bac:agents") < mock.channels().index("worktree:create")
    cap = confinement.host_capability(fleet, "h1")["agents"][agent]
    assert cap["reachable_options"] == ["permissionMode"]
    level = "host_account" if policy == "confined" else "none"
    assert cap["verified_level"] == cap["requested_level"] == result["confinement"]["level"] == level
    if policy == "confined":
        assert confinement.resume_options("h1", sid, agent) == {"permissionMode": "default"}


@pytest.mark.parametrize("agent", ["agy", "grok"])
@pytest.mark.parametrize("verified", [True, False])
def test_program_mode_cannot_prove_approval(agent, verified):
    for mode in ("default", "plan", None, "bypassPermissions"):
        options = {"permissionMode": mode} if mode else {}
        record = confinement.snapshot(agent, options, account={"status": "verified" if verified else "unknown"})
        assert record["level"] == ("host_account" if verified and mode != "bypassPermissions" else "none")
        assert ("host_account" in record["mechanisms"]) is verified
        assert "claude_permissions" not in record["mechanisms"]
    assert confinement.policy_options(agent, "default", "plan") == {}
    assert confinement.policy_options(agent, "allow_all", "plan") == {"permissionMode": "bypassPermissions"}


@pytest.mark.parametrize("agent", ["agy", "grok"])
@pytest.mark.parametrize("failure,code", [
    ("old", "AGENT_NOT_OFFERED"), ("off", "AGENT_NOT_OFFERED"), ("no_bac", "AGENT_NOT_OFFERED"),
    ("missing", "AGENT_NOT_OFFERED"), ("preset", "AGENT_NOT_OFFERED"),
    ("unavailable", "AGENT_NOT_INSTALLED"), ("account", "CONFINEMENT_UNSUPPORTED"),
    ("UNSUPPORTED_FEATURE", "AGENT_NOT_OFFERED"), ("UNKNOWN_CHANNEL", "AGENT_NOT_OFFERED"),
    ("CONTEXT_NOT_SUPPORTED", "AGENT_NOT_OFFERED"),
])
async def test_refusal_precedes_host_writes(fleet, mock, agent, failure, code):
    if failure.isupper():
        mock.bac.agents_error = failure
    if failure == "old":
        mock.bac = MockBac()
    elif failure == "off":
        mock.bac.features["agents"] = False
    elif failure == "no_bac":
        mock.bac = None
    elif failure == "missing":
        mock.bac.agents = [r for r in mock.bac.agents if r["id"] != agent]
    elif failure == "preset":
        for row in mock.bac.agents:
            row["presets"] = [row["presets"][0]]
    elif failure == "unavailable":
        for row in mock.bac.agents:
            row["available"] = False
    with pytest.raises(confinement.ConfinementRefused) as exc:
        await orchestrate.session_start(fleet, "h1", "demo-project", agent, confirm=True,
                                        write_scope="confined" if failure == "account" else None)
    assert exc.value.code == code and exc.value.sent is False
    if failure == "unavailable":
        assert agent in str(exc.value)
    assert mock.channels().count("worktree:create") == mock.channels().count("claude:start-session") == 0
    assert not registry.list_entries()


@pytest.mark.parametrize("agent", ["agy", "grok"])
async def test_mismatched_identity_keeps_session_without_prompt(fleet, mock, agent):
    mock.bac.meta_agent_id = "other"
    with pytest.raises(confinement.ConfinementRefused, match="START_SESSION_MISMATCH"):
        await orchestrate.session_start(fleet, "h1", "demo-project", agent, confirm=True, prompt="hello")
    assert mock.channels().count("claude:start-session") == 1
    assert "claude:send-message" not in mock.channels() and "worktree:remove" not in mock.channels()
    row, = registry.list_entries()
    assert row["error_code"] == "START_SESSION_MISMATCH" and row["session_id"] in mock.metas


@pytest.mark.parametrize("agent", ["agy", "grok"])
async def test_same_message_retry_uses_exact_echo(fleet, mock, agent):
    sid = (await orchestrate.session_start(fleet, "h1", "demo-project", agent, confirm=True))["session_id"]
    for interval in (0, 60):
        fleet.config.safety.write_min_interval_s = interval
        sent = await service.session_send(fleet, "h1", sid, "keep", confirm=True, message_id="exact-id")
        assert sent["turn_marker"] == "exact-id" and sent["turn_attribution"] == "exact_echo"
    assert len(mock.states[sid]["messages"]) == 1


@pytest.mark.parametrize("agent", ["agy", "grok"])
def test_mock_program_identity_and_setters(mock, agent):
    p = {"sessionId": "new", "options": {"cwd": "/srv/demo", "agentPreset": agent + "-agent"}}
    mock.bac = MockBac()
    mock.dispatch("claude:start-session", p)
    assert "agent" not in mock.metas["new"]
    mock.bac.enable_agents()
    mock.dispatch("claude:start-session", p)
    assert set(mock.metas["new"]["agent"]) == {"id", "name", "version"}
    assert mock.metas["new"]["agent"]["id"] == agent
    for channel in ("claude:set-codex-sandbox-mode", "claude:set-codex-approval-policy"):
        assert mock.dispatch(channel, p) is False
    assert mock.metas["new"]["permissionMode"] == "default"


@pytest.mark.parametrize("agent", ["agy", "grok"])
async def test_program_account_required_at_admission_and_transport(fleet, mock, agent):
    enable_programs(mock, fleet)
    fleet.confinement_runner.status = "unknown"
    with pytest.raises(confinement.ConfinementRefused, match="CONFINEMENT_UNSUPPORTED"):
        await confinement.start_decision(fleet, "h1", agent, confined=True)
    fleet.confinement_runner.status = "verified"
    _, _, record = await confinement.start_decision(fleet, "h1", agent, confined=True)
    fleet.config.host("h1").confinement = {}
    with pytest.raises(confinement.ConfinementRefused, match="HOST_ACCOUNT_UNVERIFIED"):
        await confinement.guard_start_frame(fleet, "h1", record)


@pytest.mark.parametrize("agent", ["agy", "grok"])
def test_mock_rejects_unavailable_model(mock, agent):
    mock.bac = MockBac()
    mock.bac.enable_agents()
    mock.bac.models[agent] = {"offered"}
    with pytest.raises(RuntimeError, match="Model unavailable"):
        mock.dispatch("claude:start-session", {"sessionId": "new", "options": {
            "cwd": "/srv/demo", "agentPreset": agent + "-agent", "model": "unsupported"}})
    assert "new" not in mock.metas


@pytest.mark.parametrize("kind", [None, "other-agent"])
@pytest.mark.parametrize("echo", [True, False])
async def test_unlisted_turn_marker_uses_echo_evidence(fleet, mock, kind, echo):
    sid = "sess-claude-0001"
    if echo:
        mock.states[sid]["messages"].append({"id": "sent", "role": "user", "content": "hello", "timestamp": 456})
    marker = await service._find_turn_marker(fleet.client("h1"), sid, kind, "sent", 123, tries=1)
    assert marker["turn_marker"] == "sent"
    assert marker["marker_source"] == ("sent_message" if echo else "pending_echo")


@pytest.mark.parametrize("preset", [None, "other-agent"])
@pytest.mark.parametrize("action", ["send", "interrupt"])
async def test_unlisted_session_notes(fleet, mock, preset, action):
    from tests.conftest import adopt

    sid = "sess-claude-0001"
    adopt(sid, agent_preset=preset)
    if preset is None:
        mock.ws_doc["terminals"].pop(0)
    else:
        mock.ws_doc["terminals"][0]["agentPreset"] = preset
    if action == "send":
        mock.echo_sends = True
        result = await service.session_send(fleet, "h1", sid, "hello", confirm=True)
        assert result["note"] == "reuse message_id to retry safely; pass turn_marker as after= to session_wait/session_read"
    else:
        result = await service.session_interrupt(fleet, "h1", sid, "soft", confirm=True)
        assert result["channel"] == "claude:abort-session"
        assert result["note"] == "Codex has no soft interrupt; used abort-session (turn interrupt, session stays)"


def test_unknown_kind_has_no_permission_contract():
    from bat_agent_connector.errors import WriteRefused

    with pytest.raises(WriteRefused, match="agent must be claude, codex, agy or grok"):
        lifecycle.permission_configuration("h1", "s", "unknown", "allow_all")


@pytest.mark.parametrize("agent", ["agy", "grok"])
async def test_program_cannot_be_a_planner(fleet, mock, agent):
    from bat_agent_connector.errors import WriteRefused

    with pytest.raises(WriteRefused, match="planner"):
        await orchestrate.session_start(fleet, "h1", "demo-project", agent, confirm=True, confinement_role="planner")
    assert not mock.channels()


@pytest.mark.parametrize("agent", ["agy", "grok"])
async def test_filter_program_sessions_without_claude_history(fleet, mock, agent):
    from bat_agent_connector import triage

    terminal = mock.ws_doc["terminals"][0]
    terminal["agentPreset"] = agent + "-agent"
    for result in (await service.sessions_list(fleet, agent=agent),
                   await triage.sessions_triage(fleet, agent=agent, use_jev="never")):
        row, = result["sessions"]
        assert row["session_id"] == terminal["id"] and row["agent_kind"] == agent
    assert "claude:list-sessions" not in mock.channels()


@pytest.mark.parametrize("agent", ["agy", "grok"])
async def test_resume_restores_program_permission_mode_and_echo(fleet, mock, agent):
    enable_programs(mock, fleet)
    started = await orchestrate.session_start(fleet, "h1", "demo-project", agent, confirm=True, write_scope="confined")
    sid = started["session_id"]
    mock.metas.pop(sid)
    sent = await service.session_send(fleet, "h1", sid, "continue", confirm=True, ensure_loaded=True)
    assert sent["resumed"] and sent["turn_marker"] == sent["message_id"]
    options, = [f["params"]["options"] for f in mock.invokes if f["channel"] == "claude:client-resume"]
    assert options["agentPreset"] == agent + "-agent-worktree"
    assert {key: options[key] for key in confinement.OPTION_KEYS if key in options} == {"permissionMode": "default"}
    assert mock.metas[sid]["agent"]["id"] == agent


@pytest.mark.parametrize("agent", ["claude", "codex"])
async def test_start_frame_accepts_original_snapshot_without_account(fleet, agent):
    record = confinement.snapshot(agent, confinement.CONFINED_OPTIONS[agent])
    await confinement.guard_start_frame(fleet, "h1", record)


@pytest.mark.parametrize("agent", ["agy", "grok", "claude", "codex"])
@pytest.mark.parametrize("meta", [None, [], {}, {"cwd": "/elsewhere"}, {"cwd": "/wanted"},
                                  {"cwd": "/wanted", "agent": {"id": "other"}}])
def test_start_evidence_requires_a_folder_before_agent_identity(agent, meta):
    expected = {"cwd": "/wanted"}
    if not isinstance(meta, dict) or not meta.get("cwd"):
        code = "CONFINEMENT_START_UNSETTLED"
    elif meta["cwd"] != expected["cwd"] or agent in ("agy", "grok"):
        code = "START_SESSION_MISMATCH"
    else:
        confinement.guard_start_cwd(expected, meta, agent=agent)
        return
    with pytest.raises(confinement.ConfinementRefused) as exc:
        confinement.guard_start_cwd(expected, meta, agent=agent)
    assert exc.value.code == code


@pytest.mark.parametrize("agent", ["agy", "grok"])
async def test_unread_program_start_keeps_reservation(fleet, mock, monkeypatch, agent):
    client = fleet.client("h1")
    invoke = client.invoke

    async def lost(channel, *args, **kwargs):
        result = await invoke(channel, *args, **kwargs)
        if channel == "claude:get-session-meta":
            monkeypatch.setattr(client, "invoke", invoke)
            raise ConnectionLost("lost metadata")
        return result

    monkeypatch.setattr(client, "invoke", lost)
    with pytest.raises(confinement.ConfinementRefused) as exc:
        await orchestrate.session_start(fleet, "h1", "demo-project", agent, confirm=True, prompt="hello")
    entry, = registry.list_entries()
    assert exc.value.code == entry["error_code"] == "CONFINEMENT_START_UNSETTLED"
    assert entry["status"] == "uncertain"
    confinement.guard_start_record(entry)
    assert mock.channels().count("claude:start-session") == 1
    assert "claude:send-message" not in mock.channels() and "worktree:remove" not in mock.channels()


@pytest.mark.parametrize("agent", ["agy", "grok"])
@pytest.mark.parametrize("worktree", [True, False])
@pytest.mark.parametrize("offer", ["absent", "other_preset", "unavailable", "available", "lost", "loaded"])
async def test_resume_requires_current_offer_for_original_preset(fleet, mock, monkeypatch, agent, worktree, offer):
    result = await orchestrate.session_start(fleet, "h1", "demo-project", agent,
                                             use_worktree=worktree, confirm=True)
    sid = result["session_id"]
    if offer != "loaded":
        del mock.metas[sid]
    client = fleet.client("h1")
    if offer == "absent":
        mock.bac = MockBac()
        await client.close()
    elif offer == "other_preset":
        row = next(r for r in mock.bac.agents if r["id"] == agent)
        row["presets"].remove(result["agent_preset"])
    elif offer == "unavailable":
        for row in mock.bac.agents:
            row["available"] = False
    elif offer == "lost":
        async def lost():
            raise ConnectionLost("lost listing")
        monkeypatch.setattr(client, "bac_agents", lost)
    before = len(mock.channels())
    send = service.session_send(fleet, "h1", sid, "continue", confirm=True, ensure_loaded=True)
    if offer in ("available", "loaded"):
        sent = await send
        assert sent["resumed"] is (offer == "available")
    elif offer == "lost":
        with pytest.raises(ConnectionLost, match="lost listing"):
            await send
    else:
        with pytest.raises(confinement.ConfinementRefused) as exc:
            await send
        code = "AGENT_NOT_INSTALLED" if offer == "unavailable" else "AGENT_NOT_OFFERED"
        assert exc.value.code == code and exc.value.sent is False
    channels = [ch for ch in mock.channels()[before:]
                if ch in ("bac:agents", "claude:client-resume", "claude:send-message")]
    if offer == "available":
        assert channels == ["bac:agents", "claude:client-resume", "claude:send-message"]
    elif offer == "loaded":
        assert channels == ["claude:send-message"]
    else:
        assert channels == ([] if offer in ("absent", "lost") else ["bac:agents"])


@pytest.mark.parametrize("agent", ["claude", "codex"])
async def test_resume_original_agents_without_discovery(fleet, mock, agent):
    sid = (await orchestrate.session_start(fleet, "h1", "demo-project", agent, confirm=True))["session_id"]
    del mock.metas[sid]
    mock.echo_sends = True
    sent = await service.session_send(fleet, "h1", sid, "continue", confirm=True, ensure_loaded=True)
    assert sent["resumed"] and mock.channels().count("claude:client-resume") == 1
    assert "bac:agents" not in mock.channels()
