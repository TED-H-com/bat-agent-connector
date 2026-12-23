"""#541: a failed operation says which outside effects had already completed.

Every case runs the real operation service on the mock host, temporary Git or synthetic actions; nothing is
resent and no live host or provider is used.
"""
import asyncio
import json

import pytest

from bat_agent_connector import api_auth, confinement, registry
from bat_agent_connector.errors import InvokeTimeout
from tests import test_api_v1 as api
from tests import test_session_start_operations as starts
from tests.conftest import adopt
from tests.operation_helpers import settle_operations
from tests.test_operations_unification import restarted_daemon

daemon, served = api.daemon, api.served
fixed_git = starts.fixed_git
PERSON = api_auth.Principal("operator-dashboard", frozenset({"operate", "observe"}))
CODEX = "sess-codex-0002"


def step_effects(ops, operation_id):
    rows = ops.db.execute("SELECT name,effects FROM operation_steps WHERE operation_id=? ORDER BY seq",
                          (operation_id,)).fetchall()
    return {row["name"]: json.loads(row["effects"]) if row["effects"] is not None else None for row in rows}


def resume_first(mock, *, streaming_after=False):
    """The session is not loaded, so the send step first resumes it on the host."""
    mock.metas[api.MANUAL] = None

    def resume(params):
        mock.metas[api.MANUAL] = {"cwd": params["options"]["cwd"], "isStreaming": streaming_after}
        return {"ok": True}

    mock.handlers["claude:client-resume"] = resume


async def direct_send(d, key="effects-send"):
    op, _ = api.send_op(d, key=key)
    await settle_operations(d.ops)
    return d.ops.get(op["operation_id"])


async def test_resume_then_message_refused_by_the_connector(daemon, mock):
    adopt(api.MANUAL)
    resume_first(mock, streaming_after=True)
    out = await direct_send(daemon)
    assert (out["status"], out["error_code"]) == ("failed", "REFUSED"), out
    assert [f["channel"] for f in api.write_frames(mock)] == ["claude:client-resume"]
    assert step_effects(daemon.ops, out["operation_id"]) == {"send": ["claude:client-resume"]}
    await daemon.fleet.close()


async def test_resume_then_message_refused_by_the_host_in_its_reply(daemon, mock):
    adopt(api.MANUAL)
    resume_first(mock)
    mock.handlers["claude:send-message"] = lambda params: {"ok": True, "accepted": False}
    out = await direct_send(daemon)
    # Today this refusal ends needs_attention, not failed; the step still keeps only the resume.
    assert (out["status"], out["error_code"]) == ("needs_attention", "NOT_ACCEPTED"), out
    assert [f["channel"] for f in api.write_frames(mock)] == ["claude:client-resume", "claude:send-message"]
    assert step_effects(daemon.ops, out["operation_id"]) == {"send": ["claude:client-resume"]}
    await daemon.fleet.close()


async def test_worktree_created_then_start_refused(daemon, mock, monkeypatch):
    async def refuse(*args, **kwargs):
        raise confinement.ConfinementRefused("HOST_ACCOUNT_UNVERIFIED", "pre-frame", sent=False)

    monkeypatch.setattr(confinement, "guard_start_frame", refuse)
    out = await starts.create(daemon)
    assert (out["status"], out["error_code"]) == ("failed", "HOST_ACCOUNT_UNVERIFIED"), out
    assert "claude:start-session" not in mock.channels()
    effects = {name: value for name, value in step_effects(daemon.ops, out["operation_id"]).items() if value}
    assert effects == {"worktree.create": ["worktree:create"]}
    await daemon.fleet.close()


async def test_codex_first_permission_frame_then_second_refused(daemon, mock, monkeypatch):
    adopt(CODEX, agent_preset="codex-agent")
    client = daemon.fleet.client("h1")
    original = client.invoke

    async def invoke(channel, params=None, **kwargs):
        if channel == "claude:set-codex-approval-policy":
            registry.update("h1", CODEX, cwd="/srv/elsewhere")  # the binding changes before the second frame
        return await original(channel, params, **kwargs)

    monkeypatch.setattr(client, "invoke", invoke)
    op, _ = daemon.ops.create(PERSON, action="session.permissions", target={"host": "h1", "session_id": CODEX},
                              params={"mode": "default"}, idempotency_key="effects-permissions")
    await settle_operations(daemon.ops)
    out = daemon.ops.get(op["operation_id"])
    assert (out["status"], out["error_code"]) == ("failed", "TASK_BINDING_MISMATCH"), out
    assert [f["channel"] for f in api.write_frames(mock)] == ["claude:set-codex-sandbox-mode"]
    effects = {name: value for name, value in step_effects(daemon.ops, out["operation_id"]).items() if value}
    assert effects == {"permissions.sandbox": ["claude:set-codex-sandbox-mode"]}
    await daemon.fleet.close()


