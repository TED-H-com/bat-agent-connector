"""Live history coverage across host, archive and detail boundaries."""

import asyncio
import json

import pytest

from bat_agent_connector import (
    channels,
    lifecycle,
    live_history,
    relay,
    service,
    session_reading,
    summarize,
    task_core,
    triage,
)
from bat_agent_connector.errors import BatError, ChannelNotAllowed
from bat_agent_connector.task_bat import BatTaskAdapter
from tests.test_session_reading import READER

SID = "sess-claude-0001"
STATE = "claude:get-session-state"
PAGE = "claude:remote-history"
ARCHIVE = "claude:load-archived"
BASE = 1_790_000_000_000
MARKER = "batc-test"
PLAN = '```bat-fanout\n[{"title":"part","prompt":"build"}]\n```'
VERDICT = '{"verdict":"pass","candidate_commit":"abc","tree_hash":"def","findings":[]}'


def unwindowed(index):
    return {k: v for k, v in index.items() if k != "window"}


def rows(n):
    return [{"id": f"r{i}", "timestamp": BASE + i, "role": "assistant", "content": f"reply {i}"}
            for i in range(n)]


def paged(mock, n=251):
    mock.paged_sessions.add(SID)
    mock.archives[SID] = []
    mock.states[SID]["messages"] = messages = rows(n)
    return messages


def large(text):
    return dict(rows(1)[0], content=text, attachment="x" * 530000)


def read(fleet, **params):
    return service.session_read(fleet, "h1", SID, **params)


def test_history_is_read_only_and_no_other_history_channel_is_opened():
    assert channels.check_allowed("agent:remote-history", allow_writes=False) == PAGE
    assert PAGE in channels.READ_CHANNELS and not channels.is_write(PAGE)
    with pytest.raises(ChannelNotAllowed):
        channels.check_allowed("claude:history", allow_writes=True, allow_orchestrate=True)


@pytest.mark.parametrize("index", [False, True])
async def test_small_history_matches_legacy_bytes(mock, fleet_factory, index):
    fleet = fleet_factory()
    args = dict(last_n=4, offset=1, index_reading=index, include_tools=True, turn_slice=True)
    old = await read(fleet, **args)
    mock.paged_sessions.add(SID)
    new = await read(fleet, **args)
    assert json.dumps(old) == json.dumps(new)
    assert PAGE not in mock.channels()
    assert all(frame["params"] == {"sessionId": SID} for frame in mock.invokes if frame["channel"] == STATE)


@pytest.mark.parametrize("index", [False, True])
async def test_walk_host_then_archive_without_gaps(mock, fleet_factory, index):
    fleet = fleet_factory()
    live = paged(mock, 300)
    live[83] = {"id": "tool", "toolName": "Read", "input": {}}
    mock.archives[SID] = [{"id": "older", "content": "archived"}, live[0]]
    expected = ["older"] + [m["id"] for m in live if "toolName" not in m]
    seen, offset = [], 0
    for _ in range(10):
        page = await read(fleet, last_n=60, offset=offset, index_reading=index)
        seen[:0] = [m["id"] for m in page["messages"]]
        if page["next_offset"] is None:
            break
        assert page["next_offset"] > offset
        offset = page["next_offset"]
    assert seen == expected
    assert mock.channels().index(PAGE) < mock.channels().index(ARCHIVE)


async def test_exact_boundary_does_not_hide_archive(mock, fleet_factory):
    paged(mock, 200)
    mock.archives[SID] = [{"id": "older", "content": "archived"}]
    page = await read(fleet_factory(), last_n=100, offset=100)
    assert page["next_offset"] == 200


@pytest.mark.parametrize("by_id", [False, True])
async def test_full_turn_and_cursor_past_tail(mock, fleet_factory, by_id):
    live = paged(mock)
    live[1].update(id=MARKER, role="user")
    result = await read(fleet_factory(), after=MARKER if by_id else BASE + 1, turn_slice=True)
    assert result["turn_done"]
    assert result["turn_attribution"] == ("correlated" if by_id else "timestamp_cursor")
    assert result["_turn_slice"]["complete"]
    assert [item["id"] for item in result["_turn_slice"]["items"]] == [m["id"] for m in live[2:]]
    assert ARCHIVE not in mock.channels()


async def test_wait_sees_earlier_echo(mock, fleet_factory):
    paged(mock)[0].update(id=MARKER, role="user")
    result = await service.session_wait(fleet_factory(), "h1", SID, after=MARKER, timeout_s=1)
    assert result["turn_done"] and result["turn_attribution"] == "correlated"


async def test_echo_readback_sees_original_prompt(mock, fleet_factory):
    live = paged(mock)
    live[0] = dict(large("request"), role="user", id=MARKER)
    client = fleet_factory().client("h1")
    state = await service._live_state(client, SID, "claude", mock.metas[SID], MARKER)
    assert state["messages"][0] == live[0]
    marker = await service._find_turn_marker(client, SID, "claude", MARKER, BASE - 1, tries=1)
    assert marker["marker_source"] == "sent_message"
    assert not any(channels.is_write(ch) for ch in mock.channels())


