"""Remote timeline semantics from BAT 3.2.22 remote_history.rs."""

import json

import pytest

from tests.mockbat import MockBat

SID = "sess-codex-0002"
STATE = "claude:get-session-state"
PAGE = "claude:remote-history"


def test_plain_history_is_returned_without_paging():
    mock = MockBat()
    rows = [{"id": str(i)} for i in range(250)]
    mock.states[SID]["messages"] = rows
    result = mock.dispatch(STATE, {"sessionId": SID})
    assert result["messages"] == rows
    assert result["messages"] is not rows


def test_window_and_older_pages():
    mock = MockBat()
    mock.paged_sessions.add(SID)
    assert mock.dispatch(STATE, {"sessionId": SID})["messages"] == []
    assert mock.dispatch(STATE, {"sessionId": SID, "probeOnly": True}) == {"sessionId": SID}
    rows = [{"id": str(i)} for i in range(243)]
    mock.states[SID]["messages"] = rows
    tail = mock.dispatch(STATE, {"sessionId": SID})["messages"]
    key = tail[0]["remotePage"]["key"]
    assert len(key) == 32
    assert tail == [dict(rows[123], remotePage={"key": key, "before": 123, "total": 243}), *rows[124:]]
    params = {"sessionId": SID, "key": key, "before": 123}
    assert mock.dispatch(PAGE, dict(params, limit=999)) == {
        "start": 3, "end": 123, "messages": rows[3:123], "hasMore": True,
    }
    assert mock.dispatch(PAGE, dict(params, limit=0))["messages"] == rows[122:123]
    assert mock.dispatch(PAGE, dict(params, before=3)) == {
        "start": 0, "end": 3, "messages": rows[:3], "hasMore": False,
    }
    rows.append({"id": "append"})
    assert mock.dispatch(STATE, {"sessionId": SID})["messages"][0]["remotePage"]["key"] == key
    assert "remotePage" not in rows[123]


def test_byte_window_and_utf8_detail():
    mock = MockBat()
    mock.paged_sessions.add(SID)
    rows = [{"id": str(i), "content": "a" * 350_000} for i in range(3)]
    rows.append({"id": "reply", "role": "assistant", "content": "試💡" * 90_000, "other": 1})
    mock.states[SID]["messages"] = rows
    tail = mock.dispatch(STATE, {"sessionId": SID})["messages"]
    assert len(tail) == 3
    key = tail[0]["remotePage"]["key"]
    assert tail[-1] == {"id": "reply", "role": "assistant", "content": "試💡" * 2048 + "…",
                        "remoteDetail": {"key": key, "index": 3}}
    params = {"sessionId": SID, "key": key, "before": 4}
    assert mock.dispatch(PAGE, params)["start"] == 1
    data = b""
    while True:
        chunk = mock.dispatch(PAGE, dict(params, detail=len(data)))
        part = chunk["text"].encode()
        assert 0 < len(part) <= 65536
        data += part
        assert chunk["next"] == len(data)
        if chunk["done"]:
            break
        assert len(part) >= 65533
    assert json.loads(data) == rows[-1]


def test_tool_previews_and_small_window_marker():
    mock = MockBat()
    mock.paged_sessions.add(SID)
    rows = [{"id": "tool", "toolName": "Read", "input": {"path": "a"}, "result": "字" * 9000},
            {"id": "image", "toolName": "Image", "input": {}, "result": "data:image/" + "x" * 600000}]
    mock.states[SID]["messages"] = rows
    first, second = mock.dispatch(STATE, {"sessionId": SID})["messages"]
    key = first["remotePage"]["key"]
    assert first["remotePage"] == {"key": key, "before": 0, "total": 2}
    assert first["payloadPreview"] == {"input": False, "result": True}
    assert first["remoteDetail"] == {"key": key, "index": 0}
    assert "字\n… [mobile preview] …\n字" in first["result"]
    assert len(first["result"].encode()) <= 8192
    assert second == {"id": "image", "toolName": "Image", "input": {},
                      "payloadPreview": {"input": True, "result": True},
                      "remoteDetail": {"key": key, "index": 1}}
    assert rows[0]["result"] == "字" * 9000


def test_unavailable_and_stale_history():
    mock = MockBat()
    mock.paged_sessions.add(SID)
    mock.states[SID]["messages"] = [{"id": "a"}]
    key = mock.dispatch(STATE, {"sessionId": SID})["messages"][0]["remotePage"]["key"]
    params = {"sessionId": SID, "key": key, "before": 1}
    mock.unavailable_rows.add((SID, 0))
    for extra in ({}, {"detail": 0}):
        with pytest.raises(ValueError, match=r"Earlier history unavailable\. Reopen the original transcript\."):
            mock.dispatch(PAGE, dict(params, **extra))
    mock.states[SID]["messages"] = [{"id": "b"}]
    current = mock.dispatch(STATE, {"sessionId": SID})["messages"][0]["remotePage"]["key"]
    assert current != key
    for extra in ({}, {"key": current, "before": 2}, {"key": current, "before": 0, "detail": 0}):
        with pytest.raises(ValueError, match=r"History changed\. Reload the session\."):
            mock.dispatch(PAGE, dict(params, **extra))


def test_short_live_tail_keeps_absolute_positions():
    mock = MockBat()
    mock.paged_sessions.add(SID)
    mock.states[SID]["messages"] = rows = [{"id": str(i)} for i in range(200)]
    mock.history_tail_sizes[SID] = 10
    tail = mock.dispatch(STATE, {"sessionId": SID})["messages"]
    marker = tail[0].pop("remotePage")
    assert tail == rows[-10:]
    assert (marker["before"], marker["total"]) == (190, 200)
    page = mock.dispatch(PAGE, {"sessionId": SID, "key": marker["key"], "before": 190})
    assert page["messages"] == rows[70:190]