async def test_first_effect_step_refused_records_nothing(daemon, mock):
    adopt(api.MANUAL)
    mock.metas[api.MANUAL] = {**mock.metas[api.MANUAL], "isStreaming": True}
    out = await direct_send(daemon)
    assert (out["status"], out["error_code"]) == ("failed", "REFUSED"), out
    assert api.write_frames(mock) == []
    assert step_effects(daemon.ops, out["operation_id"]) == {"send": None}
    await daemon.fleet.close()


async def test_succeeded_send_records_its_frame(daemon, mock):
    adopt(api.MANUAL)
    mock.echo_sends = True
    out = await direct_send(daemon)
    assert out["status"] == "succeeded", out
    assert step_effects(daemon.ops, out["operation_id"]) == {"send": ["claude:send-message"]}
    await daemon.fleet.close()


async def test_uncertain_send_keeps_the_resume_it_observed(daemon, mock, monkeypatch):
    adopt(api.MANUAL)
    resume_first(mock)
    client = daemon.fleet.client("h1")
    original = client._roundtrip

    async def lost(frame, timeout, **kwargs):
        result = await original(frame, timeout, **kwargs)
        if frame["channel"] == "claude:send-message":
            raise InvokeTimeout("reply lost after the frame")
        return result

    monkeypatch.setattr(client, "_roundtrip", lost)
    monkeypatch.setattr(daemon.adapter, "reconcile_send", lambda *a, **k: asyncio.sleep(0, None))
    out = await direct_send(daemon)
    assert out["status"] == "uncertain", out
    assert step_effects(daemon.ops, out["operation_id"]) == {"send": ["claude:client-resume"]}
    await daemon.fleet.close()


async def test_restart_after_the_worktree_keeps_its_row(daemon, mock, monkeypatch):
    start = daemon.ops._step_start

    def crash(operation_id, name, request, **kwargs):
        if name == "session.start":
            raise asyncio.CancelledError("process stopped before the start step")
        return start(operation_id, name, request, **kwargs)

    async def refuse(*args, **kwargs):
        raise confinement.ConfinementRefused("HOST_ACCOUNT_UNVERIFIED", "pre-frame", sent=False)

    op, _ = daemon.ops.create(starts.START, action="session.start", target={"host": "h1", "workspace": "demo-project"},
                              params={}, idempotency_key="effects-restart")
    with monkeypatch.context() as patch:
        patch.setattr(daemon.ops, "_step_start", crash)
        with pytest.raises(asyncio.CancelledError):
            await daemon.ops._execute(op["operation_id"])
    monkeypatch.setattr(confinement, "guard_start_frame", refuse)
    async with restarted_daemon(daemon) as restarted:
        restarted.ops.db.execute("UPDATE operations SET next_run_at=0 WHERE operation_id=?", (op["operation_id"],))
        await settle_operations(restarted.ops)
        out = restarted.ops.get(op["operation_id"])
        assert (out["status"], out["error_code"]) == ("failed", "HOST_ACCOUNT_UNVERIFIED"), out
        assert mock.channels().count("worktree:create") == 1
        effects = {name: value for name, value in step_effects(restarted.ops, out["operation_id"]).items() if value}
        assert effects == {"worktree.create": ["worktree:create"]}


async def test_worktree_settled_by_its_read_back_then_start_refused(daemon, mock, monkeypatch):
    client = daemon.fleet.client("h1")
    original = client._roundtrip
    dropped = False

    async def lost(frame, timeout, **kwargs):
        nonlocal dropped
        result = await original(frame, timeout, **kwargs)
        if frame["channel"] == "worktree:create" and not dropped:
            dropped = True
            raise InvokeTimeout("reply lost after the frame")
        return result

    async def refuse(*args, **kwargs):
        raise confinement.ConfinementRefused("HOST_ACCOUNT_UNVERIFIED", "pre-frame", sent=False)

    monkeypatch.setattr(client, "_roundtrip", lost)
    monkeypatch.setattr(confinement, "guard_start_frame", refuse)
    out = await starts.create(daemon)
    assert out["status"] == "uncertain", out
    daemon.ops.db.execute("UPDATE operations SET next_run_at=0 WHERE operation_id=?", (out["operation_id"],))
    await settle_operations(daemon.ops)
    out = daemon.ops.get(out["operation_id"])
    assert (out["status"], out["error_code"]) == ("failed", "HOST_ACCOUNT_UNVERIFIED"), out
    assert mock.channels().count("worktree:create") == 1
    effects = {name: value for name, value in step_effects(daemon.ops, out["operation_id"]).items() if value}
    assert effects == {"worktree.create": ["reconciled"]}
    await daemon.fleet.close()