async def test_budget_and_deep_offset(mock, fleet_factory):
    live = paged(mock, 5000)
    live[0].update(role="user", id=MARKER)
    mock.archives[SID] = [{"id": "past", "content": "old"}]
    fleet = fleet_factory()
    page = await read(fleet, index_reading=True, turn_slice=True)
    index = page["_reading_index"]
    assert not index["complete"] and index["incomplete_reasons"] == ["archive_budget"]
    assert len(index["messages"]) <= 3000 and not page["_turn_slice"]["complete"]
    assert 0 < mock.channels().count(PAGE) <= 25
    assert ARCHIVE not in mock.channels()
    page = await read(fleet, offset=2999)
    assert [m["id"] for m in page["messages"]][:1] == ["r1981"] or len(page["messages"]) == 1
    assert page["messages"][-1]["id"] == "r2000"
    next_page = await read(fleet, offset=page["next_offset"])
    assert next_page["messages"][-1]["id"] == f'r{4999 - page["next_offset"]}'
    last = await read(fleet, offset=4999)
    assert [m["id"] for m in last["messages"]] == ["past", MARKER]
    assert last["next_offset"] is None
    # An index read displays the same deep window; the index collects its own rows.
    indexed = await read(fleet, offset=4999, index_reading=True)
    assert [m["id"] for m in indexed["messages"]] == ["past", MARKER] and "history_issue" not in indexed
    assert [m["id"] for m in indexed["_reading_index"]["window"]] == [MARKER, "past"]
    assert unwindowed(indexed["_reading_index"]) == unwindowed(index)


@pytest.mark.parametrize("bad", [
    {"before": True}, {"before": -1}, {"total": 5}, {"total": 251.0}, {"key": ""}, {"key": 1}, None,
])
async def test_bad_marker_never_confirms_history(mock, fleet_factory, bad):
    paged(mock)
    state = mock.history({"sessionId": SID}, state=True)
    first = state["messages"][0]
    first["remotePage"] = dict(first["remotePage"], **bad) if bad else None
    mock.handlers[STATE] = lambda p: state
    page = await read(fleet_factory(), index_reading=True, turn_slice=True)
    assert page["_reading_index"]["incomplete_reasons"] == ["archive_unconfirmed"]
    assert page["next_offset"] is not None and not page["_turn_slice"]["complete"]
    assert PAGE not in mock.channels() and ARCHIVE not in mock.channels()


@pytest.mark.parametrize("fault", ["start", "end", "hasMore", "count", "duplicate", "overlap", "missing"])
async def test_bad_page_never_deactivates_unseen_rows(mock, fleet_factory, controller_context, fault):
    live = paged(mock)
    journal = controller_context[0]
    old = session_reading.index_messages(live, complete=True)
    session_reading.observe(journal, READER, {"host": "h1", "session_id": SID,
                                             "messages": [], "_reading_index": old})

    def broken(params):
        page = mock.history(params)
        if fault == "count":
            page["messages"].pop()
        elif fault in ("duplicate", "overlap"):
            page["messages"][0]["id"] = "r250" if fault == "overlap" else page["messages"][1]["id"]
        elif fault == "missing":
            raise ValueError("Earlier history unavailable. Reopen the original transcript.")
        else:
            page[fault] = 0
        return page

    mock.handlers[PAGE] = broken
    page = await read(fleet_factory(), index_reading=True)
    reading = session_reading.observe(journal, READER, page)["reading"]
    assert reading["known_count"] == len(live)
    assert not reading["complete"] and reading["incomplete_reasons"] == ["archive_unconfirmed"]
    assert ARCHIVE not in mock.channels()


@pytest.mark.parametrize("twice", [False, True])
async def test_stale_version_restarts_only_once(mock, fleet_factory, twice):
    paged(mock)

    def change(params):
        if twice or mock.channels().count(PAGE) == 1:
            paged(mock, 185)[-1]["id"] = "replacement"
        return mock.history(params)

    mock.handlers[PAGE] = change
    page = await read(fleet_factory(), index_reading=True)
    assert mock.channels().count(STATE) == 2
    assert page["messages"][-1]["id"] == "replacement"
    assert page["_reading_index"]["complete"] is not twice
    if twice:
        assert mock.channels().count(PAGE) == 2
        assert page["_reading_index"]["incomplete_reasons"] == ["archive_unconfirmed"]
        assert page["next_offset"] is not None
    else:
        assert len(page["_reading_index"]["messages"]) == 185


async def test_reply_detail_restores_structured_verdict_and_tool(mock, fleet_factory):
    live = paged(mock, 2)
    live[0] = {"id": "tool", "toolName": "Read", "input": {}, "result": "a" * 9500}
    live[1] = large("試💡" * 2400 + VERDICT)
    result = await read(fleet_factory(), include_tools=True, max_chars=40000, max_message_chars=20000)
    assert result["messages"][-1]["text"] == live[1]["content"]
    assert result["messages"][0]["text"].endswith(live[0]["result"])
    details = [f["params"] for f in mock.invokes if f["channel"] == PAGE]
    assert details[0]["before"] == 2 and details[0]["detail"] == 0
    assert details[1]["detail"] in range(65533, 65537)


