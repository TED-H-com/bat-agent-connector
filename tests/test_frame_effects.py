"""A host reply and a confirmed change are different observations."""
import asyncio

import pytest

from bat_agent_connector import client as client_mod
from bat_agent_connector import safety
from bat_agent_connector.errors import BacReplyError, ConnectionLost
from bat_agent_connector.operations import AmbiguousOutcome, StepFailed
from tests import test_bac_append as tabs
from tests.operation_helpers import settle_operations
from tests.test_operation_effects import SYNTHETIC, step_effects, synthetic_service

host = tabs.host
SEND = "claude:send-message"


async def run_step(tmp_path, perform, status):
    async def run(ctx):
        await ctx.step("frame", perform)
        return {}

    journal, ops = synthetic_service(tmp_path / "ops.db", run)
    try:
        op, _ = ops.create(SYNTHETIC, action="fixture", idempotency_key="frame")
        await settle_operations(ops)
        result = ops.get(op["operation_id"])
        assert result["status"] == status, result
        return step_effects(ops, op["operation_id"])["frame"]
    finally:
        journal.close()


def classify(audit, channel, outcome):
    audit.record_after_effect(effect_sent=True, effect_outcome=outcome, channel=channel, phase="result")


@pytest.mark.parametrize("status,outcome,expected", [
    ("failed", None, None), ("uncertain", None, None), ("succeeded", None, [SEND]),
    ("failed", "accepted", [SEND]), ("succeeded", "unknown", None), ("succeeded", "error", None),
])
async def test_frame_settlement(tmp_path, mock, status, outcome, expected):
    audit = safety.Audit(safety.SafetyConfig(), tmp_path / "audit.jsonl")
    mock.handlers[SEND] = lambda params: {"accepted": True}
    async with tabs.client_for(mock) as client:
        async def perform():
            await client._invoke_checked(SEND, {}, None)
            if outcome:
                classify(audit, SEND, outcome)
            if status == "failed":
                raise StepFailed("REFUSED", "a later step was refused")
            if status == "uncertain":
                raise AmbiguousOutcome("receipt missing")
            return {}
        assert await run_step(tmp_path, perform, status) == expected


@pytest.mark.parametrize("fault", ["envelope", "disconnect"])
async def test_failed_second_frame_does_not_reclassify_the_first(tmp_path, host, monkeypatch, fault):
    audit = safety.Audit(safety.SafetyConfig(), tmp_path / "audit.jsonl")
    reports = []
    async with tabs.client_for(host) as client:
        original = client._roundtrip
        async def disconnect(frame, timeout, **kwargs):
            await original(frame, timeout, **kwargs)
            raise ConnectionLost("reply lost")

        async def perform():
            sid = "sess-first"
            appended = await client.append_workspace_terminal("default", tabs.terminal(sid), grant=tabs.tab_grant(sid))
            assert appended["appended"]
            classify(audit, tabs.ADD, "accepted")
            host.bac.append_error = "TERMINAL_EXISTS"
            if fault == "disconnect":
                monkeypatch.setattr(client, "_roundtrip", disconnect)
            with pytest.raises(BacReplyError if fault == "envelope" else ConnectionLost):
                await client._bac_call(tabs.ADD, tabs.bac_frames(host, tabs.ADD)[0]["params"],
                                       write=True, check=lambda result, state: result)
            classify(audit, tabs.ADD, "error")
            reports.extend(safety._result_sink.get().effects)
            return {}
        assert await run_step(tmp_path, perform, "succeeded") == [tabs.ADD]
        assert len(reports) == 2
        assert safety.effect_names(reports[:1]) == [tabs.ADD]
        assert safety.effect_names(reports[1:], succeeded=True) == []


