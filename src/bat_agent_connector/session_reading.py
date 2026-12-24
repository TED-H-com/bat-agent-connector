"""Personal conversation receipts and positions over observed BAT message identities.

Only IDs and content digests are retained, never a second transcript. A receipt is
for one displayed revision; it cannot mark skipped messages or future edits read.

On a host that pages its history, the index also remembers the host's page key, the
contiguous span of host rows it has indexed and each message's host row. Rows keep their
numbers for the life of a page key, so a later read only adds rows outside the span.
These live in separate tables: an earlier release writes the original tables with
positional inserts, which an added column would break.
"""
from __future__ import annotations

import hashlib
import json
import re
import time
from collections import Counter

from . import dashboard_sync, live_history
from .operations import ActionDef, OpContext, OperationError
from .summarize import is_tool, summarize_message


def schema(journal):
    with journal.tx():
        journal.db.execute("""CREATE TABLE IF NOT EXISTS session_message_index (
            host TEXT NOT NULL, session_id TEXT NOT NULL, message_id TEXT NOT NULL,
            revision TEXT NOT NULL, page_offset INTEGER NOT NULL, active INTEGER NOT NULL,
            PRIMARY KEY(host,session_id,message_id))""")
        journal.db.execute("""CREATE TABLE IF NOT EXISTS session_message_versions (
            host TEXT NOT NULL, session_id TEXT NOT NULL, message_id TEXT NOT NULL,
            revision TEXT NOT NULL, PRIMARY KEY(host,session_id,message_id,revision))""")
        journal.db.execute("""CREATE TABLE IF NOT EXISTS session_reading_status (
            host TEXT NOT NULL, session_id TEXT NOT NULL, complete INTEGER NOT NULL,
            observed_at REAL NOT NULL, generation INTEGER NOT NULL, PRIMARY KEY(host,session_id))""")
        journal.db.execute("""CREATE TABLE IF NOT EXISTS session_reading_clock (
            singleton INTEGER PRIMARY KEY CHECK(singleton=1), generation INTEGER NOT NULL)""")
        journal.db.execute("INSERT OR IGNORE INTO session_reading_clock VALUES(1,0)")
        journal.db.execute("""CREATE TABLE IF NOT EXISTS session_message_reads (
            principal_id TEXT NOT NULL, host TEXT NOT NULL, session_id TEXT NOT NULL,
            message_id TEXT NOT NULL, revision TEXT NOT NULL, read_at REAL NOT NULL,
            PRIMARY KEY(principal_id,host,session_id,message_id,revision))""")
        journal.db.execute("""CREATE TABLE IF NOT EXISTS session_reading_positions (
            principal_id TEXT NOT NULL, host TEXT NOT NULL, session_id TEXT NOT NULL,
            message_id TEXT NOT NULL, revision TEXT NOT NULL, offset INTEGER NOT NULL,
            version INTEGER NOT NULL, saved_at REAL NOT NULL,
            PRIMARY KEY(principal_id,host,session_id))""")
        # Host rows [span_start, span_end) are indexed under page_key. archive is NULL until
        # the legacy archive before row 0 was read under this key.
        journal.db.execute("""CREATE TABLE IF NOT EXISTS session_reading_spans (
            host TEXT NOT NULL, session_id TEXT NOT NULL, page_key TEXT NOT NULL,
            span_start INTEGER NOT NULL, span_end INTEGER NOT NULL, archive TEXT,
            id_gap INTEGER NOT NULL, PRIMARY KEY(host,session_id))""")
        # Legacy archive rows precede row 0 and are numbered -1, -2, ... from the newest.
        journal.db.execute("""CREATE TABLE IF NOT EXISTS session_message_rows (
            host TEXT NOT NULL, session_id TEXT NOT NULL, message_id TEXT NOT NULL,
            host_row INTEGER NOT NULL, PRIMARY KEY(host,session_id,message_id))""")
        journal.db.execute("""CREATE INDEX IF NOT EXISTS session_message_rows_by_row
            ON session_message_rows(host,session_id,host_row)""")


