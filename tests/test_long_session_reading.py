"""Long paged sessions: every page is reachable and the reading index grows per page key."""
from __future__ import annotations

import pytest

from bat_agent_connector import lifecycle, session_reading, triage
from tests import test_api_v1 as api
from tests.operation_helpers import settle_operations

daemon = api.daemon
served = api.served
SID = "sess-claude-0001"
TARGET = {"host": "h1", "session_id": SID}
PAGE = "claude:remote-history"
ARCHIVE = "claude:load-archived"
BASE = 1_790_000_000_000
ROWS = 10_000
# The Dashboard's own query, except for the largest permitted window.
QUERY = "include_tools=true&max_chars=60000&max_message_chars=60000"


def rows(n, start=0, prefix="r"):
    return [{"id": f"{prefix}{i}", "timestamp": BASE + i, "role": "assistant", "content": f"reply {i}"}
            for i in range(start, start + n)]


def paged(mock, n=ROWS, archive=0):
    mock.paged_sessions.add(SID)
    mock.archives[SID] = rows(archive, prefix="old")
    mock.states[SID]["messages"] = live = rows(n)
    return live


class Reader:
    def __init__(self, served, mock):
        self.daemon, self.port = served
        self.mock = mock
        self.token = api.token(self.daemon, "reader", "observe")
        self.keys = 0

    async def read(self, offset=0, last_n=30):
        self.mock.invokes.clear()
        code, doc = await api.http(self.port, "GET", f"/api/v1/sessions/h1/{SID}/messages?"
                                   f"last_n={last_n}&offset={offset}&{QUERY}", tok=self.token)
        assert code == 200, doc
        return doc

    async def until_complete(self, limit=5):
        for _ in range(limit):
            doc = await self.read()
            channels = self.mock.channels()
            # Every read keeps today's bound: 25 older pages, 15 archive pages.
            assert channels.count(PAGE) <= 25 and channels.count(ARCHIVE) <= 15
            if doc["reading"]["complete"]:
                return doc
        raise AssertionError("the reading index did not reach the first row")

    async def operation(self, action, params, preconditions=None):
        self.keys += 1
        code, _ = await api.http(self.port, "POST", "/api/v1/operations", tok=self.token,
                                 headers={"Idempotency-Key": f"{action}-{self.keys}"},
                                 body={"action": action, "target": TARGET, "params": params,
                                       "preconditions": preconditions or {}})
        assert code in (200, 202)
        await settle_operations(self.daemon.ops)


def receipt(message):
    return {"message_id": message["id"], "revision": message["reading"]["revision"]}


