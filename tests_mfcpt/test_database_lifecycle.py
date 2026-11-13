"""Explicit SQLite closure tests, including a Windows-like deletion guard.

Connections stay strongly referenced until assertions finish. Passing cannot
depend on garbage collection or POSIX unlinking an open database file.
"""
import importlib.util
from pathlib import Path
import shutil
import sqlite3
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest import mock
import zipfile

APP_PATH = Path(__file__).resolve().parents[1] / "app_core.py"
spec = importlib.util.spec_from_file_location("mfcpt_database_lifecycle", APP_PATH)
app = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = app
spec.loader.exec_module(app)


class RetainedConnection(sqlite3.Connection):
    explicitly_closed = False
    close_calls = 0

    def close(self):
        self.explicitly_closed = True
        self.close_calls += 1
        return super().close()

    def backup(self, target, *args, **kwargs):
        if self.audit.backup_error:
            raise sqlite3.OperationalError("Injected SQLite backup failure")
        return super().backup(target, *args, **kwargs)


class ConnectionAudit:
    def __init__(self):
        self.original_connect = sqlite3.connect
        self.connections = []
        self.backup_error = False

    def connect(self, database, *args, **kwargs):
        kwargs["factory"] = RetainedConnection
        connection = self.original_connect(database, *args, **kwargs)
        connection.audit = self
        connection.database = str(database)
        self.connections.append(connection)
        return connection

    def close_remaining(self):
        # Failing tests still release their own resources before Windows
        # TemporaryDirectory cleanup; assertions already expose the leak.
        for connection in self.connections:
            if not connection.explicitly_closed:
                connection.close()


class DatabaseLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.audit = ConnectionAudit()
        self.connection_patch = mock.patch.object(app.sqlite3, "connect", side_effect=self.audit.connect)
        self.connection_patch.start()

    def tearDown(self):
        self.connection_patch.stop()
        self.audit.close_remaining()
        self.temp.cleanup()

    def raw_query(self, path, statement):
        connection = self.audit.original_connect(path)
        try:
            return connection.execute(statement).fetchall()
        finally:
            connection.close()

    def assert_all_closed(self, expected_count=None):
        if expected_count is not None:
            self.assertEqual(len(self.audit.connections), expected_count)
        self.assertTrue(self.audit.connections)
        for connection in self.audit.connections:
            self.assertTrue(connection.explicitly_closed, connection.database)
            self.assertEqual(connection.close_calls, 1, connection.database)
            with self.assertRaises(sqlite3.ProgrammingError):
                connection.execute("SELECT 1")

    def create_fixture_database(self, path):
        connection = self.audit.original_connect(path)
        try:
            connection.execute("CREATE TABLE measurement(value REAL)")
            connection.execute("INSERT INTO measurement VALUES (12.5)")
            connection.commit()
        finally:
            connection.close()

    def diagnostic_store(self):
        directory = self.root / "fixture-session"
        directory.mkdir()
        db_path = directory / "session.sqlite"
        self.create_fixture_database(db_path)
        (directory / "session.json").write_text('{"test": true}', encoding="utf-8")
        return SimpleNamespace(directory=directory, db_path=db_path, error="")

    def deletion_guard(self, observed):
        original_rmtree = shutil.rmtree

        def windows_like_rmtree(path, *args, **kwargs):
            observed.append([connection.explicitly_closed for connection in self.audit.connections])
            if any(not connection.explicitly_closed for connection in self.audit.connections):
                error = PermissionError(13, "Simulated Windows: SQLite file remains open", str(path))
                error.winerror = 32
                raise error
            return original_rmtree(path, *args, **kwargs)

        return windows_like_rmtree

    def test_transaction_commits_and_explicitly_closes_retained_connection(self):
        path = self.root / "commit.sqlite"
        with app.database_transaction(path) as connection:
            connection.execute("CREATE TABLE readings(value INTEGER)")
            connection.execute("INSERT INTO readings VALUES (7)")
            self.assertFalse(connection.explicitly_closed)
        self.assert_all_closed(expected_count=1)
        self.assertEqual(self.raw_query(path, "SELECT value FROM readings"), [(7,)])

    def test_transaction_rolls_back_body_exception_and_closes(self):
        path = self.root / "rollback.sqlite"
        with self.assertRaisesRegex(RuntimeError, "Injected body failure"):
            with app.database_transaction(path) as connection:
                connection.execute("CREATE TABLE readings(value INTEGER)")
                connection.execute("INSERT INTO readings VALUES (7)")
                raise RuntimeError("Injected body failure")
        self.assert_all_closed(expected_count=1)
        self.assertEqual(self.raw_query(path, "SELECT COUNT(*) FROM readings"), [(0,)])

    def test_transaction_commit_failure_still_rolls_back_and_closes(self):
        path = self.root / "commit-failure.sqlite"
        with self.assertRaises(sqlite3.IntegrityError):
            with app.database_transaction(path) as connection:
                connection.execute("PRAGMA foreign_keys=ON")
                connection.execute("CREATE TABLE parent(id INTEGER PRIMARY KEY)")
                connection.execute("CREATE TABLE child(parent_id INTEGER REFERENCES parent(id) "
                                   "DEFERRABLE INITIALLY DEFERRED)")
                # This succeeds inside the transaction and fails at COMMIT.
                connection.execute("INSERT INTO child VALUES (99)")
                self.assertEqual(connection.execute("SELECT COUNT(*) FROM child").fetchone(), (1,))
        self.assert_all_closed(expected_count=1)
        self.assertEqual(self.raw_query(path, "SELECT COUNT(*) FROM child"), [(0,)])

    def test_read_only_database_closes_even_when_reader_body_raises(self):
        path = self.root / "read.sqlite"
        self.create_fixture_database(path)
        with self.assertRaisesRegex(RuntimeError, "Injected reader failure"):
            with app.read_only_database(path) as connection:
                self.assertEqual(connection.execute("SELECT value FROM measurement").fetchone(), (12.5,))
                raise RuntimeError("Injected reader failure")
        self.assert_all_closed(expected_count=1)

    def test_diagnostics_closes_source_and_target_before_windows_like_cleanup(self):
        store = self.diagnostic_store()
        observed = []
        destination = self.root / "diagnostics.zip"
        with mock.patch.object(app.shutil, "rmtree", side_effect=self.deletion_guard(observed)), \
                mock.patch.object(app, "serial_ports", return_value=[]):
            result = app.diagnostics_archive(store, self.root, destination, {})
        self.assertEqual(result, destination)
        self.assertEqual(observed, [[True, True]])
        self.assert_all_closed(expected_count=2)
        self.assertFalse(list(self.root.glob("diagnostic_*")))
        with zipfile.ZipFile(destination) as archive:
            self.assertIn("session.sqlite", archive.namelist())
            restored = self.root / "restored.sqlite"
            restored.write_bytes(archive.read("session.sqlite"))
        self.assertEqual(self.raw_query(restored, "SELECT value FROM measurement"), [(12.5,)])

    def test_diagnostics_backup_failure_closes_both_connections_before_cleanup(self):
        store = self.diagnostic_store()
        observed = []
        self.audit.backup_error = True
        with mock.patch.object(app.shutil, "rmtree", side_effect=self.deletion_guard(observed)), \
                mock.patch.object(app, "serial_ports", return_value=[]):
            with self.assertRaisesRegex(sqlite3.OperationalError, "Injected SQLite backup failure"):
                app.diagnostics_archive(store, self.root, self.root / "failed-diagnostics.zip", {})
        self.assertEqual(observed, [[True, True]])
        self.assert_all_closed(expected_count=2)
        self.assertFalse(list(self.root.glob("diagnostic_*")))

    def test_writer_startup_timeout_cancels_and_joins_worker(self):
        original_event = threading.Event
        entered_connect = original_event()
        release_connect = original_event()
        events_created = []
        audit_connect = self.audit.connect

        class ReadyTimeoutEvent(original_event):
            timeout_calls = 0

            def wait(event_self, timeout=None):
                if timeout == 5:
                    event_self.timeout_calls += 1
                    if not entered_connect.wait(1):
                        raise AssertionError("SQLite worker did not reach the controlled connect")
                    release_connect.set()
                    return False
                return super().wait(timeout)

        def event_factory():
            # SessionStore creates failed, ready, closed, then stop_event.
            # Only ready has its five-second wait replaced.
            event = ReadyTimeoutEvent() if len(events_created) == 1 else original_event()
            events_created.append(event)
            return event

        def delayed_connect(database, *args, **kwargs):
            entered_connect.set()
            if not release_connect.wait(1):
                raise AssertionError("Controlled SQLite connect was not released")
            return audit_connect(database, *args, **kwargs)

        store = app.SessionStore.__new__(app.SessionStore)
        configs = [app.ChannelConfig(index=i, mfc_channel=i) for i in (1, 2, 3)]
        try:
            with mock.patch.object(app.threading, "Event", side_effect=event_factory), \
                    mock.patch.object(app.sqlite3, "connect", side_effect=delayed_connect):
                with self.assertRaisesRegex(app.ControlError, "Cannot create session database"):
                    store.__init__(self.root, configs, demo=True)
            self.assertEqual(events_created[1].timeout_calls, 1)
            self.assertTrue(store.stop_event.is_set())
            self.assertTrue(store.closed.is_set())
            self.assertFalse(store.thread.is_alive())
            self.assert_all_closed(expected_count=1)
        finally:
            release_connect.set()
            if hasattr(store, "thread"):
                store.stop_event.set()
                store.thread.join(3)
                self.assertFalse(store.thread.is_alive(), "Controlled writer must exit before tempfile cleanup")


if __name__ == "__main__":
    unittest.main(verbosity=2)