def index_messages(messages, *, complete, include_tools=False, archive_reason=None,
                   source_positions=None):
    """Called with source messages, before the response's text/size truncation."""
    if any(live_history.preview(m) and not is_tool(m) for m in messages):
        complete = False
    archive_complete = bool(complete)
    visible = [summary for message in messages
               if not live_history.preview(message) and (summary := summarize_message(message, include_tools=False, max_chars=2**31)) is not None]
    counts = Counter(summary.get("id") for summary in visible if isinstance(summary.get("id"), str))
    # Tool details do not enter human read counts. They do occupy positions in
    # an include_tools page, so anchors need offsets for the requested view.
    offsets = {}
    offset = 0
    for message in reversed(messages):
        if is_tool(message):
            if include_tools:
                offset += 1
            continue
        if summarize_message(message, include_tools=False, max_chars=50) is not None:
            mid = message.get("id")
            if isinstance(mid, str):
                offsets[mid] = source_positions[id(message)] if source_positions else offset
            offset += 1
    index = []
    unindexed_count = 0
    for summary in reversed(visible):
        mid = summary.get("id")
        if not isinstance(mid, str) or not mid or len(mid) > 512 or counts[mid] != 1:
            complete = False
            unindexed_count += 1
            continue
        revision = hashlib.sha256(json.dumps(summary, sort_keys=True, ensure_ascii=False,
                                             separators=(",", ":")).encode()).hexdigest()
        index.append({"id": mid, "revision": revision, "page_offset": offsets[mid],
                      "text": summary["text"]})
    incomplete_reasons = []
    if not archive_complete:
        incomplete_reasons.append(archive_reason if archive_reason in ("archive_unconfirmed", "archive_budget")
                                  else "archive_unconfirmed")
    if unindexed_count > 0:
        incomplete_reasons.append("message_ids")
    result = {"messages": index, "complete": bool(complete), "incomplete_reasons": incomplete_reasons}
    if unindexed_count > 0:
        result["unindexed_count"] = unindexed_count
    return result


def runs(indices):
    """Contiguous [start, end) ranges of the given row numbers."""
    out: list[list[int]] = []
    for index in sorted(indices):
        if out and index == out[-1][1]:
            out[-1][1] = index + 1
        else:
            out.append([index, index + 1])
    return [(a, b) for a, b in out]


def merge_span(base, ranges, total):
    """The indexed span after adding ranges: the run holding the old span, else the newest run."""
    base = tuple(base) if base and base[0] < base[1] else None
    merged: list[tuple[int, int]] = []
    for a, b in sorted([tuple(r) for r in ranges if r[0] < r[1]] + ([base] if base else [])):
        if merged and a <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], b))
        else:
            merged.append((a, b))
    if base:
        return next(run for run in merged if run[0] <= base[0] < run[1])
    return next((run for run in merged if run[1] == total), max(merged, key=lambda run: run[1], default=None))


def span_status(span, total, archive, id_gap, issue):
    """Counts are exact once the span covers every host row and the archive before row 0."""
    if span == (0, total) and archive == "complete" and not id_gap and not issue:
        return True, []
    if issue:
        reason = "archive_budget" if issue == "archive_budget" else "archive_unconfirmed"
    elif span is None or span[1] < total:
        reason = "archive_unconfirmed"
    elif span[0] > 0 or archive is None:
        reason = "archive_budget"
    else:
        reason = archive if archive != "complete" else None
    reasons = [reason] if reason else []
    if id_gap:
        reasons.append("message_ids")
    return False, reasons


def stored_span(journal, host, sid):
    row = journal.db.execute("""SELECT page_key,span_start,span_end,archive,id_gap FROM session_reading_spans
        WHERE host=? AND session_id=?""", (host, sid)).fetchone()
    if not row:
        return None
    return {"key": row["page_key"], "start": row["span_start"], "end": row["span_end"],
            "archive": row["archive"], "id_gap": bool(row["id_gap"])}


def _upsert(db, host, sid, message, total=None):
    db.execute("""INSERT INTO session_message_index(host,session_id,message_id,revision,page_offset,active)
        VALUES(?,?,?,?,?,1) ON CONFLICT(host,session_id,message_id) DO UPDATE SET
        revision=excluded.revision,page_offset=excluded.page_offset,active=1""",
        (host, sid, message["id"], message["revision"], message["page_offset"]))
    if total is not None:
        db.execute("""INSERT INTO session_message_rows(host,session_id,message_id,host_row) VALUES(?,?,?,?)
            ON CONFLICT(host,session_id,message_id) DO UPDATE SET host_row=excluded.host_row""",
            (host, sid, message["id"], total - 1 - message["page_offset"]))


