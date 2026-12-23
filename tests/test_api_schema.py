"""Requests on an initialized daemon must leave schema management to startup."""

from contextlib import contextmanager

from tests import test_api_v1 as api
from tests import test_managed_setup_preview as setup
from tests import test_pm_work_follow_up as work
from tests.conftest import adopt
from tests.operation_helpers import settle_operations

daemon = api.daemon
installed, served_setup = setup.installed, setup.served_setup
world, pm, ready, start_ready = work.world, work.pm, work.ready, work.start_ready


@contextmanager
def no_schema_changes(daemon):
    changes = []

    def trace(sql):
        if sql.split(maxsplit=1)[0].upper() in {"CREATE", "ALTER", "DROP"}:
            changes.append(sql.splitlines()[0])

    db = daemon.journal.db
    db.set_trace_callback(trace)
    try:
        yield
    finally:
        db.set_trace_callback(None)
    assert not changes, "\n".join(changes)


async def test_work_requests_use_installed_schema(start_ready, mock):
    w = start_ready
    d = w["d"]
    att = await work._start_managed_attempt(w, mock)
    with no_schema_changes(d):
        await work._refresh(w, mock, att, att["turn_marker"])
        assert work._stored_count(d.ops, att) == 1
    with no_schema_changes(d):
        status, page = await work._inputs(w, att)
        assert status == 200 and page["items"] == []
    with no_schema_changes(d):
        await work._queue(w, mock, att, "next instruction", "follow-up")


async def test_session_admission_uses_installed_schema(daemon):
    assert work.pm_work_follow_up.installed(daemon.ops.db)
    assert work.pm_attempt_results.installed(daemon.ops.db)
    adopt(api.MANUAL)
    with no_schema_changes(daemon):
        _, fresh = api.send_op(daemon)
        assert fresh
        await settle_operations(daemon.ops)


async def test_setup_preview_uses_installed_schema(installed, served_setup, mock):
    with no_schema_changes(installed[0]):
        await setup.reviewed(served_setup, setup.request_body(installed, mock))