# --- the sink and the column, with synthetic actions on a real journal ---

SYNTHETIC = api_auth.Principal("fixture", frozenset({"operate"}))


def synthetic_service(path, run):
    from bat_agent_connector.operations import ActionDef, OperationService
    from bat_agent_connector.task_journal import Journal

    journal = Journal(path)
    return journal, OperationService(journal, actions=[ActionDef("fixture", "operate", "test", run)])


def test_reporting_without_a_binding_does_nothing():
    from bat_agent_connector import safety

    assert safety.report_effect("claude:send-message") is None
    assert safety.report_effect("claude:send-message", completed=False) is None
    safety._withdraw_effect("claude:send-message")
    reports = []
    with safety.result_audit_sink(lambda *a: None, effects=reports):
        safety.report_effect("worktree:create")
    safety.report_effect("worktree:remove")  # the binding ended
    assert safety.effect_names(reports) == ["worktree:create"]


def test_effect_names_keep_order_drop_duplicates_and_stop_at_the_limit():
    from bat_agent_connector import safety

    reports = [["b", True], ["a", True], ["b", True], ["c", False]] + [[f"e{i}", True] for i in range(40)]
    names = safety.effect_names(reports)
    assert names[:3] == ["b", "a", "e0"] and len(names) == safety.EFFECT_LIMIT == 32


async def test_tasks_inside_a_step_report_to_it_and_a_nested_step_keeps_its_own(tmp_path):
    from bat_agent_connector import safety

    async def run(ctx):
        async def outer():
            async def reporter(name):
                await asyncio.sleep(0)
                safety.report_effect(name)
            await asyncio.gather(asyncio.create_task(reporter("first:task")), reporter("second:task"))
            await asyncio.to_thread(safety.report_effect, "thread:effect")

            async def inner():
                safety.report_effect("inner:effect")
                return {}
            await ctx.step("inner", inner)
            ctx.effect("local.book", lambda: {"kept": True})
            safety.report_effect("outer:after")
            return {}
        await ctx.step("outer", outer)
        return {}

    journal, ops = synthetic_service(tmp_path / "ops.db", run)
    try:
        op, _ = ops.create(SYNTHETIC, action="fixture", idempotency_key="sink")
        await settle_operations(ops)
        assert ops.get(op["operation_id"])["status"] == "succeeded"
        assert step_effects(ops, op["operation_id"]) == {
            "outer": ["first:task", "second:task", "thread:effect", "outer:after"],
            "inner": ["inner:effect"], "local.book": None}
    finally:
        journal.close()


async def test_a_refusal_in_the_reply_withdraws_only_the_latest_frame_of_its_channel(tmp_path):
    from bat_agent_connector import safety

    audit = safety.Audit(safety.SafetyConfig(), tmp_path / "audit.jsonl")

    async def run(ctx):
        async def send():
            safety.report_effect("claude:set-permission-mode")
            safety.report_effect("claude:send-message")
            safety.report_effect("claude:send-message", completed=False)  # answered with an error
            audit.record_after_effect(effect_sent=True, effect_outcome="error", channel="claude:send-message",
                                      phase="result")
            safety.report_effect("claude:interrupt-turn")
            audit.record_after_effect(effect_sent=True, effect_outcome="error", channel="claude:interrupt-turn",
                                      phase="result")
            safety.report_effect("claude:abort-session")
            audit.record_after_effect(effect_sent=True, effect_outcome="unknown", channel="claude:abort-session",
                                      phase="result")
            audit.record_after_effect(effect_sent=False, effect_outcome="error", channel="claude:set-permission-mode",
                                      phase="result")
            return {}
        await ctx.step("send", send)
        return {}

    journal, ops = synthetic_service(tmp_path / "ops.db", run)
    try:
        op, _ = ops.create(SYNTHETIC, action="fixture", idempotency_key="withdraw")
        await settle_operations(ops)
        assert step_effects(ops, op["operation_id"]) == {
            "send": ["claude:set-permission-mode", "claude:send-message", "claude:abort-session"]}
    finally:
        journal.close()