def _offsets(db, host, sid, total):
    # Keep page_offset's meaning, the distance from the newest row at the last observation,
    # for an earlier release reading this journal. Rows of an earlier key have no position.
    db.execute("""UPDATE session_message_index SET page_offset=COALESCE(? - 1 - (SELECT r.host_row
        FROM session_message_rows r WHERE r.host=session_message_index.host
        AND r.session_id=session_message_index.session_id AND r.message_id=session_message_index.message_id), -1)
        WHERE host=? AND session_id=?""", (total, host, sid))


def _record_span(db, host, sid, snapshot, current):
    """Merge one paged read into the stored span. Returns the reading state it leaves."""
    span = snapshot["span"]
    key, total = span["key"], span["total"]
    entries = snapshot["messages"] + snapshot.get("window", [])
    stored = db.execute("SELECT * FROM session_reading_spans WHERE host=? AND session_id=?", (host, sid)).fetchone()
    same = bool(stored and stored["page_key"] == key and stored["span_end"] <= total)
    state = {"complete": bool(snapshot["complete"]), "incomplete_reasons": list(snapshot["incomplete_reasons"]),
             "total": total, "recorded": same}
    ranges = [tuple(r) for r in span["ranges"]]
    if not current:
        return state
    if not ranges and not (same and span["base"] is not None):
        # The index read nothing contiguous; keep what the stored span knows.
        for message in entries:
            _upsert(db, host, sid, message, total if same else None)
        if same:
            _offsets(db, host, sid, total)
        return state
    if same:
        # More new rows than one read may take restart the span from the newest row.
        # Row numbers of this key stay valid, so recorded rows are kept.
        base = (stored["span_start"], stored["span_end"]) if span["base"] is not None else None
        archive, id_gap = stored["archive"], stored["id_gap"]
    else:
        # A new page key renumbers the history. Earlier row numbers no longer apply.
        db.execute("DELETE FROM session_message_rows WHERE host=? AND session_id=?", (host, sid))
        base, archive, id_gap = None, None, 0
    if span["archive_read"]:
        archive = span["archive"]
    id_gap = bool(id_gap or snapshot.get("unindexed_count"))
    # A message recorded inside a range read now, but not seen there now, has gone.
    seen = {total - 1 - m["page_offset"]: m["id"] for m in entries}
    ids = {m["id"] for m in entries}
    processed = ranges + ([(-span["archive_rows"], 0)] if span["archive_read"] else [])
    for a, b in processed:
        for row in db.execute("""SELECT message_id,host_row FROM session_message_rows
                WHERE host=? AND session_id=? AND host_row>=? AND host_row<?""", (host, sid, a, b)).fetchall():
            if seen.get(row["host_row"]) != row["message_id"]:
                db.execute("DELETE FROM session_message_rows WHERE host=? AND session_id=? AND message_id=?",
                           (host, sid, row["message_id"]))
                if row["message_id"] not in ids:
                    db.execute("UPDATE session_message_index SET active=0 WHERE host=? AND session_id=? AND message_id=?",
                               (host, sid, row["message_id"]))
    for message in entries:
        number = total - 1 - message["page_offset"]
        old = db.execute("SELECT host_row FROM session_message_rows WHERE host=? AND session_id=? AND message_id=?",
                         (host, sid, message["id"])).fetchone()
        if old is not None and old[0] != number:
            if number < 0 <= old[0]:
                continue  # The archive copy of a live row.
            if number >= 0 and old[0] >= 0:
                id_gap = True  # One ID at two host rows.
        _upsert(db, host, sid, message, total)
    new = merge_span(base, ranges, total)
    db.execute("""INSERT INTO session_reading_spans VALUES(?,?,?,?,?,?,?)
        ON CONFLICT(host,session_id) DO UPDATE SET page_key=excluded.page_key,span_start=excluded.span_start,
        span_end=excluded.span_end,archive=excluded.archive,id_gap=excluded.id_gap""",
        (host, sid, key, new[0], new[1], archive, int(id_gap)))
    _offsets(db, host, sid, total)
    complete, reasons = span_status(new, total, archive, id_gap, span["issue"])
    if complete:
        db.execute("""UPDATE session_message_index SET active=0 WHERE host=? AND session_id=? AND NOT EXISTS(
            SELECT 1 FROM session_message_rows r WHERE r.host=session_message_index.host
            AND r.session_id=session_message_index.session_id AND r.message_id=session_message_index.message_id)""",
            (host, sid))
    return {"complete": complete, "incomplete_reasons": reasons, "total": total, "recorded": True}