@pytest.mark.parametrize("fault", ["unavailable", "invalid", "id", "offset", "oversize", "stale", "index"])
async def test_failed_detail_is_visibly_clipped_and_not_indexed(mock, fleet_factory, fault):
    live = paged(mock, 1)
    live[0] = large(VERDICT + "\nBAT-STATUS: MILESTONE\n" + "x" * 5000)
    if fault == "unavailable":
        mock.unavailable_rows.add((SID, 0))
    elif fault == "oversize":
        live[0]["attachment"] *= 5
    elif fault == "stale":
        def replaced(params):
            raise ValueError("History changed. Reload the session.")
        mock.handlers[PAGE] = replaced
    elif fault == "index":
        state = mock.history({"sessionId": SID}, state=True)
        state["messages"][0]["remoteDetail"]["index"] = False
        mock.handlers[STATE] = lambda p: state
    else:
        text = "{" if fault == "invalid" else json.dumps({"id": "other", "content": VERDICT})
        mock.handlers[PAGE] = lambda p: {"text": text, "done": True, "next": 0 if fault == "offset" else len(text)}
    result = await read(fleet_factory(), max_message_chars=10000, index_reading=True, turn_slice=True)
    assert summarize.CLIPPED.search(result["messages"][-1]["text"])
    assert task_core.classify_read(dict(result, turn_done=True)) == "continue"
    assert not result["_turn_slice"]["complete"]
    assert not result["_reading_index"]["complete"] and not result["_reading_index"]["messages"]
    assert mock.channels().count(STATE) == (2 if fault == "stale" else 1)


async def test_snapshot_and_first_prompt_across_windows(mock, fleet_factory):
    live = paged(mock)
    live[0].update(role="user", content="original")
    live[-3].update(role="user", content="subsequent")
    live[-1] = dict(large("a" * 5000 + "\nBAT-STATUS: NEED-HUMAN decide"), id="last")
    c = fleet_factory().client("h1")
    snap = await triage.session_snapshot(c, {"id": SID}, mock.metas[SID], tail=40)
    assert triage.classify_messages(snap["messages"])["state"] == "waiting_question"
    assert await lifecycle._first_user_prompt(c, SID, snap["messages"]) == "original"
    # The first prompt is read from the oldest page; a row it cannot read there refuses an answer.
    mock.unavailable_rows.add((SID, 60))
    assert await lifecycle._first_user_prompt(c, SID, snap["messages"]) is None


async def test_byte_bound_does_not_hide_tail(mock, fleet_factory):
    live = paged(mock, 8)
    for row in live:
        row["attachment"] = "a" * 380000
    snap = await triage.session_snapshot(fleet_factory().client("h1"), {"id": SID}, mock.metas[SID], tail=5)
    assert [m["id"] for m in snap["messages"]] == [m["id"] for m in live[-5:]]


async def test_quota_and_plan_use_reconstructed_reply(mock, fleet_factory):
    live = paged(mock, 1)
    fleet = fleet_factory()
    live[0] = large("a" * 5000 + "\n" + PLAN)
    result = await lifecycle.fanout_from_plan(fleet, "h1", SID, dry_run=True)
    assert result["plan"][0]["prompt"] == "build"
    live[0] = large("quota exhausted")
    assert await lifecycle._quota_stopped(fleet, "h1", SID)


async def test_preview_cannot_supply_plan_status_or_quota(mock, fleet_factory):
    live = paged(mock, 1)
    fleet = fleet_factory()
    mock.unavailable_rows.add((SID, 0))
    live[0] = large(PLAN + "\n" + "a" * 3500 + "\nBAT-STATUS: MILESTONE\nquota exhausted")
    with pytest.raises(BatError):
        await lifecycle.fanout_from_plan(fleet, "h1", SID, dry_run=True)
    snap = await triage.session_snapshot(fleet.client("h1"), {"id": SID}, mock.metas[SID])
    cls = triage.classify_messages(snap["messages"])
    assert cls["source"] != "marker" and cls["state"] != "quota_exhausted"
    assert not await lifecycle._quota_stopped(fleet, "h1", SID)


async def test_fallback_reaches_beginning_or_refuses_gap(mock, fleet_factory):
    paged(mock)
    adapter = BatTaskAdapter(fleet_factory())
    history = await adapter._history_for_fallback({"host": "h1"}, SID)
    assert history.splitlines() == [f"assistant: reply {i}" for i in range(251)]
    mock.unavailable_rows.add((SID, 130))
    with pytest.raises(RuntimeError, match="incomplete"):
        await adapter._history_for_fallback({"host": "h1"}, SID)


async def test_only_requested_replies_consume_detail_budget(mock, fleet_factory):
    live = paged(mock, 4)
    for m in live:
        m.update(attachment="a" * 530000)
    page = await read(fleet_factory(), last_n=1)
    assert page["messages"][0]["text"] == "reply 3"
    assert {f["params"]["before"] for f in mock.invokes if f["channel"] == PAGE} == {4}


async def test_archive_continues_beyond_scan_budget(mock, fleet_factory):
    paged(mock, 150)
    mock.archives[SID] = [dict(m, id="old" + m["id"]) for m in rows(3100)]
    fleet = fleet_factory()
    page = await read(fleet, offset=3149, last_n=4)
    assert [m["id"] for m in page["messages"]] == ["oldr97", "oldr98", "oldr99", "oldr100"]
    indexed = await read(fleet, offset=3149, last_n=4, index_reading=True)
    assert [m["id"] for m in indexed["messages"]] == ["oldr97", "oldr98", "oldr99", "oldr100"]
    assert not indexed["_reading_index"]["complete"]
    assert indexed["_reading_index"]["incomplete_reasons"] == ["archive_budget"]


