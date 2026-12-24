import asyncio
import sqlite3
from types import SimpleNamespace

import pytest

from bat_agent_connector import api_auth, task_daemon
from bat_agent_connector.browser_sessions import BrowserSessions
from bat_agent_connector.config import Config, parse_config
from bat_agent_connector.task_daemon import TaskDaemon
from tests.test_api_v1 import http, token


@pytest.fixture
def mock_daemon(tmp_path):
    config_data = {"hosts": {"test": {"url": "wss://test", "fingerprint": "a" * 64, "token_ref": "ref"}}}
    config = parse_config(config_data)
    daemon = TaskDaemon(config, db_path=tmp_path / "test.db")

    class FakeJournal:
        def __init__(self):
            self.task = {"task_id": "test_task", "engine": "goose", "session_id": "sid_1", "host": "h1"}

        def get(self, task_id):
            return self.task

    daemon.journal = FakeJournal()

    class FakeAdapter:
        async def read(self, task, session_id, marker):
            return {"method": "task_read"}

    daemon.adapter = FakeAdapter()
    return daemon


@pytest.mark.asyncio
async def test_task_daemon_call_bound(mock_daemon):
    res = await mock_daemon._call_bound("task_read", {"task_id": "test_task", "marker": None})
    assert res["method"] == "task_read"

    try:
        await mock_daemon._call_bound("unrecognized", {"task_id": "test_task"})
        assert False, "Should raise ValueError for unknown method"
    except ValueError as e:
        assert "unknown task method" in str(e)


@pytest.mark.asyncio
async def test_task_daemon_worker(mock_daemon, monkeypatch):

    # We want to test _worker but it's an infinite loop
    # We will raise StopLoop inside asyncio.sleep
    class StopLoop(Exception):
        pass

    async def mock_sleep(*args, **kwargs):
        raise StopLoop()

    monkeypatch.setattr(asyncio, "sleep", mock_sleep)

    # Needs a realish journal object
    class FakeDB:
        def execute(self, *args, **kwargs):
            pass

    class FakeJournal:
        def __init__(self):
            self.task_ids = ["task_1", "task_2"]
            self.db = FakeDB()

        def queue(self):
            return self.task_ids

        def processable(self):
            return self.task_ids

        def list_active(self):
            return [{"task_id": "task_1"}, {"task_id": "task_2"}]

        def list_cleanup_pending(self):
            return []

        # Add methods needed by owner_valid
        def owner_valid(self):
            return True

        def get(self, tid):
            return {"task_id": tid, "state": "queued"}

    mock_daemon.journal = FakeJournal()

    # mock _tick_task
    tick_calls = []

    async def mock_tick(tid):
        tick_calls.append(tid)

    mock_daemon._tick_task = mock_tick

    # mock ops processing
    mock_daemon.ops = type(
        "FakeOps",
        (),
        {
            "retry_stalled": lambda *args: None,
            "dispatch": lambda *args: None,
            "journal": type("OpsJournal", (), {"owner_valid": lambda *args: True})(),
        },
    )()

    # We expect _worker to catch StopLoop
    try:
        await mock_daemon._worker()
    except StopLoop:
        pass

    # Restore sleep to allow task switching
    if hasattr(asyncio, "sleep"):
        monkeypatch.undo()

    # Wait for the mocked tasks to complete
    await asyncio.sleep(0)

    # Check that it called _tick_task for both tasks
    assert len(tick_calls) == 2
    assert set(tick_calls) == {"task_1", "task_2"}


async def within(awaitable, what):
    try:
        return await asyncio.wait_for(awaitable, 30)
    except asyncio.TimeoutError as exc:
        raise AssertionError(f"timed out waiting for {what}") from exc


async def next_pause(pauses, loop, what):
    """The loop's next pause, or a failure naming why the loop ended instead."""
    getter = asyncio.ensure_future(pauses.get())
    done, _ = await asyncio.wait({getter, loop}, timeout=30, return_when=asyncio.FIRST_COMPLETED)
    if getter in done:
        return getter.result()
    getter.cancel()
    if loop.done():
        raise AssertionError(f"loop ended before {what}: {type(loop.exception()).__name__}")
    raise AssertionError(f"timed out waiting for {what}")


def paused_sleep(monkeypatch, module):
    """Replace only this module's sleep: each pause is reported and waits for the test."""
    pauses, proceed = asyncio.Queue(), asyncio.Queue()

    async def pause(seconds):
        pauses.put_nowait(seconds)
        await proceed.get()

    monkeypatch.setattr(module, "asyncio", SimpleNamespace(
        **{name: getattr(asyncio, name) for name in dir(asyncio) if name != "sleep"}, sleep=pause))
    return pauses, proceed


