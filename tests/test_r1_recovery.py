"""Release 1: failure classification, bounded retry, stale-data escalation, listener resilience."""
from datetime import datetime, timedelta
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from binus_failsafe import scheduler, telegram, telegram_listener
from binus_failsafe.database import database, store_snapshot
from binus_failsafe.discovery import WIB
from binus_failsafe.settings import Schedule, load_settings


class PlaywrightTimeout(Exception):
    __module__ = "playwright._impl._errors"


class PlaywrightError(Exception):
    __module__ = "playwright._impl._errors"


class ClassificationTests(unittest.TestCase):
    def kind(self, exc):
        return telegram.failure_notice(exc, 1, "")[0]

    def test_page_timeout_is_not_reported_as_an_unreachable_site(self):
        exc = PlaywrightTimeout("Page.wait_for_url: Timeout 35000ms exceeded.")
        kind, message = telegram.failure_notice(exc, 1, "15 Dec 13:00 WIB")
        self.assertEqual(kind, "navigation")
        self.assertNotIn("could not be reached", message)
        self.assertIn("page operation timed out", message)
        self.assertEqual(self.kind(PlaywrightTimeout("Locator.click: Timeout 35000ms exceeded.")), "navigation")

    def test_every_failure_family_is_distinguished(self):
        self.assertEqual(self.kind(RuntimeError("login_required")), "auth")
        self.assertEqual(self.kind(RuntimeError("access_denied")), "denied")
        self.assertEqual(self.kind(PlaywrightError("Page.goto: net::ERR_INTERNET_DISCONNECTED")), "network")
        self.assertEqual(self.kind(OSError("offline")), "network")
        self.assertEqual(self.kind(PlaywrightError("Response.json: Protocol error (Network.getResponseBody)")), "browser")
        self.assertEqual(self.kind(RuntimeError("Discovery stopped: unverified.")), "unverified")
        self.assertEqual(self.kind(RuntimeError("something else")), "other")


