"""#542: local storage that fails after an external call must not settle the operation as failed.

``failed/INTERNAL`` reads as "nothing happened", and a person who reads it may start the operation again.
Every case below makes one external call, then loses a journal write, and requires that the call is never
made a second time. The effects are synthetic; the journal and the operation service are the real ones.
"""

import json
import sqlite3

import pytest

from bat_agent_connector.api_auth import Principal
from bat_agent_connector.errors import ConnectionLost
from bat_agent_connector.operations import ActionDef, OperationError, OperationService, Uncertain
from bat_agent_connector.safety import report_effect
from bat_agent_connector.task_journal import Journal
from tests.operation_helpers import settle_operations

PRINCIPAL = Principal("fixture", frozenset({"operate"}))
REPLY = {"accepted": True, "external_ref": "remote-1"}


class Fixture:
    """One operation with one external step ``send``; the test chooses how each run of the callback behaves.

    ``handler(fixture, ctx)`` replaces the action's handler; it may call ``fixture.send(ctx)``.
    """

    def __init__(self, tmp_path, *, after_call=None, read_back=None, handler=None):
        self.path = tmp_path / "operations.db"
        self.calls = 0
        self.reads = 0
        self.after_call = after_call
        self.read_back = read_back
        self.handler = handler
        self.journal = None
        self.ops = None
        self.open()
        operation, _ = self.ops.create(PRINCIPAL, action="fixture", idempotency_key="original-intent")
        self.operation_id = operation["operation_id"]

    def open(self):
        """Open the journal as a new process would: nothing held in memory survives."""
        if self.journal is not None:
            self.journal.close()
        self.journal = Journal(self.path)
        self.ops = OperationService(self.journal, actions=[ActionDef("fixture", "operate", "test", self.run)])

    async def run(self, ctx):
        return await (self.handler(self, ctx) if self.handler else self.send(ctx))

    async def send(self, ctx):
        async def call():
            self.calls += 1
            if self.after_call:
                self.after_call(ctx)
            return dict(REPLY)

        async def reconcile(_request):
            self.reads += 1
            return self.read_back

        return await ctx.step("send", call, request={"message": "once"}, reconcile=reconcile)

    def fail(self, monkeypatch, method, error, *, times=None, while_down=None, step=None):
        """Make one journal writer of the service raise: ``times`` calls, or for as long as ``while_down()``.

        ``step`` limits the failure to the writes of one step.
        """
        original = getattr(self.ops, method)
        remaining = [times or 0]

        def writer(operation_id, name, *args, **kwargs):
            if step in (None, name) and (while_down() if while_down else remaining[0] > 0):
                remaining[0] -= 1
                raise error("synthetic storage failure")
            return original(operation_id, name, *args, **kwargs)

        monkeypatch.setattr(self.ops, method, writer)

    async def settle(self, *, due=False):
        if due:
            self.ops.db.execute("UPDATE operations SET next_run_at=0 WHERE operation_id=?", (self.operation_id,))
        await settle_operations(self.ops)
        return self.ops.get(self.operation_id)

    def step(self):
        return self.ops.db.execute("SELECT status,response FROM operation_steps WHERE operation_id=? AND name='send'",
                                   (self.operation_id,)).fetchone()


@pytest.fixture
def fixture(tmp_path):
    made = []

    def make(**kwargs):
        made.append(Fixture(tmp_path, **kwargs))
        return made[-1]

    yield make
    for item in made:
        item.journal.close()


@pytest.mark.parametrize("error", [sqlite3.OperationalError, OSError, ValueError])
async def test_lost_receipt_keeps_the_reply_and_only_the_receipt_is_written_again(fixture, monkeypatch, error):
    f = fixture()
    f.fail(monkeypatch, "_step_done", error, times=1)

    first = await f.settle()

    assert (first["status"], first["error_code"], first["uncertain_tries"]) == ("uncertain", "UNCERTAIN", 1)
    assert "'send'" in first["status_reason"] and error.__name__ in first["status_reason"]
    assert first["result"] is None and f.step()["status"] == "started"
    assert (f.calls, f.reads) == (1, 0)

    second = await f.settle(due=True)

    assert second["status"] == "succeeded" and second["result"] == REPLY
    # The reply came from the original call: nothing was read back, so the receipt is not marked reconciled.
    assert (f.calls, f.reads) == (1, 0)
    assert f.step()["status"] == "succeeded" and "reconciled" not in f.step()["response"]