def _span_offset(db, host, sid, state, message_id):
    if not state or not state["recorded"]:
        return None
    row = db.execute("""SELECT r.host_row FROM session_message_rows r JOIN session_message_index i
        ON i.host=r.host AND i.session_id=r.session_id AND i.message_id=r.message_id AND i.active=1
        WHERE r.host=? AND r.session_id=? AND r.message_id=?""", (host, sid, message_id)).fetchone()
    return state["total"] - 1 - row[0] if row else None


def reading(journal, principal, host, sid):
    db = journal.db
    pid = dashboard_sync.identity(journal, principal)["principal_id"]
    status = db.execute("SELECT * FROM session_reading_status WHERE host=? AND session_id=?", (host, sid)).fetchone()
    counts = db.execute("""SELECT COUNT(*) AS known,
        COALESCE(SUM(NOT EXISTS(SELECT 1 FROM session_message_reads r
            WHERE r.principal_id=? AND r.host=i.host AND r.session_id=i.session_id
            AND r.message_id=i.message_id AND r.revision=i.revision)),0) AS unread
        FROM session_message_index i WHERE i.host=? AND i.session_id=? AND i.active=1""", (pid, host, sid)).fetchone()
    position = db.execute("""SELECT p.message_id,p.revision,p.offset,p.version,p.saved_at,i.page_offset
        FROM session_reading_positions p LEFT JOIN session_message_index i
        ON i.host=p.host AND i.session_id=p.session_id AND i.message_id=p.message_id AND i.active=1
        WHERE p.principal_id=? AND p.host=? AND p.session_id=?""", (pid, host, sid)).fetchone()
    return {"unread_count": counts["unread"] if status else None, "known_count": counts["known"],
            "complete": bool(status and status["complete"]), "observed_at": status["observed_at"] if status else None,
            "position": dict(position) if position else None}


def begin_observation(journal):
    # Reserve before network I/O. A delayed older request must not roll the index
    # back after another browser has already observed a newer message revision.
    with journal.tx():
        journal.db.execute("UPDATE session_reading_clock SET generation=generation+1 WHERE singleton=1")
        return journal.db.execute("SELECT generation FROM session_reading_clock WHERE singleton=1").fetchone()[0]