class RetryPolicyTests(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "db" / "t.sqlite3"
        self.db = self.enterContext(database(self.path))
        self.now = datetime(2026, 12, 16, 20, 0, tzinfo=WIB)
        self.config = Schedule()
        self.backend = Mock()
        course = dict(class_id="c", period_id="p", period_code="p", title="Course", course_id="x",
                      course_code="C", component="LEC", section="A", url="https://lms.binus.ac.id/", sessions=[])
        run = store_snapshot(self.db, dict(issues=[], observed_at=(self.now - timedelta(days=2)).isoformat(),
                                           period="Odd", classes=[course], obligations=[]))
        with self.db:
            self.db.execute("UPDATE sync_runs SET material_status='complete' WHERE id=?", (run,))
            self.db.execute("UPDATE scheduler_state SET enabled=1,needs_sync=1 WHERE id=1")

    def run_failure(self, error):
        with self.assertRaises(type(error)):
            scheduler.dispatch(self.db, self.config, Mock(side_effect=error), clock=lambda: self.now,
                               backend=self.backend, busy=lambda c: False)

    def test_delays_are_ten_thirty_sixty_then_a_bounded_three_hours(self):
        self.assertEqual([scheduler.retry_delay(n) for n in range(1, 8)], [10, 30, 60, 180, 180, 180, 180])

    def test_sign_in_problem_does_not_hammer_bina_but_waits_for_the_daily_check(self):
        self.assertEqual(scheduler.retry_delay(1, RuntimeError("login_required")), 1440)
        self.assertEqual(scheduler.retry_delay(5, RuntimeError("access_denied")), 1440)

    def test_consecutive_failures_schedule_retries_without_a_long_gap(self):
        gaps = []
        for _ in range(6):
            self.run_failure(PlaywrightTimeout("Page.wait_for_url: Timeout 35000ms exceeded."))
            retry = datetime.fromisoformat(scheduler.state(self.db)["retry_at"])
            gaps.append(round((retry - self.now).total_seconds() / 60))
            self.now = retry
        self.assertEqual(gaps[:3], [10, 30, 60])
        self.assertTrue(all(gap <= 180 for gap in gaps), gaps)
        self.assertEqual(gaps[3:5], [180, 180])
        self.assertEqual(scheduler.state(self.db)["failures"], 6)

    def test_a_skipped_attempt_in_backoff_changes_nothing_and_is_not_a_success(self):
        self.run_failure(PlaywrightTimeout("Page.wait_for_url: Timeout 35000ms exceeded."))
        before = tuple(scheduler.state(self.db))
        runs = self.db.execute("SELECT count(*) FROM sync_runs").fetchone()[0]
        refresh = Mock()
        self.now += timedelta(minutes=1)
        self.assertEqual(scheduler.dispatch(self.db, self.config, refresh, clock=lambda: self.now,
                                            backend=self.backend, busy=lambda c: False), 0)
        refresh.assert_not_called()
        self.assertEqual(tuple(scheduler.state(self.db)), before)
        self.assertEqual(self.db.execute("SELECT count(*) FROM sync_runs").fetchone()[0], runs)
        self.assertEqual(scheduler.state(self.db)["last_result"], "failed")
        self.assertEqual(self.db.execute("SELECT count(*) FROM sync_attempt_log").fetchone()[0], 1)

    def test_a_manual_sync_recovers_and_clears_the_failure_count(self):
        for _ in range(4):
            self.run_failure(PlaywrightTimeout("Page.wait_for_url: Timeout 35000ms exceeded."))
            self.now = datetime.fromisoformat(scheduler.state(self.db)["retry_at"])
        def good():
            return 0
        self.assertEqual(scheduler.dispatch(self.db, self.config, good, manual=True, clock=lambda: self.now,
                                            backend=self.backend), 0)
        control = scheduler.state(self.db)
        self.assertEqual((control["failures"], control["last_result"], control["needs_sync"]), (0, "complete", 0))
        self.assertIsNone(control["retry_at"])


class StaleDataTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.db = self.enterContext(database(root / "db" / "t.sqlite3"))
        self.settings = load_settings()
        course = dict(class_id="c", period_id="p", period_code="p", title="Course", course_id="x",
                      course_code="C", component="LEC", section="A", url="https://lms.binus.ac.id/", sessions=[])
        self.verified = datetime(2026, 12, 15, 13, 0, tzinfo=WIB)
        store_snapshot(self.db, dict(issues=[], observed_at=self.verified.isoformat(), period="Odd",
                                     classes=[course], obligations=[]))
        with self.db:
            self.db.execute("INSERT INTO telegram_account(id,owner,bot,history_seq) VALUES(1,123,456,999)")

    def events(self, now):
        with self.db:
            telegram.academic_events(self.db, self.settings, now)
        return {row[0]: row[1] for row in self.db.execute("SELECT event,body FROM telegram_outbox WHERE event LIKE 'stale:%'")}

    def test_no_alert_within_a_day_of_the_last_verified_snapshot(self):
        self.assertEqual(self.events(self.verified + timedelta(hours=23, minutes=59)), {})

    def test_alert_after_a_day_is_deduplicated_and_repeats_only_each_further_day(self):
        first = self.events(self.verified + timedelta(hours=24, minutes=5))
        self.assertEqual(len(first), 1)
        body = next(iter(first.values()))
        self.assertIn("1 day old", body)
        self.assertIn("15 Dec 13:00 WIB", body)
        self.assertEqual(self.events(self.verified + timedelta(hours=30)), first)
        self.assertEqual(self.events(self.verified + timedelta(hours=40)), first)
        second = self.events(self.verified + timedelta(hours=49))
        self.assertEqual(len(second), 2)
        self.assertTrue(any("2 days old" in text for text in second.values()))

    def test_a_fresh_snapshot_ends_the_alerts(self):
        self.events(self.verified + timedelta(hours=26))
        course = dict(class_id="c", period_id="p", period_code="p", title="Course", course_id="x",
                      course_code="C", component="LEC", section="A", url="https://lms.binus.ac.id/", sessions=[])
        later = self.verified + timedelta(hours=27)
        store_snapshot(self.db, dict(issues=[], observed_at=later.isoformat(), period="Odd", classes=[course], obligations=[]))
        self.assertEqual(len(self.events(later + timedelta(hours=2))), 1)


class ListenerResilienceTests(unittest.TestCase):
    def test_a_locked_database_does_not_end_the_listener(self):
        stop = threading.Event()
        calls = {"n": 0}

        def connect():
            calls["n"] += 1
            if calls["n"] in (1, 5):
                return Mock()  # the start-up read and the final retirement
            if calls["n"] == 4:
                stop.set()
            raise sqlite3.OperationalError("database is locked")

        sleeps = []
        bot = Mock()
        bot.id = 456
        with patch.object(telegram_listener, "connect", connect), \
             patch.object(telegram_listener, "account", return_value={"bot": 456}), \
             patch.object(telegram_listener, "beat", return_value=1.0), \
             patch.object(telegram_listener, "retire"), \
             patch.object(telegram_listener, "publish_commands"), \
             patch.object(telegram_listener, "note_record_failure") as note:
            result = telegram_listener.serve(load_settings(), bot=bot, stop=stop, sleep=sleeps.append, watcher=False)
        self.assertEqual(result, 0)
        self.assertEqual(note.call_count, 3)
        self.assertEqual(len(sleeps), 3)


if __name__ == "__main__":
    unittest.main()