@pytest.mark.parametrize("read_back,status", [(REPLY, "succeeded"), (None, "uncertain")])
async def test_after_a_restart_the_lost_receipt_is_settled_by_reading_back(fixture, monkeypatch, read_back, status):
    f = fixture(read_back=read_back)
    f.fail(monkeypatch, "_step_done", sqlite3.OperationalError, times=1)
    assert (await f.settle())["status"] == "uncertain"

    f.open()
    after = await f.settle(due=True)

    assert after["status"] == status and (f.calls, f.reads) == (1, 1)
    assert f.step()["status"] == ("succeeded" if read_back else "uncertain")
    if read_back:
        assert after["result"] == {**REPLY}


async def test_storage_that_stays_unavailable_never_repeats_the_call_and_settles_when_it_returns(fixture, monkeypatch):
    down = []
    f = fixture(after_call=lambda _ctx: down.append(True))
    for method in ("_step_done", "_step_status", "_transition"):
        f.fail(monkeypatch, method, sqlite3.OperationalError, while_down=lambda: bool(down))

    for _ in range(3):
        with pytest.raises(sqlite3.OperationalError):
            await f.ops._execute(f.operation_id)
        row = f.ops.db.execute("SELECT status FROM operations WHERE operation_id=?", (f.operation_id,)).fetchone()
        # Nothing could be recorded: the row is the one the operation loop picks up again, never a failure.
        assert row["status"] == "running" and f.step()["status"] == "started"
        assert (f.calls, f.reads) == (1, 0)

    down.clear()
    after = await f.settle()

    assert after["status"] == "succeeded" and after["result"] == REPLY
    assert (f.calls, f.reads) == (1, 0)


async def test_receipt_that_is_never_written_asks_for_attention_and_resume_writes_it(fixture, monkeypatch):
    broken = [True]
    f = fixture()
    f.fail(monkeypatch, "_step_done", sqlite3.OperationalError, while_down=lambda: broken[0])

    seen = [await f.settle()]
    while seen[-1]["status"] == "uncertain":
        seen.append(await f.settle(due=True))

    assert {op["status"] for op in seen[:-1]} == {"uncertain"}
    assert (seen[-1]["status"], seen[-1]["error_code"]) == ("needs_attention", "UNCERTAIN_UNRESOLVED")
    assert f.calls == 1 and f.step()["status"] == "started"

    broken[0] = False
    f.ops.resume(PRINCIPAL, f.operation_id)
    after = await f.settle()

    assert after["status"] == "succeeded" and after["result"] == REPLY
    assert (f.calls, f.reads) == (1, 0)


def _storage_error(_ctx):
    raise sqlite3.OperationalError("synthetic disk I/O error")


def _refused_journal_write(ctx):
    with ctx.service.journal.tx():
        ctx.service.db.execute("UPDATE operations SET updated_at=updated_at WHERE operation_id=?", (ctx.operation_id,))
        raise ValueError("synthetic refusal inside the write")


@pytest.mark.parametrize("after_call", [_storage_error, _refused_journal_write])
async def test_journal_write_that_fails_inside_the_callback_leaves_the_step_unproven(fixture, after_call):
    f = fixture(after_call=after_call, read_back=REPLY)

    first = await f.settle()

    assert (first["status"], first["error_code"]) == ("uncertain", "UNCERTAIN")
    assert f.step()["status"] == "uncertain" and (f.calls, f.reads) == (1, 0)

    f.after_call = None
    second = await f.settle(due=True)

    assert second["status"] == "succeeded" and (f.calls, f.reads) == (1, 1)