def observe(journal, principal, response, *, generation=None):
    snapshot = response.pop("_reading_index", None)
    host, sid = response["host"], response["session_id"]
    pid = dashboard_sync.identity(journal, principal)["principal_id"]
    paged = None
    if snapshot is not None:
        generation = begin_observation(journal) if generation is None else generation
        with journal.tx():
            previous = journal.db.execute("SELECT generation FROM session_reading_status WHERE host=? AND session_id=?", (host, sid)).fetchone()
            current = not previous or generation > previous["generation"]
            for message in snapshot["messages"] + snapshot.get("window", []):
                journal.db.execute("INSERT OR IGNORE INTO session_message_versions VALUES(?,?,?,?)",
                                   (host, sid, message["id"], message["revision"]))
            if "span" in snapshot:
                paged = _record_span(journal.db, host, sid, snapshot, current)
                complete = paged["complete"]
            else:
                complete = snapshot["complete"]
                if current and complete:
                    # A whole-session read leaves no page key to extend from.
                    journal.db.execute("DELETE FROM session_reading_spans WHERE host=? AND session_id=?", (host, sid))
                    journal.db.execute("DELETE FROM session_message_rows WHERE host=? AND session_id=?", (host, sid))
                    journal.db.execute("UPDATE session_message_index SET active=0 WHERE host=? AND session_id=?", (host, sid))
                # Offsets from a previous partial scan are no longer safe for restoration.
                elif current:
                    journal.db.execute("UPDATE session_message_index SET page_offset=-1 WHERE host=? AND session_id=?", (host, sid))
                for message in snapshot["messages"] if current else ():
                    _upsert(journal.db, host, sid, message)
            if current:
                journal.db.execute("""INSERT INTO session_reading_status VALUES(?,?,?,?,?)
                    ON CONFLICT(host,session_id) DO UPDATE SET complete=excluded.complete,
                    observed_at=excluded.observed_at,generation=excluded.generation""",
                    (host, sid, int(complete), time.time(), generation))
        indexed = {message["id"]: message for message in snapshot["messages"] + snapshot.get("window", [])}
        for message in response["messages"]:
            mid = message.get("id")
            source = indexed.get(mid) if isinstance(mid, str) else None
            if source and message.get("role") != "tool":
                marked = journal.db.execute("""SELECT 1 FROM session_message_reads
                    WHERE principal_id=? AND host=? AND session_id=? AND message_id=? AND revision=?""",
                    (pid, host, sid, source["id"], source["revision"])).fetchone()
                message["reading"] = {"revision": source["revision"], "unread": not bool(marked),
                                      "can_mark": message.get("text") == source["text"]}
    response["reading"] = reading(journal, principal, host, sid)
    if snapshot is not None:
        reasons = paged["incomplete_reasons"] if paged else snapshot.get("incomplete_reasons")
        response["reading"]["incomplete_reasons"] = list(reasons or [])
        if snapshot.get("unindexed_count"):
            response["reading"]["unindexed_count"] = int(snapshot["unindexed_count"])
    if snapshot is not None and response["reading"]["position"]:
        position = response["reading"]["position"]
        source = indexed.get(position["message_id"])
        # The page offset belongs to this response's include_tools mode, even
        # if a newer concurrent observer used a different transcript filter.
        # On a paged host it follows from the message's host row and this read's total.
        position["page_offset"] = source["page_offset"] if source else _span_offset(
            journal.db, host, sid, paged, position["message_id"])
    return response


def access(journal, principal, row):
    """Project objective inventory into this caller's mutation availability."""
    from . import controller_authority, registry
    from .errors import ResourceReadOnly

    row = dict(row)
    if row.get("api_access") == "managed" and row.get("host") and row.get("session_id"):
        try:
            with controller_authority.use(controller_authority.binding(journal.db, principal), journal):
                controller_authority.require_entry(registry.get(row["host"], row["session_id"]))
        except ResourceReadOnly as exc:
            row.update(api_access="read_only", read_only_code=exc.code, read_only_reason=str(exc))
    return row


def decorate(journal, principal, document):
    def personal(row):
        if not row.get("host") or not row.get("session_id"):
            return row
        row = {**row, "reading": reading(journal, principal, row["host"], row["session_id"])}
        # Inventory stores objective provenance, not the last browser's access.
        # Compute control availability per caller after reading shared inventory.
        return access(journal, principal, row)

    document = dict(document)
    for key in ("sessions", "work"):
        if key in document:
            document[key] = [personal(row) for row in document[key]]
    if document.get("session"):
        document["session"] = personal(document["session"])
    return document


def _invalid(message):
    raise OperationError("INVALID_READING", message, 422)


def _validate(ops, target, params, pre, *, position=False):
    if set(target) != {"host", "session_id"} or any(
            not isinstance(target[k], str) or not 1 <= len(target[k]) <= 512 for k in target):
        _invalid("reading requires an exact host and session ID")
    host, sid = target["host"], target["session_id"]
    if not ops.db.execute("SELECT 1 FROM session_reading_status WHERE host=? AND session_id=?", (host, sid)).fetchone():
        raise OperationError("READING_UNOBSERVED", "read this exact session before saving reading state", 409)
    if position:
        if set(params) != {"message_id", "revision", "offset"} or type(params["offset"]) is not int or abs(params["offset"]) > 100000:
            _invalid("position requires a displayed message revision and bounded pixel offset")
        if set(pre) != {"expected_version"} or type(pre["expected_version"]) is not int or pre["expected_version"] < 0:
            _invalid("position requires its last observed version")
        messages = [{k: params[k] for k in ("message_id", "revision")}]
    else:
        if set(params) != {"messages"} or pre or not isinstance(params["messages"], list) or not 1 <= len(params["messages"]) <= 100:
            _invalid("reading requires 1-100 displayed message revisions")
        messages = params["messages"]
    seen = set()
    for message in messages:
        if (not isinstance(message, dict) or set(message) != {"message_id", "revision"}
                or not isinstance(message["message_id"], str) or not 1 <= len(message["message_id"]) <= 512
                or not isinstance(message["revision"], str) or not re.fullmatch(r"[0-9a-f]{64}", message["revision"])):
            _invalid("invalid displayed message revision")
        key = (message["message_id"], message["revision"])
        if key in seen:
            _invalid("duplicate displayed message revision")
        seen.add(key)
        if not ops.db.execute("""SELECT 1 FROM session_message_versions
                WHERE host=? AND session_id=? AND message_id=? AND revision=?""", (host, sid, *key)).fetchone():
            raise OperationError("READING_UNOBSERVED", "this message revision has not been observed", 409)
    return host, sid, messages