async def test_cursor_does_not_repeat_after_last_reply(mock, fleet_factory):
    live = paged(mock)
    live[-2].update(role="user", id=MARKER)
    fleet = fleet_factory()
    page = await read(fleet, after=MARKER)
    assert [m["id"] for m in page["messages"]] == ["r250"]
    assert page["next_offset"] is None


async def test_failed_refresh_cannot_return_an_empty_confirmed_history(mock, fleet_factory):
    paged(mock)
    def stale(params):
        mock.handlers[STATE] = lambda p: None
        raise ValueError("History changed. Reload the session.")

    mock.handlers[PAGE] = stale
    page = await read(fleet_factory(), index_reading=True)
    assert not page["_reading_index"]["complete"]
    assert page["next_offset"] is not None


async def test_archive_overlap_does_not_repeat_on_next_offset(mock, fleet_factory):
    live = paged(mock, 121)
    mock.archives[SID] = [{"id": f"old-{i}", "content": "text"} for i in range(8)] + [live[0]]
    fleet = fleet_factory()
    page = await read(fleet, offset=120, last_n=4)
    older = await read(fleet, offset=page["next_offset"], last_n=4)
    assert [m["id"] for m in older["messages"] + page["messages"]] == [
        *(f"old-{i}" for i in range(1, 8)), "r0",
    ]


async def test_preview_quota_cannot_change_task_state(mock, fleet_factory):
    live = paged(mock, 1)
    mock.unavailable_rows.add((SID, 0))
    live[0] = large("quota exhausted")
    result = await read(fleet_factory())
    assert task_core.classify_read(result) == "running"


async def test_unavailable_newer_plan_cannot_replay_an_older_plan(mock, fleet_factory):
    live = paged(mock, 2)
    mock.unavailable_rows.add((SID, 1))
    live[0]["content"] = PLAN
    live[1] = dict(large("x" * 5000 + PLAN), id="newer")
    with pytest.raises(BatError):
        await lifecycle.fanout_from_plan(fleet_factory(), "h1", SID, dry_run=True)


async def test_unavailable_status_cannot_prove_completion(mock, fleet_factory):
    live = paged(mock, 1)
    live[0] = large("BAT-STATUS: MILESTONE done")
    mock.unavailable_rows.add((SID, 0))
    snap = await triage.session_snapshot(fleet_factory().client("h1"), {"id": SID}, mock.metas[SID])
    assert triage.classify_messages(snap["messages"])["state"] == "unknown"
    assert not lifecycle._final_output(snap["messages"])


async def test_legacy_quota_and_plan_keep_their_previous_text_limits(mock, fleet_factory):
    fleet = fleet_factory()
    mock.states[SID]["messages"] = [dict(rows(1)[0], content="quota exhausted\n" + PLAN + "x" * 45000)]
    assert await lifecycle._quota_stopped(fleet, "h1", SID)
    assert task_core.classify_read(await read(fleet)) == "quota_limited"
    result = await lifecycle.fanout_from_plan(fleet, "h1", SID, dry_run=True)
    assert result["plan"][0]["prompt"] == "build"


async def test_live_and_archive_share_the_raw_scan_limit(mock, fleet_factory):
    paged(mock, 1600)
    mock.archives[SID] = [dict(m, id="old" + m["id"]) for m in rows(2000)]
    fleet = fleet_factory()
    full = await read(fleet, index_reading=True)
    assert len(full["_reading_index"]["messages"]) == 3000
    page = await read(fleet, index_reading=True, offset=2998)
    assert len(page["_reading_index"]["messages"]) <= 3000
    assert page["_reading_index"]["incomplete_reasons"] == ["archive_budget"]
    # Only the displayed window differs; the index rows do not depend on the offset.
    assert unwindowed(page["_reading_index"]) == unwindowed(full["_reading_index"])
    page = await read(fleet, offset=2998)
    assert page["next_offset"] == 3018
    earlier = await read(fleet, offset=page["next_offset"])
    assert earlier["messages"][-1]["id"] == "oldr581"


async def test_earlier_detail_in_requested_window_gets_priority(mock, fleet_factory):
    live = paged(mock, 160)
    for i in [5, *range(153, 160)]:
        live[i].update(attachment="x" * 700000)
    page = await read(fleet_factory(), last_n=1, offset=154, index_reading=True)
    assert page["messages"][0]["text"] == "reply 5"
    assert not page["_reading_index"]["complete"]
    assert mock.channels().count(PAGE) <= 65


async def test_archive_overlap_after_deep_seek(mock, fleet_factory):
    live = paged(mock, 5000)
    mock.archives[SID] = [{"id": "earlier", "content": "text"}, *live[:3]]
    fleet = fleet_factory()
    page = await read(fleet, offset=4998, last_n=3)
    assert [m["id"] for m in page["messages"]] == ["earlier", "r0", "r1"]


