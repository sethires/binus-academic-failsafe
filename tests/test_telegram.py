import copy
from datetime import datetime, timedelta
from hashlib import sha256
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from binus_failsafe import telegram
from binus_failsafe.database import database, store_snapshot
from binus_failsafe.discovery import WIB
from binus_failsafe.settings import load_settings
from binus_failsafe.telegram_api import Bot, Rejected, TelegramError, pair


class TelegramTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.dbpath = root / "db" / "academic.sqlite3"
        self.db = self.enterContext(database(self.dbpath))
        self.path = root / "test.pdf"
        self.path.write_bytes(b"%PDF-1.7\nowner original\n%%EOF")
        self.now = datetime(2026, 12, 2, 12, tzinfo=WIB)
        self.at = int(self.now.timestamp())
        self.config = load_settings()
        self.course = dict(class_id="c", period_id="p", period_code="p", title="Course", course_id="course",
                           course_code="C", component="LEC", section="A", url="https://lms.binus.ac.id/", sessions=[])
        self.task = dict(id="one", class_id="c", session_id=None, title="Exercise", category="Personal Assignment",
                         mode="individual", start=None, due=(self.now+timedelta(hours=1)).isoformat(),
                         raw_status="Not Started", status="not_started", restricted=False, assessment_list_url=self.course["url"])
        self.snapshot(self.now, [self.task])
        with self.db:
            self.db.execute("INSERT INTO telegram_account(id,owner,bot,history_seq) VALUES(1,123,456,1)")
            self.db.execute("UPDATE scheduler_state SET enabled=1")
        self.bot = Mock(id=456)
        self.bot.updates.return_value = []
        self.bot.document.return_value = dict(chat=dict(id=123,type="private"), message_id=18)
        self.backend = Mock()

    def snapshot(self, when, tasks):
        store_snapshot(self.db, dict(issues=[], observed_at=when.isoformat(), period="Odd",
                                     classes=[self.course], obligations=tasks))

    def run_poll(self, updates=(), now=None):
        self.bot.updates.return_value = updates
        telegram.poll(self.db, self.config, bot=self.bot, backend=self.backend, now=now or self.now)

    def test_deadline_change_and_summary_dedup_across_polls(self):
        self.run_poll()
        self.run_poll()
        self.snapshot(self.now+timedelta(seconds=1), [
            dict(self.task,due=(self.now+timedelta(hours=5)).isoformat()), dict(self.task,id="new",title="New task")])
        self.run_poll(now=self.now+timedelta(seconds=2))
        events = [r[0] for r in self.db.execute("SELECT event FROM telegram_outbox WHERE sent=1")]
        self.assertEqual(len([e for e in events if e.startswith("daily:")]), 1)
        self.assertEqual(len([e for e in events if e.startswith("change:")]), 2)
        self.assertTrue(any(e.endswith(":emergency") for e in events))
        self.assertTrue(any(e.endswith(":critical") for e in events))

    def test_unconfirmed_delivery_does_not_repeat_after_restart(self):
        with self.db:
            telegram.queue(self.db, "decision:xyz", "owner receipt")
        self.bot.call.side_effect = TelegramError("unknown delivery")
        with self.assertRaises(TelegramError):
            telegram.flush(self.db, self.bot, 123, self.backend)
        with database(self.dbpath) as reopened:
            telegram.flush(reopened, self.bot, 123, self.backend)
        self.assertEqual(self.bot.call.call_count, 1)
        self.assertEqual(self.db.execute("SELECT sent FROM telegram_outbox").fetchone()[0], 2)

    def test_unconfirmed_deadline_warning_is_retried(self):
        with self.db:
            telegram.queue(self.db, "deadline:1:critical", "due soon")
        self.bot.call.side_effect = [TelegramError("timeout"), {}]
        with self.assertRaises(TelegramError):
            telegram.flush(self.db, self.bot, 123, self.backend)
        self.assertEqual(self.db.execute("SELECT sent FROM telegram_outbox").fetchone()[0], 0)
        telegram.flush(self.db, self.bot, 123, self.backend)
        self.assertEqual(self.db.execute("SELECT sent FROM telegram_outbox").fetchone()[0], 1)

    def test_failing_event_does_not_block_later_events(self):
        with self.db:
            telegram.queue(self.db, "deadline:1:x:critical", "bad")
            telegram.queue(self.db, "deadline:2:x:high", "good")
        self.bot.call.side_effect = [Rejected("400"), {}]
        with self.assertRaises(Rejected):
            telegram.flush(self.db, self.bot, 123, self.backend)
        states = dict(self.db.execute("SELECT event,sent FROM telegram_outbox").fetchall())
        self.assertEqual(states, {"deadline:1:x:critical": 0, "deadline:2:x:high": 1})

    def test_explicit_api_rejection_retries(self):
        with self.db:
            telegram.queue(self.db, "one", "test")
        self.bot.call.side_effect = [Rejected("429"), {}]
        with self.assertRaises(Rejected):
            telegram.flush(self.db, self.bot, 123, self.backend)
        telegram.flush(self.db, self.bot, 123, self.backend)
        self.assertEqual(self.db.execute("SELECT sent FROM telegram_outbox").fetchone()[0], 1)

    def test_owner_commands_and_sync_are_idempotent(self):
        msg = {"update_id":7,"message":{"from":{"id":123},"chat":{"id":123,"type":"private"},"text":"/sync"}}
        stranger = copy.deepcopy(msg)
        stranger["update_id"] = 6
        stranger["message"]["from"]["id"] = 321
        self.run_poll([stranger, msg, msg])
        self.assertEqual(sum(c.args == ("RunAcademic",) for c in self.backend.call_args_list), 1)
        self.assertEqual(telegram.account(self.db)["offset"], 8)

    def test_unpaired_worker_does_nothing(self):
        with self.db:
            self.db.execute("DELETE FROM telegram_account")
        self.run_poll()
        self.bot.updates.assert_not_called()
        self.backend.assert_not_called()

    def test_pair_only_matching_private_challenge(self):
        with self.db:
            self.db.execute("DELETE FROM telegram_account")
        fake = Mock(id=456)
        fake.call.side_effect = [{"id":456,"username":"testbot","is_bot":True}, {}, {}]
        def start(uid, user, chat, text):
            return {"update_id":uid,"message":{"from":{"id":user},"chat":{"type":chat,"id":user},"text":text}}
        fake.updates.return_value = [start(1,2,"private","/start"), start(2,3,"group","/start test"),
                                     start(3,123,"private","/start test")]
        with patch("binus_failsafe.telegram_api.Bot",return_value=fake), patch("sys.stdin.isatty",return_value=True), \
             patch("binus_failsafe.telegram_api.getpass",return_value="fixture"), patch("builtins.print"), \
             patch("binus_failsafe.telegram_api.secrets.token_urlsafe",return_value="test"), \
             patch("binus_failsafe.telegram_api.credential") as vault:
            pair(self.db)
        self.assertEqual(telegram.account(self.db)["owner"],123)
        vault.assert_called_once_with("fixture")
