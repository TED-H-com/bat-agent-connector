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
class Span:
    """A contiguous range of host rows already indexed under one page key."""
    key: str
    start: int
    end: int


@dataclass
class Indexed:
    """Host rows the reading index may record in this read, by absolute row index."""
    rows: dict[int, dict] = field(default_factory=dict)
    base: tuple[int, int] | None = None
    issue: str | None = None
    remaining: int = 0
    full: bool = False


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
    total: int = 0
    head: int = 0
    seen: dict[int, dict] = field(default_factory=dict)
    tried: set[int] = field(default_factory=set)
    # Previews whose detail the host answered without a usable row while detail budget
    # was left. A later read of the same page key fails the same way.
    failed: set[int] = field(default_factory=set)
    index: Indexed | None = None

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


def _marker(marker) -> bool:
    return (isinstance(marker, dict)
            and isinstance(marker.get("key"), str) and bool(marker["key"].strip()) and len(marker["key"]) <= 512
            and type(marker.get("before")) is int and type(marker.get("total")) is int
            and 0 <= marker["before"] < marker["total"] < 2**64)


def _page(page, before, count) -> bool:
    return (isinstance(page, dict) and type(page.get("start")) is int
            and type(page.get("end")) is int and page["end"] == before
            and 0 <= page["start"] < before
            and page.get("hasMore") is (page["start"] > 0)
            and isinstance(page.get("messages"), list)
            and len(page["messages"]) == before - page["start"] <= count)


async def _pages(client, sid, history, need, offset, limit, budget):
    rows = history.rows
    marker = rows[0].pop("remotePage", None)
    ids = _ids(rows)
    if (not _marker(marker) or ids is None or len(rows) > PAGE_ROWS
            or marker["before"] + len(rows) != marker["total"]
            or any("remotePage" in m for m in rows)):
        history.issue = "archive_unconfirmed"
        return
    history.key = marker["key"]
    history.before = history.head = marker["before"]
    history.total = marker["total"]
    history.seen.update(zip(range(history.before, history.total), rows, strict=True))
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
        if not _page(page, history.before, count):
            history.issue = "archive_unconfirmed"
            return
        older = page["messages"]
        new_ids = _ids(older)
        if new_ids is None or ids.intersection(new_ids) or any("remotePage" in m for m in older):
            history.issue = "archive_unconfirmed"
            return
        ids.update(new_ids)
        rows[:0] = older
        history.seen.update(zip(range(page["start"], history.before), older, strict=True))
        history.before = page["start"]
        budget.rows -= len(older)


class _Unconfirmed(Exception):
    """A page or row that cannot be confirmed for this page key."""


def _keep(rows, ids, index, row):
    mid = row.get("id") if isinstance(row, dict) else None
    if not isinstance(mid, str) or ids.setdefault(mid, index) != index:
        raise _Unconfirmed
    rows[index] = row


async def _fill(client, sid, key, start, end, known, rows, ids, budget) -> bool:
    """Collect host rows [start, end) newest first, reusing rows this read already holds.

    A reused row needs no request but still counts against the row budget, so the
    rows collected do not depend on which window the caller displayed.
    Returns False when the page or row budget ends first.
    """
    while end > start:
        index = end - 1
        if index in rows:
            end = index
            continue
        if budget.rows <= 0:
            return False
        if index in known:
            _keep(rows, ids, index, known[index])
            budget.rows -= 1
            end = index
            continue
        if not budget.pages:
            return False
        floor = index
        while floor > start and end - floor < PAGE_ROWS and floor - 1 not in known and floor - 1 not in rows:
            floor -= 1
        count = min(budget.rows, end - floor)
        budget.pages -= 1
        page = await client.invoke("claude:remote-history", {
            "sessionId": sid, "key": key, "before": end, "limit": count,
        })
        if (not _page(page, end, count) or _ids(page["messages"]) is None
                or any("remotePage" in m for m in page["messages"])):
            raise _Unconfirmed
        for i, row in zip(range(page["start"], end), page["messages"], strict=True):
            _keep(rows, ids, i, row)
        budget.rows -= len(page["messages"])
        end = page["start"]
    return True


