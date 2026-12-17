"""P1 reliability: a SQLite failure while recording transport health must never end Telegram polling."""
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from binus_failsafe import telegram, telegram_listener
from binus_failsafe.database import database
from binus_failsafe.discovery import WIB
from binus_failsafe.settings import load_settings
from binus_failsafe.telegram_api import TelegramError

NOW = datetime(2026, 12, 15, 9, 0, tzinfo=WIB)


class Broken:
    """A connection whose every statement fails like an unavailable database."""
    def __init__(self, error):
        self.error = error
        self.calls = 0

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, *args):
        self.calls += 1
        raise self.error


class RecordingFailureTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.root / "database" / "academic.sqlite3"
        self.db = self.enterContext(database(self.path))
        with self.db:
            self.db.execute("INSERT INTO telegram_account(id,owner,bot,offset,poll_seconds) VALUES(1,123,456,5,300)")
        self.log = self.root / "logs" / "telegram-transport-errors.log"
        patcher = patch.object(telegram, "TRANSPORT_LOG", self.log)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_unavailable_database_returns_false_and_leaves_a_diagnostic(self):
        broken = Broken(sqlite3.OperationalError("unable to open database file"))
        self.assertFalse(telegram.record_transport(broken, "listener", 456, NOW))
        self.assertEqual(broken.calls, 1)                       # not a lock: no retry
        line = self.log.read_text(encoding="utf-8")
        self.assertIn("OperationalError", line)
        self.assertIn("unable to open database file", line)

    def test_locked_database_is_retried_once_then_abandoned_without_raising(self):
        broken = Broken(sqlite3.OperationalError("database is locked"))
        pauses = []
        self.assertFalse(telegram.record_transport(broken, "poll", 456, NOW, sleep=pauses.append))
        self.assertEqual((broken.calls, pauses), (telegram.RECORD_ATTEMPTS, [telegram.RECORD_PAUSE]))
        self.assertEqual(len(self.log.read_text(encoding="utf-8").splitlines()), 1)

    def test_really_locked_file_database_does_not_raise_or_hang(self):
        self.db.commit()
        holder = sqlite3.connect(self.path, isolation_level=None)
        self.addCleanup(holder.close)
        holder.execute("BEGIN EXCLUSIVE")
        with closing(sqlite3.connect(self.path, timeout=0.05)) as blocked:
            started = datetime.now()
            self.assertFalse(telegram.record_transport(blocked, "listener", 456, NOW, sleep=lambda s: None))
            self.assertLess((datetime.now() - started).total_seconds(), 3)
        holder.execute("ROLLBACK")
        self.assertTrue(self.log.exists())

    def test_a_retry_that_succeeds_stores_the_observation(self):
        real = self.db
        class Flaky:
            attempts = 0
            def __enter__(self_inner):
                return self_inner
            def __exit__(self_inner, *exc):
                return False
            def execute(self_inner, *args):
                Flaky.attempts += 1
                if Flaky.attempts == 1:
                    raise sqlite3.OperationalError("database is locked")
                return real.execute(*args)
        self.assertTrue(telegram.record_transport(Flaky(), "listener", 456, NOW, birth=1.0, sleep=lambda s: None))
        self.assertEqual(real.execute("SELECT outcome FROM telegram_transport WHERE source='listener'").fetchone()[0], "ok")
        self.assertFalse(self.log.exists())

    def test_programming_errors_are_not_swallowed(self):
        with self.assertRaises(ValueError):
            telegram.record_transport(Broken(ValueError("bug")), "poll", 456, NOW)

    def test_diagnostic_file_stays_bounded_and_unwritable_log_never_raises(self):
        broken = Broken(sqlite3.DatabaseError("disk image is malformed"))
        for _ in range(telegram.TRANSPORT_LOG_LINES + 25):
            telegram.record_transport(broken, "poll", 456, NOW)
        self.assertEqual(len(self.log.read_text(encoding="utf-8").splitlines()), telegram.TRANSPORT_LOG_LINES)
        with patch.object(telegram, "TRANSPORT_LOG", self.root):          # a directory: writing fails with OSError
            self.assertFalse(telegram.record_transport(broken, "poll", 456, NOW))

    def test_a_failed_recording_never_reads_as_connected(self):
        telegram.record_transport(self.db, "poll", 456, NOW)
        self.assertEqual(telegram.transport_health(self.db, NOW + timedelta(seconds=30))[1], "Connected")
        later = NOW + timedelta(seconds=200)
        telegram.record_transport(Broken(sqlite3.OperationalError("database is locked")), "poll", 456, later, sleep=lambda s: None)
        label = telegram.transport_health(self.db, later + timedelta(seconds=5))
        self.assertEqual((label[0], label[1]), ("warn", "Health recording failing"))
        telegram.record_transport(self.db, "poll", 456, later + timedelta(seconds=10))
        self.assertEqual(telegram.transport_health(self.db, later + timedelta(seconds=11))[1], "Connected")
        old = NOW + telegram.timedelta(seconds=telegram.RECORD_FAILURE_WINDOW + 4000)
        self.assertNotEqual(telegram.transport_health(self.db, old)[1], "Connected")

    def test_unreadable_evidence_is_a_warning_not_a_crash(self):
        with self.db:
            self.db.execute("DROP TABLE telegram_transport")
        state = telegram.transport_health(self.db, NOW)
        self.assertEqual((state[0], state[1]), ("warn", "Transport evidence unreadable"))


class ListenerResilienceTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.root / "database" / "academic.sqlite3"
        with database(self.path) as db:
            with db:
                db.execute("INSERT INTO telegram_account(id,owner,bot,offset) VALUES(1,123,456,5)")
        self.config = load_settings()
        for target, value in ((telegram_listener, "DATA"), ):
            patcher = patch.object(target, value, self.root)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch.object(telegram, "TRANSPORT_LOG", self.root / "logs" / "e.log")
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_listener(self, batches, record):
        stop = threading.Event()
        bot = Mock(id=456)
        calls = []
        def updates(offset, wait=0):
            calls.append(offset)
            item = batches[min(len(calls), len(batches)) - 1]
            if len(calls) >= len(batches):
                stop.set()
            if isinstance(item, Exception):
                raise item
            return item
        bot.updates.side_effect = updates
        with patch.object(telegram_listener, "record_transport", record), \
                patch.object(telegram_listener, "process") as process:
            code = telegram_listener.serve(self.config, bot=bot, stop=stop, backend=Mock(), sleep=lambda s: None,
                                           clock=lambda: NOW)
        return code, calls, process

    def test_listener_keeps_polling_and_processing_when_health_recording_fails(self):
        failing = Mock(wraps=lambda db, *a, **k: telegram.record_transport(Broken(sqlite3.OperationalError("database is locked")),
                                                                        *a, sleep=lambda s: None, **k))
        update = {"update_id": 9, "message": {}}
        code, calls, process = self.run_listener([[update], [], TelegramError("net")], failing)
        self.assertEqual((code, len(calls)), (0, 3))
        process.assert_called_once()                        # the update was still handled
        self.assertGreaterEqual(failing.call_count, 3)

    def test_observe_failure_absorbs_connection_errors_and_notes_them(self):
        with patch.object(telegram_listener, "connect", side_effect=sqlite3.OperationalError("unable to open database file")), \
                patch.object(telegram_listener, "note_record_failure") as note:
            telegram_listener.observe_failure(456, TelegramError("net"), 1.0, lambda: NOW)
        note.assert_called_once()

    def test_observe_failure_records_the_failed_poll_normally(self):
        with patch.object(telegram_listener, "connect", lambda: sqlite3.connect(self.path)):
            telegram_listener.observe_failure(456, TelegramError("net"), 1.0, lambda: NOW)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT outcome FROM telegram_transport WHERE source='listener'").fetchone()[0], "failed")


if __name__ == "__main__":
    unittest.main()