async def test_visible_timestamp_progress_remains_available_on_a_long_session(mock, fleet_factory):
    paged(mock, 5000)
    result = await service.session_wait(fleet_factory(), "h1", SID, after=BASE + 4998, timeout_s=1)
    assert result["turn_done"] and result["turn_attribution"] == "timestamp_cursor"


async def test_short_pages_can_continue_past_request_limit(mock, fleet_factory):
    live = paged(mock, 200)
    mock.handlers[PAGE] = lambda params: mock.history({**params, "limit": 1})
    fleet = fleet_factory()
    first = await read(fleet, offset=120, last_n=100)
    assert first["history_issue"] == "archive_budget"
    offset = first["next_offset"]
    more = await read(fleet, offset=offset, last_n=100)
    assert more["messages"][-1]["id"] == live[-1 - offset]["id"]


async def test_short_archive_pages_respect_request_limit(mock, fleet_factory):
    paged(mock, 140)
    mock.handlers[ARCHIVE] = lambda p: {
        "messages": [{"id": f"old-{p['offset']}", "content": "old"}], "total": 4000, "hasMore": True,
    }
    page = await read(fleet_factory(), index_reading=True)
    assert mock.channels().count(ARCHIVE) <= 15
    assert page["_reading_index"]["incomplete_reasons"] == ["archive_budget"]
    assert not page["_reading_index"]["complete"]


async def test_overlong_key_is_never_sent_back(mock, fleet_factory):
    paged(mock)
    state = mock.history({"sessionId": SID}, state=True)
    state["messages"][0]["remotePage"]["key"] = "k" + " " * 512
    mock.handlers[STATE] = lambda p: state
    page = await read(fleet_factory(), index_reading=True)
    assert PAGE not in mock.channels()
    assert page["history_issue"] == "archive_unconfirmed"


async def test_structured_preview_is_reassembled_before_filtering(mock, fleet_factory):
    live = paged(mock, 1)
    live[0] = large([{"type": "text", "text": "full reply"}])
    page = await read(fleet_factory(), last_n=1)
    assert page["messages"][0]["text"] == "full reply"


async def test_oversized_archive_reply_is_not_indexed(mock, fleet_factory):
    paged(mock, 140)
    mock.handlers[ARCHIVE] = lambda p: {
        "messages": [dict(m, id="old" + m["id"]) for m in rows(201)], "total": 201, "hasMore": False,
    }
    page = await read(fleet_factory(), index_reading=True)
    assert page["_reading_index"]["incomplete_reasons"] == ["archive_unconfirmed"]
    assert len(page["_reading_index"]["messages"]) == 140


async def test_live_prompt_cannot_fill_a_gap_in_older_archive(mock, fleet_factory):
    live = paged(mock)
    live[0].update(role="user", content="later")
    mock.archives[SID] = rows(80)
    mock.archives[SID][-1].update(role="user", content="earlier")
    client = fleet_factory().client("h1")
    snap = await triage.session_snapshot(client, {"id": SID}, mock.metas[SID])
    assert await lifecycle._first_user_prompt(client, SID, snap["messages"]) is None


async def test_failed_state_reload_preserves_history_change(mock, fleet_factory):
    paged(mock)

    def refresh_failed(params):
        raise ValueError("Earlier history unavailable. Reopen the original transcript.")

    def changed(params):
        mock.handlers[STATE] = refresh_failed
        raise ValueError("History changed. Reload the session.")

    mock.handlers[PAGE] = changed
    page = await read(fleet_factory(), index_reading=True)
    assert page["history_issue"] == "history_changed"
    assert not page["_reading_index"]["complete"]
    assert mock.channels().count(STATE) == 2
    assert not page["messages"] and ARCHIVE not in mock.channels()


async def test_invalid_message_id_cannot_break_observation(mock, fleet_factory, controller_context):
    paged(mock)[-1]["id"] = []
    page = await read(fleet_factory(), index_reading=True)
    observed = session_reading.observe(controller_context[0], READER, page)
    assert not observed["reading"]["complete"]
    assert "reading" not in observed["messages"][-1]
    assert PAGE not in mock.channels()


async def test_unreadable_tool_summary_ends_with_clip_marker(mock, fleet_factory):
    live = paged(mock, 1)
    live[0] = {"id": "tool", "toolName": "Read", "input": {}, "result": "z" * 9500, "denyReason": "denied"}
    mock.unavailable_rows.add((SID, 0))
    page = await read(fleet_factory(), include_tools=True, max_chars=15000, max_message_chars=15000)
    assert page["messages"][0]["text"].endswith(" …[+0 chars]")


@pytest.mark.parametrize("distance", [30, 500, 3500])
@pytest.mark.parametrize("exact", [True, False])
async def test_long_session_cursor_stops_at_turn(mock, fleet_factory, distance, exact):
    live = paged(mock, 5000)
    marker = live[-distance - 1]
    marker.update(id=MARKER, role="user")
    for m in live[-distance:-1]:
        m.update(toolName="Read", input={})
    page = await read(fleet_factory(), after=MARKER if exact else marker["timestamp"], turn_slice=True)
    part = page["_turn_slice"]
    assert ARCHIVE not in mock.channels()
    if distance > 3000:
        assert mock.channels().count(PAGE) <= 25
        assert not part["complete"] and part["reason"] == page["history_issue"] == "archive_budget"
        return
    assert mock.channels().count(PAGE) == (0 if distance == 30 else 4)
    assert part["complete"] and len(part["items"]) == distance
    assert page["next_offset"] is None and "history_issue" not in page
    assert page["turn_done"] and page["messages"][-1]["id"] == "r4999"