async def _index(client, sid, history, span, budget, detail_budget):
    """Collect rows for the reading index without rereading its span.

    On the span's page key: rows newer than the span, then one bounded batch below it
    toward row 0. Otherwise today's bounded scan from the newest row starts a new span.
    """
    key, total, head = history.key, history.total, history.head
    known = dict(history.seen)
    known.update(zip(range(history.before, history.before + len(history.rows)), history.rows, strict=True))
    out = history.index = Indexed()
    ids: dict[str, int] = {}
    if (span is not None and span.key == key and 0 <= span.start <= span.end <= total
            and total - span.end <= budget.rows):
        out.base = (span.start, span.end)
    try:
        if out.base is None:
            await _fill(client, sid, key, max(0, total - ROW_LIMIT), total, known, out.rows, ids, budget)
        elif await _fill(client, sid, key, min(out.base[1], head), total, known, out.rows, ids, budget):
            await _fill(client, sid, key, 0, out.base[0], known, out.rows, ids, budget)
    except _Unconfirmed:
        out.issue = "archive_unconfirmed"
    except BatError as exc:
        if isinstance(exc, InvokeError) and _CHANGED in str(exc):
            raise
        out.issue = "archive_unconfirmed"
    out.remaining = max(0, budget.rows)
    out.full = out.remaining >= ROW_LIMIT - (total - head)
    order = sorted(out.rows, reverse=True)
    if out.base is not None:
        # Details next to the indexed span extend it, nearest first. Rows inside the
        # span were indexed by an earlier read and come last.
        low, high = out.base
        order = ([i for i in reversed(order) if i >= high] + [i for i in order if i < low]
                 + [i for i in order if low <= i < high])
    for index in order:
        row = out.rows[index]
        if not preview(row) or is_tool(row) or index in history.tried:
            continue
        try:
            full = await _detail(client, sid, key, index, row, detail_budget)
        except BatError as exc:
            if isinstance(exc, InvokeError) and _CHANGED in str(exc):
                raise
            full = None
        if full is not None:
            out.rows[index] = full


async def read(
    client: BatClient, sid: str, *,
    need: Callable[[History], bool] = lambda h: True,
    details: Callable[[History], Iterable[dict]] = lambda h: reversed(h.rows),
    offset: int = 0, limit: int = ROW_LIMIT,
    index: bool = False, span: Span | None = None,
) -> History:
    """Read one version. Only a stale cursor permits one fresh state request.

    With ``index``, also collect the rows the reading index lacks on a paged host,
    within a separate page and row budget (see ``_index``).
    """
    budget = _Budget(rows=limit)
    index_budget = _Budget()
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
                        history.tried.add(history.before + pos)
                        answered = True
                        try:
                            full = await _detail(client, sid, history.key, history.before + pos, row, budget)
                        except BatError as exc:
                            if isinstance(exc, InvokeError) and _CHANGED in str(exc):
                                raise
                            # A lost connection or timeout says nothing about the row.
                            full, answered = None, isinstance(exc, InvokeError)
                        if full is not None:
                            rows[pos] = full
                        elif answered and budget.chunks and budget.remaining:
                            history.failed.add(history.before + pos)
            if index and history.key and history.windowed and history.issue in (None, "archive_budget"):
                await _index(client, sid, history, span, index_budget, budget)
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


async def beginning(client, sid, recent, *, archive_checked=True, found=None):
    """Resolve a snapshot's first user turn only within its original version.

    Reads upward from the oldest page with the snapshot's page key, so a long session
    needs only its first pages. Stops at the first row ``found`` accepts.
    """
    if not recent or "remotePage" not in recent[0]:
        return recent
    marker = recent[0]["remotePage"]
    if not archive_checked or not _marker(marker):
        return []
    found = found or (lambda row: row.get("role") == "user")
    key, total = marker["key"], marker["total"]
    budget, rows, ids = _Budget(), {}, {}
    oldest: list[dict] = []
    try:
        for start in range(0, total, PAGE_ROWS):
            end = min(total, start + PAGE_ROWS)
            if not await _fill(client, sid, key, start, end, {}, rows, ids, budget):
                return []
            for index in range(start, end):
                row = rows[index]
                if row.get("role") == "user" and preview(row):
                    row = await _detail(client, sid, key, index, row, budget) or row
                oldest.append(row)
                if found(row):
                    return _clipped(oldest)
    except (BatError, _Unconfirmed):
        return []
    return _clipped(oldest)


def _clipped(rows):
    for row in rows:
        if preview(row):
            _clip_preview(row)
    return rows
