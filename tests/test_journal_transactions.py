"""Every journal-owned BEGIN ends even when entry or schema installation fails."""
import sqlite3

import pytest

from bat_agent_connector import cleanup, pm_work_input_idea
from bat_agent_connector import pm_source_history as history
from bat_agent_connector.api_v1 import ApiV1
from bat_agent_connector.task_daemon import TaskDaemon
from bat_agent_connector.task_journal import Journal
from tests.conftest import make_config


def test_schema_script_failure_rolls_back_its_partial_schema(tmp_path):
    path = tmp_path / 'incompatible-journal.sqlite'
    original = sqlite3.connect(path, isolation_level=None)
    original.execute('CREATE TABLE events(event_id INTEGER PRIMARY KEY)')
    original.close()
    journal = Journal.__new__(Journal)
    try:
        with pytest.raises(sqlite3.OperationalError, match='no such column: task_id') as failed:
            journal.__init__(path)
        connection = journal.db
        assert not connection.in_transaction
        assert not connection.execute("SELECT 1 FROM sqlite_schema WHERE name='tasks'").fetchone()
        # The exception retains the real initializer's preflight resource.
        # Inspect it without replacing sqlite3 or counting connect calls.
        reader = next(entry.frame.f_locals['reader'] for entry in failed.traceback
            if entry.frame.f_locals.get('self') is journal)
        assert reader is not connection
        with pytest.raises(sqlite3.ProgrammingError, match='closed'):
            reader.execute('SELECT 1')
        other = sqlite3.connect(path, isolation_level=None, timeout=0)
        try:
            other.execute('INSERT INTO events(event_id) VALUES(1)')
            assert connection.execute('SELECT event_id FROM events').fetchone()[0] == 1
            assert other.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()[0] == 0
        finally:
            other.close()
    finally:
        if hasattr(journal, 'db'):
            journal.close()


@pytest.mark.parametrize('nested', [False, True])
def test_journal_history_entry_failure_unwinds_only_its_transaction(tmp_path, monkeypatch, nested):
    journal = Journal(tmp_path / 'journal.sqlite')
    try:
        journal.db.execute('CREATE TABLE entry_probe(value INTEGER)')
        if nested:
            journal.db.execute('BEGIN')
            journal.db.execute('INSERT INTO entry_probe VALUES(1)')

        def unavailable(*args, **kwargs):
            raise OSError('Synthetic journal history entry failure')

        monkeypatch.setattr(history, 'begin_transaction', unavailable)
        with pytest.raises(OSError, match='journal history entry'):
            with journal.tx():
                pytest.fail('The entry hook must fail before the transaction body')
        assert journal.db.in_transaction is nested
        if nested:
            assert journal.db.execute('SELECT value FROM entry_probe').fetchone()[0] == 1
            with pytest.raises(sqlite3.OperationalError, match='no such savepoint'):
                journal.db.execute('RELEASE task_effect')
            journal.db.execute('COMMIT')
        journal.db.execute('INSERT INTO entry_probe VALUES(2)')
        other = sqlite3.connect(journal.path, isolation_level=None)
        try:
            assert other.execute('SELECT value FROM entry_probe ORDER BY value').fetchall() == (
                [(1,), (2,)] if nested else [(2,)])
        finally:
            other.close()
    finally:
        journal.close()


def test_module_installation_is_one_transaction(mock, tmp_path):
    daemon = TaskDaemon(make_config(mock), tmp_path / 'tasks.sqlite')
    daemon.ops  # the first use installs every module
    try:
        statements = []
        daemon.journal.db.set_trace_callback(statements.append)
        try:
            ApiV1(daemon)  # the pass a restart repeats over the journal it finds
        finally:
            daemon.journal.db.set_trace_callback(None)
        # The modules keep their own steps as savepoints; the pass commits once.
        assert statements.count('SAVEPOINT task_effect') == statements.count('RELEASE task_effect') > 50
        assert [s for s in statements if s.split()[0] in {'BEGIN', 'COMMIT', 'ROLLBACK'}] == ['BEGIN IMMEDIATE', 'COMMIT']
        assert not daemon.journal.db.in_transaction
    finally:
        daemon.journal.close()


def test_failed_module_installation_keeps_nothing_of_its_pass(mock, tmp_path, monkeypatch):
    daemon = TaskDaemon(make_config(mock), tmp_path / 'tasks.sqlite')
    daemon.ops
    try:
        def first(ops, _admin_token):
            with ops.journal.tx():
                ops.db.execute('CREATE TABLE installation_probe(value INTEGER)')

        def last(ops):
            assert ops.db.execute("SELECT 1 FROM sqlite_schema WHERE name='installation_probe'").fetchone()
            raise OSError('Synthetic module installation failure')

        with monkeypatch.context() as patch:
            patch.setattr(cleanup, 'install', first)
            patch.setattr(pm_work_input_idea, 'install', last)
            with pytest.raises(OSError, match='module installation'):
                ApiV1(daemon)
        assert not daemon.journal.db.in_transaction
        assert not daemon.journal.db.execute("SELECT 1 FROM sqlite_schema WHERE name='installation_probe'").fetchone()
        ApiV1(daemon)  # the next pass starts from the journal as it was
        assert not daemon.journal.db.in_transaction
    finally:
        daemon.journal.close()