async def test_cursor_index_still_scans_the_session(mock, fleet_factory):
    live = paged(mock, 5000)
    live[-2].update(id=MARKER, role="user")
    page = await read(fleet_factory(), after=MARKER, turn_slice=True, index_reading=True)
    assert page["_reading_index"]["incomplete_reasons"] == ["archive_budget"]
    assert len(page["_reading_index"]["messages"]) == 3000
    assert page["_turn_slice"]["complete"]
    assert page["next_offset"] is None and "history_issue" not in page


async def test_cursor_preview_only_matters_inside_the_turn(mock, fleet_factory):
    live = paged(mock, 5000)
    live[-2].update(id=MARKER, role="user")
    live[-3]["attachment"] = "x" * 1200000
    live[-1]["attachment"] = "y" * 1200000
    page = await read(fleet_factory(), after=MARKER, turn_slice=True)
    assert not page["_turn_slice"]["complete"]
    assert page["_turn_slice"]["reason"] == "archive_unconfirmed"
    assert page["history_issue"] == "detail_bounded"
    assert page["messages"][0]["text"].endswith(" …[+0 chars]")


async def test_cursor_in_archive_matches_unpaged_host(mock, fleet_factory):
    paged(mock, 250)
    mock.archives[SID] = [dict(rows(1)[0], id=MARKER, role="user")]
    fleet = fleet_factory()
    page = await read(fleet, after=MARKER, turn_slice=True)
    assert mock.channels().count(PAGE) == 2 and ARCHIVE in mock.channels()
    mock.paged_sessions.clear()
    assert page == await read(fleet, after=MARKER, turn_slice=True)


@pytest.mark.parametrize("invalid", [False, True])
async def test_wait_preserves_visible_progress_on_history_issue(mock, fleet_factory, invalid):
    live = paged(mock, 5000)
    live[0].update(id=MARKER, role="user")
    after = BASE if not invalid else MARKER
    if invalid:
        live[-2].update(id=MARKER, role="user")
        live[0]["id"] = "first"
        state = mock.history({"sessionId": SID}, state=True)
        state["messages"][0]["remotePage"]["before"] = -1
        mock.handlers[STATE] = lambda p: state
    fleet = fleet_factory()
    args = dict(after=after, until="turn-end", timeout_s=1)
    result = await service.session_wait(fleet, "h1", SID, **args)
    mock.handlers.pop(STATE, None)
    mock.paged_sessions.clear()
    expected = await service.session_wait(fleet, "h1", SID, **args)
    for response in (expected, result):
        response.pop("elapsed_s")
    assert expected["status"] == "done"
    assert expected["turn_attribution"] == ("correlated" if invalid else "timestamp_cursor")
    assert result == expected


async def test_missing_exact_echo_keeps_the_same_wait_as_visible_rows(mock, fleet_factory):
    live = paged(mock, 5000)
    live[0].update(id=MARKER, role="user")
    fleet = fleet_factory()
    args = dict(after=MARKER, until="turn-end", timeout_s=1)
    result = await service.session_wait(fleet, "h1", SID, **args)
    state = await service._live_state(fleet.client("h1"), SID, "claude", mock.metas[SID], MARKER)
    assert state["messages"] == live[-3000:]
    mock.paged_sessions.clear()
    mock.states[SID]["messages"] = live[-3000:]
    expected = await service.session_wait(fleet, "h1", SID, **args)
    for response in (expected, result):
        response.pop("elapsed_s")
    assert expected["turn_attribution"] == "echo_not_visible"
    assert result == expected


async def test_wait_for_an_absent_echo_searches_older_pages_once(mock, fleet_factory):
    paged(mock, 5000)
    pages = []

    async def page(params):
        if "detail" not in params:
            pages.append(params["before"])
            if len(pages) > 24:
                await asyncio.sleep(.2)  # any page after the first search of 3,000 rows is slow
        return mock.history(params)

    mock.handlers[PAGE] = page
    result = await asyncio.wait_for(service.session_wait(
        fleet_factory(), "h1", SID, after=MARKER, until="turn-end", timeout_s=1), 30)
    assert result["status"] == "timeout" and result["turn_attribution"] == "echo_not_visible"
    # The poll and the final check after the timeout read only rows newer than that search.
    assert len(pages) == 24, f"{result['elapsed_s']} s"
    assert result["elapsed_s"] < 3


async def test_wait_finds_an_echo_that_arrives_after_the_first_search(mock, fleet_factory):
    live = paged(mock, 5000)
    pages, searched = [], asyncio.Event()

    def page(params):
        if "detail" not in params:
            pages.append(params["before"])
            if len(pages) == 24:
                searched.set()
        return mock.history(params)

    async def answer():
        await searched.wait()
        live.extend([{"id": MARKER, "role": "user", "timestamp": BASE + 5000, "content": "prompt"},
                     *[{"id": f"n{i}", "role": "assistant", "timestamp": BASE + 5001 + i, "content": f"part {i}"}
                       for i in range(130)]])
        await mock.broadcast("agent:turn-end", {"sessionId": SID})

    mock.handlers[PAGE] = page
    task = asyncio.create_task(answer())
    result = await service.session_wait(fleet_factory(), "h1", SID, after=MARKER, until="turn-end", timeout_s=5)
    await task
    assert result["status"] == "event" and result["turn_done"]
    assert result["turn_attribution"] == "correlated" and result["after"]["echo_found"]
    # More than one page of new rows: the check reads down to the echo, one page.
    assert pages[24:] == [5011]