async def test_load_earlier_reaches_the_first_row_of_a_long_session(served, mock):
    live = paged(mock)
    reader = Reader(served, mock)
    seen, offset = [], 0
    for _ in range(ROWS // 100 + 5):
        doc = await reader.read(offset, last_n=100)
        assert doc["messages"], f"empty page at offset {offset}"
        assert all(m.get("reading") for m in doc["messages"])
        seen[:0] = [m["id"] for m in doc["messages"]]
        if doc["next_offset"] is None:
            break
        assert doc["next_offset"] > offset
        offset = doc["next_offset"]
    assert doc["next_offset"] is None
    assert seen == [m["id"] for m in live]


async def test_index_grows_per_read_and_new_rows_need_no_history_page(served, mock):
    live = paged(mock, archive=5)
    reader = Reader(served, mock)
    doc = await reader.read()
    # The first read keeps today's cost: workspace, metadata, state and 24 older pages.
    assert len(mock.channels()) <= 27 and mock.channels().count(PAGE) == 24
    assert doc["reading"]["known_count"] == 3000 and not doc["reading"]["complete"]
    assert doc["reading"]["incomplete_reasons"] == ["archive_budget"]
    doc = await reader.until_complete()
    assert doc["reading"]["known_count"] == doc["reading"]["unread_count"] == ROWS + 5
    assert doc["reading"]["incomplete_reasons"] == []
    live.extend(rows(20, start=ROWS))
    doc = await reader.read()
    assert PAGE not in mock.channels() and ARCHIVE not in mock.channels()
    assert len(mock.channels()) == 3
    assert doc["reading"]["complete"] and doc["reading"]["known_count"] == ROWS + 25
    assert doc["messages"][-1]["id"] == f"r{ROWS + 19}"
    assert doc["messages"][-1]["reading"]["unread"]


async def test_more_new_rows_than_one_read_restart_the_span(served, mock):
    live = paged(mock)
    reader = Reader(served, mock)
    await reader.until_complete()
    live.extend(rows(3100, start=ROWS))
    doc = await reader.read()
    assert mock.channels().count(PAGE) == 24
    assert doc["reading"]["incomplete_reasons"] == ["archive_budget"]
    doc = await reader.until_complete(limit=6)
    assert doc["reading"]["known_count"] == doc["reading"]["unread_count"] == ROWS + 3100


async def test_unreadable_page_keeps_the_indexed_span(served, mock):
    paged(mock)
    reader = Reader(served, mock)
    await reader.until_complete()

    def unavailable(params):
        raise ValueError("Message unavailable")
    mock.handlers[PAGE] = unavailable
    doc = await reader.read(offset=5000)
    assert doc["reading"]["incomplete_reasons"] == ["archive_unconfirmed"]
    del mock.handlers[PAGE]
    doc = await reader.read()
    assert doc["reading"]["complete"] and doc["reading"]["known_count"] == ROWS
    assert PAGE not in mock.channels()


async def test_older_large_rows_reach_the_index_when_newer_ones_fill_the_detail_budget(served, mock):
    live = paged(mock, 220)
    # About six of these previews fit in the detail budget of one read.
    for i in range(100, 197, 8):
        live[i]["attachment"] = "a" * 600 * 1024
    reader = Reader(served, mock)
    spans = []
    for _ in range(3):
        doc = await reader.read()
        span = session_reading.stored_span(reader.daemon.journal, "h1", SID)
        spans.append((span["start"], span["end"]))
        if doc["reading"]["complete"]:
            break
    # Each read extends the indexed span past the previews next to it.
    assert spans == [(149, 220), (109, 220), (0, 220)]
    assert doc["reading"]["complete"] and doc["reading"]["known_count"] == 220


async def test_new_page_key_rescans_from_the_newest_row_and_keeps_receipts(served, mock):
    live = paged(mock)
    reader = Reader(served, mock)
    newest = (await reader.read())["messages"][-1]
    await reader.operation("session.read", {"messages": [receipt(newest)]})
    await reader.until_complete()
    # The host rebuilt its history: a new list is a new page key with the same messages.
    mock.states[SID]["messages"] = [*live, *rows(5, start=ROWS)]
    doc = await reader.read()
    assert mock.channels().count(PAGE) == 24
    assert not doc["reading"]["complete"] and doc["reading"]["incomplete_reasons"] == ["archive_budget"]
    shown = {m["id"]: m for m in doc["messages"]}
    assert not shown[newest["id"]]["reading"]["unread"]
    assert shown[f"r{ROWS + 4}"]["reading"]["unread"]
    doc = await reader.until_complete()
    assert doc["reading"]["known_count"] == ROWS + 5
    assert doc["reading"]["unread_count"] == ROWS + 4


async def test_position_older_than_3000_rows_is_restored(served, mock):
    paged(mock)
    reader = Reader(served, mock)
    await reader.until_complete()
    page = await reader.read(offset=8990)
    anchor = next(m for m in page["messages"] if m["id"] == "r1000")
    await reader.operation("session.position", {**receipt(anchor), "offset": -25}, {"expected_version": 0})
    doc = await reader.read()
    position = doc["reading"]["position"]
    assert position["message_id"] == "r1000" and position["page_offset"] == ROWS - 1 - 1000
    restored = await reader.read(offset=position["page_offset"])
    assert restored["messages"][-1]["id"] == "r1000"


@pytest.mark.parametrize("first", [0, 130])
async def test_first_prompt_of_a_long_session_needs_few_requests(mock, fleet_factory, first):
    live = paged(mock)
    live[first].update(role="user", content="original request")
    live[-5].update(role="user", content="later request")
    client = fleet_factory().client("h1")
    snap = await triage.session_snapshot(client, {"id": SID}, mock.metas[SID], tail=80)
    mock.invokes.clear()
    assert await lifecycle._first_user_prompt(client, SID, snap["messages"]) == "original request"
    # One legacy archive probe, then the oldest page(s) only.
    assert mock.channels().count(PAGE) == (1 if first < 120 else 2)
    assert len(mock.channels()) <= 3


async def test_index_offsets_stay_compatible_with_a_previous_release(served, mock):
    paged(mock)
    reader = Reader(served, mock)
    await reader.until_complete()
    db = served[0].journal.db
    offsets = dict(db.execute("SELECT message_id,page_offset FROM session_message_index"))
    assert offsets["r0"] == ROWS - 1 and offsets[f"r{ROWS - 1}"] == 0
    # A previous release writes these exact statements against the same journal.
    with served[0].journal.tx():
        db.execute("""INSERT INTO session_message_index VALUES(?,?,?,?,?,1)
            ON CONFLICT(host,session_id,message_id) DO UPDATE SET
            revision=excluded.revision,page_offset=excluded.page_offset,active=1""",
                   ("h1", SID, "r0", "0" * 64, ROWS - 1))
        db.execute("""INSERT INTO session_reading_status VALUES(?,?,?,?,?)
            ON CONFLICT(host,session_id) DO UPDATE SET complete=excluded.complete,
            observed_at=excluded.observed_at,generation=excluded.generation""", ("h1", SID, 0, 0.0, 10**6))


async def test_unpaged_host_reads_the_whole_session_as_before(served, mock):
    reader = Reader(served, mock)
    doc = await reader.read()
    assert mock.channels() == ["workspace:load", "claude:get-session-meta", "claude:get-session-state", ARCHIVE]
    assert doc["reading"]["complete"] and doc["reading"]["known_count"] == 60
    assert doc["next_offset"] == 30
    assert not session_reading.stored_span(served[0].journal, "h1", SID)