async def test_failed_and_uncertain_steps_record_their_effects_in_the_settling_transaction(tmp_path):
    from bat_agent_connector import safety
    from bat_agent_connector.errors import ConnectionLost
    from bat_agent_connector.operations import StepFailed

    async def run(ctx):
        async def first():
            safety.report_effect("worktree:create")
            raise StepFailed("REFUSED", "later frame refused before it was sent")
        await ctx.step("first", first)
        return {}

    async def lost(ctx):
        async def first():
            safety.report_effect("claude:client-resume")
            raise ConnectionLost("reply lost")
        await ctx.step("first", first)
        return {}

    for name, handler, status in (("failed", run, "failed"), ("uncertain", lost, "uncertain")):
        journal, ops = synthetic_service(tmp_path / f"{name}.db", handler)
        try:
            op, _ = ops.create(SYNTHETIC, action="fixture", idempotency_key=name)
            await settle_operations(ops)
            assert ops.get(op["operation_id"])["status"] == status
            row = ops.db.execute("SELECT status,effects FROM operation_steps WHERE operation_id=?",
                                 (op["operation_id"],)).fetchone()
            assert row["status"] == status
            assert json.loads(row["effects"]) == (["worktree:create"] if name == "failed" else ["claude:client-resume"])
        finally:
            journal.close()


def test_an_older_journal_gains_the_column_once_and_keeps_its_rows(tmp_path):
    import sqlite3

    from bat_agent_connector.task_journal import Journal

    path = tmp_path / "older.db"
    journal = Journal(path)
    now = 1.0
    journal.db.execute("""INSERT INTO operations(operation_id,actor,entry,idem_key,request_hash,action,target,params,
        preconditions,status,error_code,status_reason,created_at,updated_at)
        VALUES('op_older','fixture','http','k','h','fixture','{}','{}','{}','failed','REFUSED','refused',?,?)""",
                       (now, now))
    journal.db.execute("""INSERT INTO operation_steps(operation_id,seq,name,status,request,started_at)
        VALUES('op_older',1,'send','failed','{}',?)""", (now,))
    journal.db.execute("ALTER TABLE operation_steps DROP COLUMN effects")  # the shape the previous release wrote
    version = journal.db.execute("PRAGMA user_version").fetchone()[0]
    journal.close()

    def shape():
        db = sqlite3.connect(path)
        try:
            return (db.execute("SELECT sql FROM sqlite_master WHERE name='operation_steps'").fetchone()[0],
                    [tuple(r) for r in db.execute("PRAGMA table_info(operation_steps)")],
                    db.execute("PRAGMA user_version").fetchone()[0],
                    [tuple(r) for r in db.execute("SELECT * FROM operation_steps")])
        finally:
            db.close()

    Journal(path).close()
    first = shape()
    assert [column[1] for column in first[1]][-1] == "effects"
    assert first[2] == version and first[3] == [("op_older", 1, "send", "failed", "{}", None, None, None, now, None, None)]
    Journal(path).close()
    assert shape() == first


@pytest.mark.parametrize("outcome", ["succeeded", "failed"])
async def test_recording_effects_adds_no_transaction(tmp_path, outcome):
    from bat_agent_connector import safety
    from bat_agent_connector.operations import StepFailed

    def handler(report):
        async def run(ctx):
            async def send():
                if report:
                    safety.report_effect("claude:client-resume")
                    safety.report_effect("claude:send-message")
                if outcome == "failed":
                    raise StepFailed("REFUSED", "refused before the frame")
                return {"accepted": True}
            await ctx.step("send", send)
            return {}
        return run

    counts = {}
    for report in (False, True):
        journal, ops = synthetic_service(tmp_path / f"{report}.db", handler(report))
        try:
            op, _ = ops.create(SYNTHETIC, action="fixture", idempotency_key="count")
            original, opened = journal.tx, []

            def counted(*args, _original=original, _opened=opened, **kwargs):
                _opened.append(journal.db.in_transaction)
                return _original(*args, **kwargs)

            journal.tx = counted
            await settle_operations(ops)
            assert ops.get(op["operation_id"])["status"] == outcome
            counts[report] = (opened.count(False), opened.count(True))
            assert (step_effects(ops, op["operation_id"])["send"] is not None) is report
        finally:
            journal.close()
    assert counts[True] == counts[False]


@pytest.fixture
async def profile_host(daemon, mock, tmp_path):
    from tests.test_host_profile_follow import mock_profile, write_profiles, write_tokens

    directory = tmp_path / "profiles"
    host = daemon.fleet.config.host("h1")
    host.token_ref = "bat-profile:build-box"
    host.bat_profiles_dir = str(directory)
    host.follow_profile = True
    write_tokens(directory, {"build-box": mock.token})

    def change(code=""):
        if code == "PROFILE_INDEX_UNAVAILABLE":
            (directory / "index.json").unlink()
            return
        profiles = {
            "": [mock_profile(mock)],
            "PROFILE_MISSING": [],
            "PROFILE_DRIFT": [mock_profile(mock, remoteFingerprint="CD" * 32)],
            "PROFILE_ROUTE_UNSUPPORTED": [mock_profile(mock, sshTarget="jump")],
        }
        write_profiles(directory, profiles[code])

    change()
    adopt(api.MANUAL)
    try:
        yield change
    finally:
        await daemon.fleet.close()


