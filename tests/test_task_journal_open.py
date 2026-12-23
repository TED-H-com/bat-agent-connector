"""Opening a journal: its schema work runs under the write lock, in one transaction."""
from __future__ import annotations

import multiprocessing as mp
import shutil
import sqlite3
import struct
import threading
from contextlib import closing

import pytest

from bat_agent_connector import session_reading
from bat_agent_connector.task_journal import LATEST_DATA_STEP, Journal

# Columns that an open adds to a journal written by an earlier release.
ADDED = (
    *(("tasks", name) for name in (
        "verification_tree", "review_commit", "review_tree", "review_marker", "lead_agent", "pm_provider",
        "base_branch", "base_commit", "external_worktree_path", "external_branch", "session_replacements",
        "verification_failures", "verifying_started_at", "progress_at", "parent_task_id", "continuation",
        "context_refs", "controller_authority", "task_path")),
    *(("integration_receipts", name) for name in (
        "remerge_stat", "resolver_operation_id", "resolver_session_id", "repair_worktree", "repair_branch")),
    ("operations", "uncertain_tries"), ("operation_steps", "effects"), ("commands", "controller_authority"),
    ("capabilities", "command_id"), ("routing", "jev_backend"),
)
REPEATS = 8


def columns(db, table):
    return [row[1] for row in db.execute(f"PRAGMA table_info({table})")]  # noqa: S608 - fixed test names


def older_journal(path):
    """A journal as an earlier release left it: data step 0, the retired outbox column, no added columns."""
    with closing(Journal(path)) as journal:
        journal.submit(project="p", host="h1", workspace="w", original_words="Keep these words",
                       acceptance="preserved", idempotency_key="older-journal")
        for table, column in ADDED:
            journal.db.execute(f"ALTER TABLE {table} DROP COLUMN {column}")  # noqa: S608 - fixed test names
        journal.db.execute("ALTER TABLE events ADD COLUMN discord_status TEXT NOT NULL DEFAULT 'pending'")
        journal.db.execute("PRAGMA user_version=0")
    return path


def wal_commits(path):
    """Commit frames in the journal's WAL since it was last reset (SQLite WAL file format)."""
    data = path.with_name(path.name + "-wal").read_bytes()
    page_size, salts = struct.unpack(">I", data[8:12])[0], data[16:24]
    commits, offset = 0, 32
    while offset + 24 + page_size <= len(data) and data[offset + 8:offset + 16] == salts:
        commits += struct.unpack(">I", data[offset + 4:offset + 8])[0] != 0
        offset += 24 + page_size
    return commits


def test_column_step_sees_a_column_committed_while_it_waited(tmp_path):
    journal = Journal(tmp_path / "journal.db")
    try:
        journal.db.execute("ALTER TABLE routing DROP COLUMN jev_backend")  # the shape an earlier release wrote
        held, asked, failures, commit_after_request = threading.Event(), threading.Event(), [], []

        def other_process():
            try:
                with closing(sqlite3.connect(journal.path, isolation_level=None)) as other:
                    other.execute("BEGIN IMMEDIATE")
                    other.execute("ALTER TABLE routing ADD COLUMN jev_backend TEXT")
                    held.set()
                    asked.wait(timeout=60)  # bounded; only the duration depends on it
                    commit_after_request.append(asked.is_set())
                    other.execute("COMMIT")
            except Exception as exc:  # noqa: BLE001 - reported below
                failures.append(exc)
                held.set()

        def trace(sql):
            # The step now needs the write lock; whatever it read before is what it acts on.
            if sql.split(maxsplit=1)[0].upper() not in {"PRAGMA", "SELECT"}:
                asked.set()

        holder = threading.Thread(target=other_process)
        holder.start()
        held.wait(timeout=60)
        assert not failures
        journal.db.set_trace_callback(trace)
        try:
            journal._add_missing_columns()
        finally:
            journal.db.set_trace_callback(None)
            asked.set()
            holder.join(timeout=60)
        assert commit_after_request == [True] and not failures
        assert columns(journal.db, "routing").count("jev_backend") == 1
    finally:
        journal.close()


def _open_each(paths, barrier, results):
    for path in paths:
        barrier.wait(timeout=120)
        try:
            Journal(path).close()
        except Exception as exc:  # noqa: BLE001 - reported to the test
            results.put(f"{type(exc).__name__}: {exc}")
        else:
            results.put("opened")


def test_two_processes_open_the_same_older_journal_at_once(tmp_path):
    template = older_journal(tmp_path / "template.db")
    paths = []
    for i in range(REPEATS):
        paths.append(tmp_path / f"journal-{i}.db")
        shutil.copyfile(template, paths[-1])
    ctx = mp.get_context("spawn")
    barrier, results = ctx.Barrier(2), ctx.Queue()
    processes = [ctx.Process(target=_open_each, args=(paths, barrier, results)) for _ in range(2)]
    for process in processes:
        process.start()
    try:
        outcomes = [results.get(timeout=120) for _ in range(2 * REPEATS)]
    finally:
        for process in processes:
            process.join(timeout=60)
    assert [outcome for outcome in outcomes if outcome != "opened"] == []
    assert [process.exitcode for process in processes] == [0, 0]
    for path in paths:
        with closing(sqlite3.connect(path)) as db:
            assert db.execute("PRAGMA user_version").fetchone()[0] == LATEST_DATA_STEP
            for table, column in ADDED:
                assert columns(db, table).count(column) == 1
            assert "discord_status" not in columns(db, "events")
            assert db.execute("SELECT original_words FROM tasks").fetchall() == [("Keep these words",)]


@pytest.mark.parametrize("shape", ["new", "older"])
def test_an_open_writes_its_schema_in_one_commit(tmp_path, shape):
    path = tmp_path / "journal.db"
    if shape == "older":
        older_journal(path)
    with closing(Journal(path)):
        assert wal_commits(path) == 1


def test_a_failed_open_keeps_nothing_and_the_next_open_completes(tmp_path, monkeypatch):
    path = older_journal(tmp_path / "journal.db")

    def failing_last_step(journal):
        raise OSError("Synthetic failure in the last step of an open")

    journal = Journal.__new__(Journal)
    try:
        with monkeypatch.context() as patch:
            patch.setattr(session_reading, "schema", failing_last_step)
            with pytest.raises(OSError, match="last step of an open"):
                journal.__init__(path)
        assert not journal.db.in_transaction
    finally:
        if hasattr(journal, "db"):
            journal.close()
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 0
        assert not any(column in columns(db, table) for table, column in ADDED)
        assert "discord_status" in columns(db, "events")
    with closing(Journal(path)) as journal:
        assert journal.db.execute("PRAGMA user_version").fetchone()[0] == LATEST_DATA_STEP
        assert all(column in columns(journal.db, table) for table, column in ADDED)
        assert [tuple(row) for row in journal.db.execute("SELECT original_words FROM tasks")] == [("Keep these words",)]