async def test_unexpected_error_without_a_journal_write_stays_a_definitive_failure(fixture):
    def refuse(_ctx):
        raise ValueError("synthetic validation error")

    f = fixture(after_call=refuse, read_back=REPLY)

    done = await f.settle()

    assert (done["status"], done["error_code"]) == ("failed", "INTERNAL")
    assert f.step()["status"] == "failed" and (f.calls, f.reads) == (1, 0)


async def test_unrecorded_uncertain_mark_does_not_settle_the_operation_as_failed(fixture, monkeypatch):
    def lose_reply(_ctx):
        raise ConnectionLost("synthetic lost reply")

    f = fixture(after_call=lose_reply, read_back=REPLY)
    f.fail(monkeypatch, "_step_status", sqlite3.OperationalError, times=1)

    first = await f.settle()

    assert (first["status"], first["error_code"]) == ("uncertain", "UNCERTAIN")
    assert f.step()["status"] == "started" and (f.calls, f.reads) == (1, 0)

    second = await f.settle(due=True)

    assert second["status"] == "succeeded" and (f.calls, f.reads) == (1, 1)


async def test_lost_receipt_of_an_enclosing_step_is_not_hidden_by_the_step_it_contains(fixture, monkeypatch):
    lookups = []

    async def handler(f, ctx):
        async def lookup():
            lookups.append(True)
            return {"found": True}

        async def send():
            f.calls += 1
            await ctx.step("lookup", lookup)
            return dict(REPLY)

        return await ctx.step("send", send)

    f = fixture(handler=handler)
    f.fail(monkeypatch, "_step_done", sqlite3.OperationalError, times=1, step="send")

    first = await f.settle()

    assert (first["status"], first["error_code"]) == ("uncertain", "UNCERTAIN")
    assert "'send'" in first["status_reason"] and f.step()["status"] == "started"

    second = await f.settle(due=True)

    assert second["status"] == "succeeded" and second["result"] == REPLY
    assert (f.calls, len(lookups)) == (1, 1)


@pytest.mark.parametrize("settled_as_uncertain", [False, True])
async def test_lost_receipt_keeps_reply_and_effects_also_when_the_handler_raises_uncertain(
        fixture, monkeypatch, settled_as_uncertain):
    async def handler(f, ctx):
        try:
            await f.send(ctx)
        except sqlite3.Error:
            if settled_as_uncertain:
                raise Uncertain("send", "the action states its own reason") from None
            raise
        raise OperationError("FIXTURE_LATER", "a later check refuses", 409)

    f = fixture(handler=handler, after_call=lambda _ctx: report_effect("fixture:write"))
    f.fail(monkeypatch, "_step_done", sqlite3.OperationalError, times=1)

    first = await f.settle()

    assert first["status"] == "uncertain" and f.step()["status"] == "started"
    if settled_as_uncertain:
        # The handler settled the error itself, so its read-back still decides: unproven stays uncertain.
        assert "the action states its own reason" in first["status_reason"]
        assert (await f.settle(due=True))["status"] == "uncertain" and (f.calls, f.reads) == (1, 1)
        f.read_back = {**REPLY, "seen": "by the read-back"}

    done = await f.settle(due=True)

    # Either way the receipt is written from the original reply, with the effect the call completed.
    assert (done["status"], done["error_code"]) == ("failed", "FIXTURE_LATER")
    assert done["completed_effects"] == [{"step": "send", "effects": ["fixture:write"]}]
    assert json.loads(f.step()["response"]) == REPLY
    assert (f.calls, f.reads) == (1, 2 if settled_as_uncertain else 0) and f.ops._unrecorded == {}


async def test_kept_reply_is_dropped_when_the_operation_ends_without_it(fixture, monkeypatch):
    f = fixture()
    f.fail(monkeypatch, "_step_done", sqlite3.OperationalError, times=1)
    assert (await f.settle())["status"] == "uncertain"
    assert list(f.ops._unrecorded) == [(f.operation_id, "send")]

    f.ops._transition(f.operation_id, "running")
    f.ops._transition(f.operation_id, "failed", error_code="FIXTURE", reason="ended by the test")

    assert f.ops._unrecorded == {}