@pytest.mark.parametrize("arrives", [False, True])
async def test_queued_send_only_checks_for_new_rows(mock, fleet_factory, controller_context, arrives):
    from tests.conftest import adopt

    adopt(SID)
    fleet = fleet_factory(writes=True, managed_roots=["/srv"])
    live = paged(mock, 5000)
    mock.metas[SID]["isStreaming"] = True
    baseline = live[-1]["timestamp"]

    def state(params):
        if arrives and mock.channels().count(STATE) == 4:  # baseline plus three echo checks
            live.append({"id": MARKER, "role": "user", "timestamp": baseline + 1, "content": "queued"})
        return mock.history(params, state=True)

    mock.handlers[STATE] = state
    result = await service.session_send(fleet, "h1", SID, "queued", queue=True, confirm=True, message_id=MARKER)
    assert result["queued"] and result["turn_marker"] == MARKER
    assert result["marker_source"] == ("sent_message" if arrives else "pending_echo")
    assert result["after_ms"] == baseline + int(arrives)
    assert mock.channels().count(STATE) == (4 if arrives else 7)
    assert mock.channels().count("claude:send-message") == 1
    assert PAGE not in mock.channels()


async def test_new_send_without_baseline_ignores_older_pages(mock, fleet_factory):
    live = paged(mock, 5000)
    live[0].update(id=MARKER, role="user")
    client = fleet_factory().client("h1")
    marker = await service._find_turn_marker(client, SID, "claude", MARKER, None, tries=1)
    assert marker["marker_source"] == "pending_echo"
    assert PAGE not in mock.channels()


async def test_plain_deep_offset_seeks_once(mock, fleet_factory):
    paged(mock, 5000)
    result = await read(fleet_factory(), offset=4500)
    assert result["messages"][-1]["id"] == "r499"
    assert mock.channels().count(PAGE) == 1


@pytest.mark.parametrize("mode", ["index_reading", "turn_slice"])
@pytest.mark.parametrize("short_tail", [True, False])
async def test_whole_read_preserves_rows_before_offset(mock, fleet_factory, controller_context, mode, short_tail):
    fleet = fleet_factory()
    journal = controller_context[0]
    live = paged(mock, 250 if short_tail else 125)
    if short_tail:
        mock.history_tail_sizes[SID] = 15
        mock.archives[SID] = [{"id": "earlier", "content": "past"}]
        live[-1].update(role="user")
        offset = 20
    else:
        mock.archives[SID] = [dict(m, id="old" + m["id"]) for m in rows(80)]
        mock.archives[SID][-1].update(role="user")
        offset = 150
    params = {mode: True, "offset": offset}
    mock.paged_sessions.remove(SID)
    expected = await read(fleet, **params)
    mock.paged_sessions.add(SID)
    if mode == "index_reading":
        initial = await read(fleet, index_reading=True)
        assert session_reading.observe(journal, READER, initial)["reading"]["complete"]
    page = await read(fleet, **params)
    assert page["messages"] == expected["messages"]
    if mode == "index_reading":
        reading = session_reading.observe(journal, READER, page.copy())["reading"]
        assert journal.db.execute("SELECT complete FROM session_reading_status").fetchone()[0] == 1
        assert journal.db.execute("SELECT min(page_offset) FROM session_message_index").fetchone()[0] == 0
        assert reading["complete"] and page["_reading_index"]["complete"]
        assert reading["known_count"] == len(live) + len(mock.archives[SID])
    else:
        assert page["_turn_slice"]["complete"]
        assert len(page["_turn_slice"]["items"]) == len(live) + len(mock.archives[SID])


def test_time_cursor_omits_untimed_rows():
    untimed = {"id": "untimed", "content": "no time"}
    timed = {"id": "timed", "completedAt": BASE + 1}
    assert service._msg_ms(untimed) == 0
    assert service._messages_after([untimed, timed], {"message_id": None, "after_ms": BASE}) == [timed]


@pytest.mark.parametrize("mode", ["read", "slice", "state"])
async def test_untimed_boundary_does_not_hide_newer_rows(mock, fleet_factory, mode):
    live = paged(mock)
    del live[-120]["timestamp"]
    for row in live[-119:]:
        row.update(toolName="Read", input={})
    fleet = fleet_factory()
    after = BASE + 125
    if mode == "state":
        state = await service._live_state(fleet.client("h1"), SID, "claude", mock.metas[SID], after, after_ms=after)
        assert live[126] in state["messages"]
    else:
        result = await read(fleet, after=after, turn_slice=mode == "slice")
        assert [m["id"] for m in result["messages"]] == [m["id"] for m in live[126:131]]
        if mode == "slice":
            assert result["_turn_slice"]["complete"]
            assert len(result["_turn_slice"]["items"]) == 124
    assert mock.channels().count(PAGE) == 1