@pytest.fixture
async def managed(tmp_path):
    d = TaskDaemon(Config(hosts={}), tmp_path / "state" / "tasks.db")
    bearer = token(d, "desktop-test", *api_auth.SCOPES)
    d.managed_installation = {"installation_id": "test", "actor": "desktop-test", "runtime_version": "test"}
    d.api.browser_sessions = BrowserSessions(d, tmp_path, "test")
    d.managed_stop = asyncio.Event()
    server = await asyncio.start_server(d._handle, "127.0.0.1", 0)
    try:
        yield d, bearer, server.sockets[0].getsockname()[1]
    finally:
        server.close()
        await server.wait_closed()
        await d.fleet.close()
        await d.inventory.close()
        d.journal.close()
        d.release_owner()


async def test_managed_stop_waits_only_for_running_task_ticks(managed, monkeypatch):
    d, bearer, port = managed
    pauses, _ = paused_sleep(monkeypatch, task_daemon)
    task = d.journal.submit(project="p", host="h1", workspace="w", original_words="finish",
                            idempotency_key="managed-stop-finish")
    terminal, release = asyncio.Event(), asyncio.Event()

    async def tick(task_id):
        d.journal.change(task_id, "failed", fields={"result": "FixtureFinished"})
        terminal.set()
        await release.wait()

    monkeypatch.setattr(d.coordinator, "tick", tick)
    worker = asyncio.create_task(d._worker())
    try:
        await next_pause(pauses, worker, "the first worker pause")
        await within(terminal.wait(), "the task tick to record its terminal state")
        running = d._active_ticks[task["task_id"]]
        status, body = await http(port, "POST", "/api/v1/managed/stop", tok=bearer, body={})
        assert status == 409 and body["error"] == {"code": "SERVICE_BUSY", "message": "current work is still running"}
        assert not d.managed_stop.is_set()
        release.set()
        await within(asyncio.gather(running, return_exceptions=True), "the released task tick")
        status, body = await http(port, "POST", "/api/v1/managed/stop", tok=bearer, body={})
        assert status == 200 and body == {"protocol": 1, "stopped": True}
        assert d.journal.get(task["task_id"])["state"] == "failed"
    finally:
        release.set()
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)


async def test_escaped_tick_failure_is_logged_once_and_leaves_active_ticks(managed, monkeypatch, caplog):
    d, _, _ = managed
    pauses, _ = paused_sleep(monkeypatch, task_daemon)
    task = d.journal.submit(project="p", host="h1", workspace="w", original_words="escape",
                            idempotency_key="escaped-tick")
    fail = asyncio.Event()

    async def tick(_task_id):
        await fail.wait()
        raise RuntimeError("private tick detail")

    monkeypatch.setattr(d, "_tick_task", tick)
    worker = asyncio.create_task(d._worker())
    try:
        await next_pause(pauses, worker, "the first worker pause")
        running = d._active_ticks[task["task_id"]]
        fail.set()
        await within(asyncio.gather(running, return_exceptions=True), "the failing task tick")
        assert task["task_id"] not in d._active_ticks
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)
    records = [r for r in caplog.records if "RuntimeError" in r.getMessage()]
    assert len(records) == 1 and task["task_id"][:8] in records[0].getMessage()
    assert "private tick detail" not in caplog.text


async def test_worker_survives_one_failed_pass(managed, monkeypatch, caplog):
    d, _, _ = managed
    pauses, proceed = paused_sleep(monkeypatch, task_daemon)
    task = d.journal.submit(project="p", host="h1", workspace="w", original_words="keep going",
                            idempotency_key="worker-pass-failure")
    listed, failures = d.journal.list_active, []

    def list_active():
        if not failures:
            failures.append(True)
            raise sqlite3.OperationalError("database is locked: private journal detail")
        return listed()

    monkeypatch.setattr(d.journal, "list_active", list_active)
    ticks = asyncio.Queue()

    async def tick(task_id):
        ticks.put_nowait(task_id)

    monkeypatch.setattr(d, "_tick_task", tick)
    worker = asyncio.create_task(d._worker())
    try:
        assert await next_pause(pauses, worker, "the pause after the failed pass") == 2
        assert failures and ticks.empty()
        assert "OperationalError" in caplog.text
        proceed.put_nowait(None)
        assert await next_pause(pauses, worker, "the pause after the next pass") == 2
        assert await within(ticks.get(), "the queued task's tick") == task["task_id"]
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)
    assert worker.cancelled()
    assert "private journal detail" not in caplog.text
