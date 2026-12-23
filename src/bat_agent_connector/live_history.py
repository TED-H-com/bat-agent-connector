"""Bounded, read-only BAT session history (3.2.22 remote_history.rs)."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field

from .client import BatClient
from .errors import BatError, InvokeError
from .summarize import is_tool

ROW_LIMIT = 3000
PAGE_ROWS = 120
PAGE_REQUESTS = ROW_LIMIT // PAGE_ROWS
CHUNK_BYTES = 64 * 1024
DETAIL_BYTES = 1024 * 1024
READ_DETAIL_BYTES = 4 * DETAIL_BYTES
DETAIL_REQUESTS = READ_DETAIL_BYTES // CHUNK_BYTES
_CHANGED = "History changed. Reload the session."


def preview(row: dict) -> bool:
    return "remoteDetail" in row or "payloadPreview" in row


def _clip_preview(row: dict) -> None:
    # BAT sends no original length. Zero denotes an unknown number of missing characters.
    key = "content"
    if is_tool(row):
        # The tool summary renders a denial after the result.
        key = "denyReason" if isinstance(row.get("denyReason"), str) and row["denyReason"] else "result"
    value = row.get(key)
    text = value if isinstance(value, str) else ""
    row[key] = text.removesuffix("…") + " …[+0 chars]"


def _ids(rows: list) -> set[str] | None:
    ids = set()
    for row in rows:
        if not isinstance(row, dict):
            return None
        mid = row.get("id")
        if not isinstance(mid, str) or not mid or mid in ids:
            return None
        ids.add(mid)
    return ids


@dataclass
class History:
    state: dict | None = None
    rows: list[dict] = field(default_factory=list)
    key: str | None = None
    before: int = 0
    skipped: int = 0
    windowed: bool = False
    issue: str | None = None
    remaining: int = ROW_LIMIT

    def tail(self, size):
        """Keep the page signal even when a snapshot narrows BAT's window."""
        recent = self.rows[-size:]
        if recent and (self.incomplete or (self.key and len(self.rows) > size) or any(map(preview, recent))):
            total = self.before + len(self.rows)
            marker = {"key": self.key, "before": total - len(recent), "total": total}
            recent[0] = {**recent[0], "remotePage": marker}
        return recent

    @property
    def incomplete(self):
        return bool(self.issue or self.before or self.skipped)

    @property
    def reason(self):
        return self.issue or ("archive_budget" if self.skipped else "archive_unconfirmed")


@dataclass
class _Budget:
    pages: int = PAGE_REQUESTS
    chunks: int = DETAIL_REQUESTS
    remaining: int = READ_DETAIL_BYTES
    rows: int = ROW_LIMIT


async def _detail(client, sid, key, index, row, budget):
    cursor = row.get("remoteDetail")
    if (not isinstance(cursor, dict) or cursor.get("key") != key
            or type(cursor.get("index")) is not int or cursor["index"] != index):
        return None
    data = bytearray()
    while budget.chunks and len(data) < DETAIL_BYTES and budget.remaining:
        budget.chunks -= 1
        part = await client.invoke("claude:remote-history", {
            "sessionId": sid, "key": key, "before": index + 1, "detail": len(data),
        })
        if (not isinstance(part, dict) or not isinstance(part.get("text"), str)
                or type(part.get("done")) is not bool or type(part.get("next")) is not int):
            return None
        try:
            chunk = part["text"].encode()
            budget.remaining = max(0, budget.remaining - len(chunk))
            if not 0 < len(chunk) <= CHUNK_BYTES or part["next"] != len(data) + len(chunk):
                return None
            data.extend(chunk)
            if len(data) > DETAIL_BYTES:
                return None
            if part["done"]:
                full = json.loads(data)
                if (isinstance(full, dict) and full.get("id") == row.get("id") and not preview(full)
                        and "remotePage" not in full
                        and is_tool(full) == is_tool(row) and full.get("role") == row.get("role")):
                    return full
                return None
        except (ValueError, RecursionError):
            return None
    return None