async def test_untimed_archive_boundary(mock, fleet_factory):
    live = paged(mock, 1)
    live[0].update(id="latest", timestamp=BASE + 500)
    mock.archives[SID] = archived = rows(205)
    del archived[5]["timestamp"]
    page = await read(fleet_factory(), after=BASE + 2, turn_slice=True)
    assert page["_turn_slice"]["items"][0]["id"] == "r3"
    assert mock.channels().count(ARCHIVE) == 2


async def test_untimed_windows_use_the_scan_budget(mock, fleet_factory):
    for row in paged(mock, 5000):
        del row["timestamp"]
    page = await read(fleet_factory(), after=BASE, turn_slice=True)
    assert page["_turn_slice"] == {"complete": False, "reason": "archive_budget", "items": []}
    assert mock.channels().count(PAGE) == 24


@pytest.mark.parametrize("in_tail", [True, False])
async def test_echo_precedes_baseline_cutoff(mock, fleet_factory, in_tail):
    live = paged(mock)
    for row in live:
        row["timestamp"] = BASE
    live[-1 if in_tail else -121].update(id=MARKER, role="user")
    client = fleet_factory().client("h1")
    state = await service._live_state(client, SID, "claude", mock.metas[SID], MARKER,
                                      after_ms=BASE - 1 if in_tail else BASE)
    assert any(m["id"] == MARKER for m in state["messages"])
    assert mock.channels() == ([STATE] if in_tail else [STATE, PAGE])


@pytest.fixture
def long_planner_reply(mock):
    paged(mock, 1)[0] = large("quota exhausted\n" + PLAN + "\n" + "x" * 45000)


async def test_restored_plan_survives_display_limit(long_planner_reply, fleet_factory):
    page = await read(fleet_factory(), max_chars=60000, max_message_chars=40000)
    assert page["messages"][0]["text"].endswith("chars]")
    assert PLAN in relay.latest_fanout(page)
    assert "history_issue" not in page


async def test_restored_quota_survives_display_limit(long_planner_reply, fleet_factory):
    assert await lifecycle._quota_stopped(fleet_factory(), "h1", SID)


async def test_restored_task_output_survives_display_limit(long_planner_reply, fleet_factory):
    assert task_core.classify_read(await read(fleet_factory())) == "quota_limited"


async def test_only_emitted_previews_report_bounded_detail(mock, fleet_factory):
    live = paged(mock, 2)
    live[0] = large("earlier")
    live[1].update(content="x" * 3000)
    mock.unavailable_rows.add((SID, 0))
    fleet = fleet_factory()
    page = await read(fleet, max_chars=500)
    assert page["truncated_by_size"] and "history_issue" not in page
    assert (await read(fleet))["history_issue"] == "detail_bounded"


@pytest.mark.parametrize("source", [None, 42, {}, [*rows(1), "invalid"]])
async def test_history_validates_unmarked_source(mock, fleet_factory, source):
    mock.handlers[STATE] = lambda params: {"messages": source}
    history = await live_history.read(fleet_factory().client("h1"), SID)
    assert history.rows == (rows(1) if isinstance(source, list) else [])
    assert history.windowed is (source is not None)
    assert history.issue == (None if source is None else "archive_unconfirmed")


@pytest.mark.parametrize("issue", [None, "archive_budget", "archive_unconfirmed", "history_changed"])
def test_skipped_history_keeps_source_error(issue):
    assert live_history.History(skipped=120, issue=issue).reason == (issue or "archive_budget")


async def test_first_prompt_retries_a_preview_in_a_complete_window(mock, fleet_factory):
    live = paged(mock, 2)
    live[0] = dict(large("original"), role="user")
    client = fleet_factory().client("h1")
    mock.unavailable_rows.add((SID, 0))
    snap = await triage.session_snapshot(client, {"id": SID}, mock.metas[SID])
    assert live_history.preview(snap["messages"][0])
    mock.unavailable_rows.clear()
    assert await lifecycle._first_user_prompt(client, SID, snap["messages"]) == "original"


async def test_skipped_tail_preserves_the_version_for_beginning(mock, fleet_factory):
    live = paged(mock, 5000)
    live[0].update(role="user")
    client = fleet_factory().client("h1")
    history = await live_history.read(client, SID, offset=4900)
    assert history.skipped and not history.before
    tail = history.tail(120)
    assert tail[0]["remotePage"]["key"] == history.key
    # The beginning is read from the oldest page of the same version.
    mock.invokes.clear()
    assert [m["id"] for m in await live_history.beginning(client, SID, tail)] == ["r0"]
    assert mock.channels() == [PAGE]


async def test_detail_cannot_supply_a_page_marker(mock, fleet_factory):
    paged(mock, 1)[0] = dict(large("text"), remotePage={"key": "unexpected"})
    page = await read(fleet_factory())
    assert page.get("history_issue") == "detail_bounded"


@pytest.mark.parametrize("after", [0, "0", "user-0000000000"])
async def test_zero_time_is_rejected_before_scanning(mock, fleet_factory, after):
    paged(mock, 5000)
    with pytest.raises(BatError, match="after"):
        await read(fleet_factory(), after=after)
    assert STATE not in mock.channels()