@pytest.mark.parametrize("fault", ["busy", "disconnect", "invalid"])
async def test_each_transport_attempt_has_its_own_report(tmp_path, mock, monkeypatch, fault):
    monkeypatch.setattr(client_mod, "_retry_pause", lambda _: asyncio.sleep(0))
    mock.handlers[SEND] = lambda params: {"accepted": True}
    reports = []
    async with tabs.client_for(mock) as client:
        original = client._roundtrip
        async def roundtrip(frame, timeout, **kwargs):
            reply = await original(frame, timeout, **kwargs)
            if frame["channel"] == SEND and mock.channels().count(SEND) == 1:
                if fault == "disconnect":
                    raise ConnectionLost("reply lost")
                if fault == "busy":
                    return {"type": "invoke-error", "error": client_mod.BUSY_TEXT}
                return {"type": "invoke-result"}
            return reply

        monkeypatch.setattr(client, "_roundtrip", roundtrip)
        async def perform():
            await client._invoke_checked(SEND, {"clientMessageId": "message"}, None, retry_on_disconnect=True)
            reports.extend(safety._result_sink.get().effects)
            return {}
        stored = await run_step(tmp_path, perform, "succeeded")
        assert stored == (None if fault == "invalid" else [SEND])
        assert len(reports) == mock.channels().count(SEND) == (1 if fault == "invalid" else 2)
        assert safety.effect_names(reports) == []
        assert safety.effect_names(reports[:1], succeeded=True) == []


@pytest.mark.parametrize("reply", [False, {}])
async def test_unconfirmed_workspace_save_is_not_an_append(tmp_path, mock, controller_context, reply):
    mock.handlers["workspace:save"] = lambda params: reply
    async with tabs.client_for(mock) as client:
        async def perform():
            sid = "sess-unsaved"
            result = await client.append_workspace_terminal("default", tabs.terminal(sid), grant=tabs.tab_grant(sid))
            assert result["appended"] is False
            return result
        assert await run_step(tmp_path, perform, "succeeded") is None


async def test_already_registered_is_not_a_new_append(tmp_path, host, monkeypatch):
    async with tabs.client_for(host) as client:
        original = client._roundtrip
        async def present(frame, timeout, **kwargs):
            reply = await original(frame, timeout, **kwargs)
            if frame["channel"] == tabs.ADD:
                reply["result"]["value"]["appended"] = False
            return reply

        monkeypatch.setattr(client, "_roundtrip", present)
        async def perform():
            sid = "sess-present"
            result = await client.append_workspace_terminal("default", tabs.terminal(sid), grant=tabs.tab_grant(sid))
            assert result["identical"]
            classify(safety.Audit(safety.SafetyConfig(), tmp_path / "audit.jsonl"), tabs.ADD, "accepted")
            return result
        assert await run_step(tmp_path, perform, "succeeded") is None


@pytest.mark.parametrize("reply", [{"success": False}, {}])
async def test_rehydrate_reads_status_even_without_an_ack(tmp_path, mock, controller_context, reply):
    from dataclasses import replace

    from bat_agent_connector import orchestrate

    mock.handlers["worktree:rehydrate"] = lambda params: reply
    async with tabs.client_for(mock) as client:
        async def perform():
            sid = "sess-restore"
            grant = replace(tabs.tab_grant(sid), action="worktree.rehydrate",
                            channels=tabs.BY_ACTION["worktree.rehydrate"].channels)
            terminal = tabs.terminal(sid, worktreePath="/srv/tree", worktreeBranch="restore")
            assert await orchestrate._wt_status(client, terminal, rehydrate=grant) == (None, True)
            return {}
        assert await run_step(tmp_path, perform, "succeeded") is None


async def test_same_channel_replies_in_separate_tasks(tmp_path, mock):
    audit = safety.Audit(safety.SafetyConfig(), tmp_path / "audit.jsonl")
    mock.handlers[SEND] = lambda params: {"accepted": params["prompt"] == "second"}
    first, second = asyncio.Event(), asyncio.Event()
    reports = []
    async with tabs.client_for(mock) as client:
        async def send(prompt):
            if prompt == "second":
                await first.wait()
            reply = await client._invoke_checked(SEND, {"prompt": prompt}, None)
            if prompt == "first":
                first.set()
                await second.wait()
            else:
                second.set()
            classify(audit, SEND, safety.audit_reply_outcome(reply))

        async def perform():
            await asyncio.gather(send("first"), send("second"))
            reports.extend(safety._result_sink.get().effects)
            raise StepFailed("REFUSED", "later refusal")
        assert await run_step(tmp_path, perform, "failed") == [SEND]
        assert safety.effect_names(reports[:1]) == []
        assert safety.effect_names(reports[1:]) == [SEND]