def _admit(ops, principal, target, params, pre):
    _validate(ops, target, params, pre)
    return dashboard_sync.identity(ops.journal, principal)


def _admit_position(ops, principal, target, params, pre):
    _validate(ops, target, params, pre, position=True)
    return dashboard_sync.identity(ops.journal, principal)


def _authorize_existing(ops, principal, op, _verb):
    saved = (op.get("external_refs") or {}).get("admission_binding") or {}
    if {k: v for k, v in saved.items() if k not in {"controller_authority", "pm_lineage", "pm_source_roots"}} != dashboard_sync.identity(ops.journal, principal):
        raise OperationError("FORBIDDEN", "reading belongs to the original effective principal", 403)


def _binding(ctx):
    binding = ctx.admission_binding or {}
    metadata = ctx.service.db.execute("SELECT server_id FROM api_sync_metadata WHERE singleton=1").fetchone()
    if not binding.get("principal_id") or not metadata or metadata[0] != binding.get("server_id"):
        raise OperationError("READ_IDENTITY_CHANGED", "the original journal identity is unavailable", 409)
    return binding["principal_id"]


async def _run(ctx: OpContext):
    def mark():
        host, sid, messages = _validate(ctx.service, ctx.target, ctx.params, ctx.preconditions)
        pid = _binding(ctx)
        changed = False
        for message in messages:
            changed |= bool(ctx.service.db.execute("INSERT OR IGNORE INTO session_message_reads VALUES(?,?,?,?,?,?)",
                (pid, host, sid, message["message_id"], message["revision"], time.time())).rowcount)
        if changed:
            ctx.service.journal.api_event("session", f"{host}/{sid}", "session.read",
                {"operation_id": ctx.operation_id}, actor=ctx.actor)
        return {"host": host, "session_id": sid, "messages": messages}
    return ctx.effect("session_read", mark, request=ctx.params)


async def _position(ctx: OpContext):
    def save():
        host, sid, _ = _validate(ctx.service, ctx.target, ctx.params, ctx.preconditions, position=True)
        pid = _binding(ctx)
        old = ctx.service.db.execute("""SELECT version FROM session_reading_positions
            WHERE principal_id=? AND host=? AND session_id=?""", (pid, host, sid)).fetchone()
        version = old["version"] if old else 0
        if version != ctx.preconditions["expected_version"]:
            raise OperationError("READING_POSITION_CHANGED", "another entry saved a newer reading position; reload before saving", 409)
        params = ctx.params
        ctx.service.db.execute("""INSERT INTO session_reading_positions VALUES(?,?,?,?,?,?,?,?)
            ON CONFLICT(principal_id,host,session_id) DO UPDATE SET message_id=excluded.message_id,
            revision=excluded.revision,offset=excluded.offset,version=excluded.version,saved_at=excluded.saved_at""",
            (pid, host, sid, params["message_id"], params["revision"], params["offset"], version + 1, time.time()))
        ctx.service.journal.api_event("session", f"{host}/{sid}", "session.position",
            {"operation_id": ctx.operation_id}, actor=ctx.actor)
        return {"host": host, "session_id": sid, "version": version + 1}
    return ctx.effect("session_position", save, request=ctx.params)


ACTIONS = [
    ActionDef("session.read", "observe", "Mark explicitly displayed conversation revisions read", _run, _admit,
              target_keys=("host", "session_id"), authorize_existing=_authorize_existing),
    ActionDef("session.position", "observe", "Remember a personal conversation reading position", _position, _admit_position,
              target_keys=("host", "session_id"), authorize_existing=_authorize_existing),
]