def assert_send_outcome(out, status, code):
    assert (out["status"], out["error_code"]) == (status, code)
    step, = out["steps"]
    assert (step["name"], step["status"], step["error"]["code"]) == ("send", status, code)


@pytest.mark.parametrize("code", ["PROFILE_DRIFT", "PROFILE_MISSING", "PROFILE_ROUTE_UNSUPPORTED",
                                  "PROFILE_INDEX_UNAVAILABLE"])
async def test_first_call_refused_by_profile(daemon, mock, profile_host, code):
    profile_host(code)
    out = await direct_send(daemon)
    assert_send_outcome(out, "failed", code)
    assert not mock.connections and not mock.frames
    profile_host()
    retry = await direct_send(daemon, key="after-repair")
    assert retry["status"] == "succeeded" and retry["operation_id"] != out["operation_id"]
    assert [frame["channel"] for frame in api.write_frames(mock)] == ["claude:send-message"]


async def test_profile_refusal_after_resume_keeps_the_completed_effect(daemon, mock, profile_host, monkeypatch):
    resume_first(mock)
    client = daemon.fleet.client("h1")
    invoke = client.invoke

    async def change_after_resume(channel, *args, **kwargs):
        result = await invoke(channel, *args, **kwargs)
        if channel == "claude:client-resume":
            profile_host("PROFILE_DRIFT")
            await client.close()
        return result

    monkeypatch.setattr(client, "invoke", change_after_resume)
    out = await direct_send(daemon)
    assert_send_outcome(out, "failed", "PROFILE_DRIFT")
    assert [frame["channel"] for frame in api.write_frames(mock)] == ["claude:client-resume"]
    assert step_effects(daemon.ops, out["operation_id"]) == {"send": ["claude:client-resume"]}


async def test_lost_send_then_profile_refusal_during_readback_is_uncertain(daemon, mock, profile_host, monkeypatch):
    dispatch = mock.dispatch

    async def drop_message(channel, params):
        if channel == "claude:send-message":
            profile_host("PROFILE_DRIFT")
            await mock.drop_all()
            return None
        return dispatch(channel, params)

    monkeypatch.setattr(mock, "dispatch", drop_message)
    out = await direct_send(daemon)
    assert_send_outcome(out, "uncertain", "UNCERTAIN")
    daemon.ops.db.execute("UPDATE operations SET next_run_at=0 WHERE operation_id=?", (out["operation_id"],))
    await settle_operations(daemon.ops)
    read_back = daemon.ops.get(out["operation_id"])
    assert read_back["attempts"] == 2
    assert read_back["status"] == read_back["steps"][0]["status"] == "uncertain"
    assert mock.connections == 1
    assert [frame["channel"] for frame in api.write_frames(mock)] == ["claude:send-message"]


@pytest.mark.parametrize("sent", [False, True])
async def test_profile_refusal_respects_only_this_steps_sent_fact(tmp_path, mock, profile_host, daemon, sent):
    async def run(ctx):
        async def send():
            ctx.set_refs(send_sent=sent, previous_sent=True)
            return await daemon.fleet.client("h1").invoke("app:get-version")

        return await ctx.step("send", send)

    profile_host("PROFILE_MISSING")
    journal, ops = synthetic_service(tmp_path / "profile.db", run)
    try:
        op, _ = ops.create(SYNTHETIC, action="fixture", idempotency_key="profile")
        await settle_operations(ops)
        out = ops.get(op["operation_id"])
        if sent:
            assert_send_outcome(out, "uncertain", "UNCERTAIN")
        else:
            assert_send_outcome(out, "failed", "PROFILE_MISSING")
        assert not mock.connections
    finally:
        journal.close()


async def test_lost_read_before_send_leaves_no_unknown_write(daemon, mock, profile_host, monkeypatch):
    from bat_agent_connector import service

    async def lose_baseline(client, *args):
        profile_host("PROFILE_DRIFT")
        await client.close()
        raise InvokeTimeout("baseline read timed out")

    monkeypatch.setattr(service, "_live_state", lose_baseline)
    out = await direct_send(daemon)
    assert_send_outcome(out, "failed", "PROFILE_DRIFT")
    assert mock.connections == 1 and not api.write_frames(mock)