async def _pages(client, sid, history, need, offset, limit, budget):
    rows = history.rows
    marker = rows[0].pop("remotePage", None)
    ids = _ids(rows)
    if (not isinstance(marker, dict) or ids is None or len(rows) > PAGE_ROWS
            or not isinstance(marker.get("key"), str) or not marker["key"].strip() or len(marker["key"]) > 512
            or type(marker.get("before")) is not int or type(marker.get("total")) is not int
            or not 0 <= marker["before"] < marker["total"] < 2**64
            or marker["before"] + len(rows) != marker["total"]
            or any("remotePage" in m for m in rows)):
        history.issue = "archive_unconfirmed"
        return
    history.key = marker["key"]
    history.before = marker["before"]
    history.windowed = history.before > 0
    # Seek directly on deep reads. Retain the original absolute position for
    # indexing and detail requests, even when the newest rows were skipped.
    budget.rows -= len(rows)
    # Keep the oldest page intact at the archive seam so overlap checks do
    # not depend on which of its rows the caller asked to display.
    skip = min(offset, marker["total"] - PAGE_ROWS)
    if skip >= len(rows) and (marker["total"] >= limit or len(rows) < PAGE_ROWS):
        history.skipped = skip
        history.before = marker["total"] - history.skipped
        rows.clear()
    while history.before and need(history):
        if budget.rows <= 0 or not budget.pages:
            history.issue = "archive_budget"
            return
        # Byte-limited pages may cover only one row each. Reserve the last
        # request for the requested position if the scan has yet to reach it.
        if budget.pages == 1 and offset > history.skipped + len(rows):
            total = history.skipped + len(rows) + history.before
            history.skipped = min(offset, total - 1)
            history.before = total - history.skipped
            rows.clear()
        count = min(PAGE_ROWS, budget.rows)
        budget.pages -= 1
        page = await client.invoke("claude:remote-history", {
            "sessionId": sid, "key": history.key, "before": history.before, "limit": count,
        })
        if (not isinstance(page, dict) or type(page.get("start")) is not int
                or type(page.get("end")) is not int or page["end"] != history.before
                or not 0 <= page["start"] < history.before
                or page.get("hasMore") is not (page["start"] > 0)
                or not isinstance(page.get("messages"), list)
                or not len(page["messages"]) == history.before - page["start"] <= count):
            history.issue = "archive_unconfirmed"
            return
        older = page["messages"]
        new_ids = _ids(older)
        if new_ids is None or ids.intersection(new_ids) or any("remotePage" in m for m in older):
            history.issue = "archive_unconfirmed"
            return
        ids.update(new_ids)
        rows[:0] = older
        history.before = page["start"]
        budget.rows -= len(older)


async def read(
    client: BatClient, sid: str, *,
    need: Callable[[History], bool] = lambda h: True,
    details: Callable[[History], Iterable[dict]] = lambda h: reversed(h.rows),
    offset: int = 0, limit: int = ROW_LIMIT,
) -> History:
    """Read one version. Only a stale cursor permits one fresh state request."""
    budget = _Budget(rows=limit)
    for attempt in range(2):
        try:
            state = await client.invoke("claude:get-session-state", {"sessionId": sid})
        except BatError:
            if attempt:
                return History(windowed=True, issue="history_changed")
            raise
        if not isinstance(state, dict):
            return History(windowed=True, issue="history_changed") if attempt else History()
        source = state.get("messages")
        if source is None:
            source = []
        if not isinstance(source, list):
            return History(state, windowed=True, issue="archive_unconfirmed")
        rows = [m for m in source if isinstance(m, dict)]
        history = History(state, rows)
        if len(rows) != len(source):
            history.issue = "archive_unconfirmed"
        elif not any("remotePage" in m or preview(m) for m in rows):
            if attempt:
                history.issue = "history_changed"
                history.windowed = True
            return history
        history.windowed = True
        try:
            if not history.issue:
                await _pages(client, sid, history, need, offset, limit, budget)
            if history.key:
                positions = {id(row): i for i, row in enumerate(rows) if preview(row)}
                if positions:
                    for row in details(history):
                        pos = positions.pop(id(row), None)
                        if pos is None:
                            continue
                        try:
                            full = await _detail(client, sid, history.key, history.before + pos, row, budget)
                        except BatError as exc:
                            if isinstance(exc, InvokeError) and _CHANGED in str(exc):
                                raise
                            full = None
                        if full is not None:
                            rows[pos] = full
        except BatError as exc:
            if isinstance(exc, InvokeError) and _CHANGED in str(exc):
                if not attempt:
                    continue
                history.issue = "history_changed"
            else:
                history.issue = "archive_unconfirmed"
        history.remaining = max(0, budget.rows)
        for row in rows:
            if preview(row):
                _clip_preview(row)
        return history


async def beginning(client, sid, recent, *, archive_checked=True):
    """Resolve a snapshot's first user turn only within its original version."""
    if not recent or "remotePage" not in recent[0]:
        return recent
    marker = recent[0]["remotePage"]
    if not archive_checked or not isinstance(marker, dict) or not marker.get("key"):
        return []
    history = await read(client, sid, details=lambda h: (m for m in h.rows if m.get("role") == "user"))
    return history.rows if not history.incomplete and history.key == marker["key"] else []
