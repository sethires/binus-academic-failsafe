"""Check backup and application restoration using private disposable fixtures."""

from pathlib import Path
import runpy
import sqlite3
import tempfile
import unittest
from unittest.mock import Mock, patch

from test_calendar import Base, NOW, cs
from binus_failsafe.database import database
from binus_failsafe.dashboard_data import records


snapshot = runpy.run_path(str(Path(__file__).resolve().parents[1] / "scripts" / "backup_state.py"))["snapshot"]


class BackupRestore(Base):
    def test_restore_keeps_committed_application_state_and_stays_offline(self):
        self.schedule_all()
        with self.db:
            self.db.execute("""INSERT INTO telegram_outbox(event,body,sent) VALUES('fixture-pending','Synthetic reminder',0)""")
        source = Path(self.db.execute("PRAGMA database_list").fetchone()[2])
        self.db.execute("PRAGMA journal_mode=WAL").fetchone()
        self.db.execute("UPDATE calendar_prefs SET value='ignored'")
        self.db.execute("INSERT INTO calendar_prefs(key,value) VALUES('uncommitted','1')")
        destination = self.root / "backup.sqlite3"
        snapshot(source, destination)
        restore = self.root / "restored" / "db" / "academic.sqlite3"
        restore.parent.mkdir(parents=True)
        snapshot(destination, restore)
        with database(restore) as db, \
                patch("binus_failsafe.telegram_api.credential", side_effect=AssertionError("No live credentials")), \
                patch("binus_failsafe.scheduler.native", side_effect=AssertionError("No scheduler activity")):
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            self.assertIsNone(db.execute("PRAGMA foreign_key_check").fetchone())
            self.assertEqual(len(cs.items(db)), 3)
            self.assertEqual(db.execute("SELECT sent FROM telegram_outbox WHERE event='fixture-pending'").fetchone()[0], 0)
            self.assertIsNone(db.execute("SELECT 1 FROM calendar_prefs WHERE key='uncommitted'").fetchone())
            self.assertTrue(records(db, NOW)["Upcoming"])
            no_calendar = Mock(side_effect=AssertionError("No live Google calls"))
            self.assertIsNone(cs.process(db, no_calendar, lambda: NOW))
            no_calendar.assert_not_called()
        self.db.rollback()
        with self.assertRaises(FileExistsError):
            snapshot(source, destination)


class BackupFailure(unittest.TestCase):
    def test_corrupt_source_leaves_no_published_backup(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "damaged.sqlite3"
            source.write_bytes(b"not a database")
            with self.assertRaises(sqlite3.DatabaseError):
                snapshot(source, Path(folder) / "backup.sqlite3")
            self.assertEqual(list(Path(folder).iterdir()), [source])
