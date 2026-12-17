"""Scheduled virtual classes: stored schedules, dashboard rows and Telegram reminders."""
from datetime import datetime, timedelta
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from unittest.mock import Mock

from binus_failsafe import scheduler, telegram
from binus_failsafe.dashboard_data import records
from binus_failsafe.database import database, store_snapshot
from binus_failsafe.discovery import WIB
from binus_failsafe.priority import class_checkpoints, class_events
from binus_failsafe.settings import load_settings

DAY = datetime(2026, 12, 11, tzinfo=WIB)


def at(hour, minute=0, day=DAY):
    return day.replace(hour=hour, minute=minute)


class ClassEventTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.db = self.enterContext(database(root / "db" / "academic.sqlite3"))
        self.settings = load_settings()
        sessions = [dict(id=f"s{n}", number=str(n), end_raw="x", end_at=None) for n in range(1, 8)]
        self.course = dict(class_id="lab", period_id="p", period_code="P", title="Platform Development",
                           course_id="c", course_code="COSC", component="LAB", section="1",
                           url="https://lms.binus.ac.id/", sessions=sessions)
        self.attendance = dict(class_id="lab", id="att7", session_id=None, title="Session 7 - Virtual Class - LAB",
                               category="THEORY: Attendance", mode="individual", start=None,
                               due=at(18, 10).isoformat(), raw_status="Not Started", status="not_started",
                               restricted=False, assessment_list_url=self.course["url"])
        store_snapshot(self.db, dict(period="Odd", observed_at="2026-12-08T10:00:00+07:00", issues=[],
                                     classes=[self.course], obligations=[self.attendance]))
        self.schedule("s1", at(0), at(23, 59), "Online - OL")
        self.schedule("s3", at(0, day=DAY + timedelta(days=5)), at(23, 59, DAY + timedelta(days=5)), "Virtual Class - VC_2")
        self.schedule("s6", at(17, 20), at(18, 10), "Virtual Class - VC_3")
        self.schedule("s7", at(18, 11), at(19, 0), "Virtual Class - VC_3")

    def schedule(self, session, start, end, mode, status="Verified"):
        with self.db:
            self.db.execute("""UPDATE session_schedule SET start_at=?,end_at=?,delivery_mode=?,status=?,observed_at=?
                WHERE class_id='lab' AND session_id=?""", (start.isoformat(), end.isoformat(), mode, status,
                                                           "2026-12-08T10:00:00+07:00", session))

    def events(self, now):
        return class_events(self.db, now)

    def test_consecutive_sessions_form_one_event_and_self_paced_windows_are_left_out(self):
        found = self.events(at(8, day=DAY - timedelta(days=3)))
        self.assertEqual(len(found), 1)
        event = found[0]
        self.assertEqual((event["start"], event["end"]), (at(17, 20), at(19, 0)))
        self.assertEqual(event["label"], "Sessions 6\u20137")
        self.assertEqual(event["component"], "LAB")

    def test_whole_day_ended_and_timeless_sessions_are_not_events(self):
        self.assertEqual(self.events(at(19, 1)), [])
        with self.db:
            self.db.execute("UPDATE session_schedule SET start_at=NULL,end_at=NULL WHERE session_id='s2'")
        self.assertTrue(all(e["numbers"] != ["2"] for e in self.events(at(8))))

    def test_a_new_snapshot_does_not_make_classes_disappear_before_the_classroom_pass_reads_them_again(self):
        before = [e["key"] for e in self.events(at(8))]
        store_snapshot(self.db, dict(period="Odd", observed_at="2026-12-09T08:00:00+07:00", issues=[],
                                     classes=[self.course], obligations=[self.attendance]))
        self.assertEqual(self.db.execute("SELECT count(*) FROM session_schedule WHERE status='Verified'").fetchone()[0], 0)
        self.assertEqual([e["key"] for e in self.events(at(8))], before)

    def test_running_class_is_still_listed_until_it_ends(self):
        self.assertEqual(len(self.events(at(17, 30))), 1)
        self.assertEqual(len(self.events(at(18, 59))), 1)

    def queued(self, now):
        with self.db:
            self.db.execute("INSERT INTO telegram_account(id,owner,bot,history_seq) VALUES(1,123,456,1) "
                            "ON CONFLICT DO NOTHING")
            telegram.academic_events(self.db, self.settings, now)
        return dict(self.db.execute("SELECT event,body FROM telegram_outbox WHERE event LIKE 'class:%'").fetchall())

    def test_reminders_arrive_the_day_before_and_about_an_hour_before(self):
        self.assertEqual(self.queued(at(17, 0, DAY - timedelta(days=1))), {})
        day_before = self.queued(at(17, 30, DAY - timedelta(days=1)))
        self.assertEqual([k.rsplit(":", 1)[1] for k in day_before], ["day"])
        self.assertEqual(self.queued(at(17, 45, DAY - timedelta(days=1))).keys(), day_before.keys())
        self.assertEqual(self.queued(at(15, 0)).keys(), day_before.keys())  # still the same single day-before note
        hour = self.queued(at(16, 25))
        critical = [body for key, body in hour.items() if key.endswith(":hour")]
        self.assertEqual(len(critical), 1)
        self.assertIn("starts in 55 min", critical[0])
        self.assertIn("Sessions 6\u20137", critical[0])
        self.assertIn("17:20\u201319:00 WIB", critical[0])
        self.assertIn("not a submission deadline", critical[0])
        self.assertIn("last verified 08 Dec 10:00 WIB", critical[0])

    def stages(self, now):
        return sorted(k.rsplit(":", 1)[1] for k in self.queued(now))

    def test_ten_minute_reminder_and_stage_boundaries(self):
        self.assertEqual(self.stages(at(17, 11)), ["ten"])
        body = [b for k, b in self.queued(at(17, 14)).items() if k.endswith(":ten")][0]
        self.assertIn("starts in 6 min", body)
        self.assertEqual(self.stages(at(17, 20)), [])  # the class has started: nothing is offered or kept unsent

    def test_stages_follow_the_clock_without_duplicates_when_polled_every_five_minutes(self):
        sent = []
        for minutes in range(-24 * 60 - 20, 0, 5):
            now = at(17, 20) + timedelta(minutes=minutes)
            for key in self.queued(now):
                if key not in sent:
                    sent.append(key)
                    with self.db:
                        self.db.execute("UPDATE telegram_outbox SET sent=1 WHERE event=?", (key,))
        self.assertEqual([k.rsplit(":", 1)[1] for k in sent], ["day", "hour", "ten"])
        with self.db:
            self.db.execute("DELETE FROM telegram_outbox")
        first = {}
        # timing: the hour note appears at the first poll at or inside 60 minutes, the ten-minute note inside 10
        for minutes in range(-70, 0, 5):
            for key in self.queued(at(17, 20) + timedelta(minutes=minutes)):
                first.setdefault(key.rsplit(":", 1)[1], minutes)
        self.assertEqual((first["hour"], first["ten"]), (-60, -10))

    def test_a_laptop_back_late_gets_only_the_current_reminder(self):
        # nothing was polled for a day; waking nine minutes before the class must not replay the day and hour notes
        self.assertEqual(self.stages(at(17, 11)), ["ten"])
        # woken after the class began: nothing at all
        with self.db:
            self.db.execute("DELETE FROM telegram_outbox")
        self.assertEqual(self.stages(at(17, 25)), [])

    def test_sent_reminder_is_not_repeated_and_unsent_one_disappears_after_the_class_starts(self):
        self.queued(at(17, 30, DAY - timedelta(days=1)))
        with self.db:
            self.db.execute("UPDATE telegram_outbox SET sent=1 WHERE event LIKE 'class:%:day'")
        self.queued(at(17, 50, DAY - timedelta(days=1)))
        self.assertEqual(self.db.execute("SELECT count(*) FROM telegram_outbox WHERE event LIKE 'class:%:day'").fetchone()[0], 1)
        self.assertTrue([k for k in self.queued(at(16, 30)) if k.endswith(":hour")])
        after_start = self.queued(at(17, 21))
        self.assertFalse([k for k in after_start if k.endswith(":hour")])
        self.assertEqual([k.rsplit(":", 1)[1] for k in after_start], ["day"])  # the sent one stays on record

    def test_changed_schedule_creates_a_new_reminder_for_the_new_time(self):
        self.queued(at(16, 25))
        self.schedule("s6", at(19, 20), at(20, 10), "Virtual Class - VC_3")
        self.schedule("s7", at(20, 11), at(21, 0), "Virtual Class - VC_3")
        self.assertFalse([k for k in self.queued(at(16, 40)) if k.endswith(":hour")])
        self.assertTrue([k for k in self.queued(at(18, 30)) if "T19:20" in k])

    def test_commands_and_daily_summary_list_classes_apart_from_deadlines(self):
        today = telegram.summary(self.db, at(8), self.settings, "/today")
        self.assertIn("Class Fri 11 Dec 17:20\u201319:00 WIB", today)
        self.assertIn("scheduled attendance", today)
        self.assertIn("Class Fri 11 Dec", telegram.summary(self.db, at(8, day=DAY - timedelta(days=2)), self.settings, "/upcoming"))
        self.assertNotIn("Class ", telegram.summary(self.db, at(8, day=DAY + timedelta(days=1)), self.settings, "/today"))

    def test_attendance_assessment_is_replaced_by_the_class_while_it_is_upcoming(self):
        up = records(self.db, at(8))["Upcoming"]
        kinds = [(e.values[2], e.values[1]) for e in up]
        self.assertIn(("Virtual class", "Sessions 6\u20137 \u00b7 virtual class"), kinds)
        self.assertNotIn("Session 7 - Virtual Class - LAB", [e.values[1] for e in up])
        self.queued(at(17, 30, DAY - timedelta(days=1)))
        self.assertFalse([k for k in self.db.execute("SELECT event FROM telegram_outbox WHERE event LIKE 'deadline:%'")])
        # once the class is over the attendance item is an ordinary overdue obligation again
        after = records(self.db, at(19, 30))["Upcoming"]
        self.assertIn("Session 7 - Virtual Class - LAB", [e.values[1] for e in after])

    def test_dashboard_row_is_labelled_and_sorted_with_its_urgency(self):
        row = next(e for e in records(self.db, at(8))["Upcoming"] if e.values[2] == "Virtual class")
        self.assertEqual(row.tier, "urgent")
        self.assertEqual(row.values[0], "11 Dec, 17:20\u201319:00 \u00b7 in 9 h")
        self.assertEqual((row.values[4], row.values[5]), ("Not on Calendar", "Class list"))
        self.assertIn("not a submission deadline", row.detail)
        running = next(e for e in records(self.db, at(17, 40))["Upcoming"] if e.values[2] == "Virtual class")
        self.assertEqual(running.values[0], "Now \u00b7 until 19:00")


if __name__ == "__main__":
    unittest.main()


class SchedulerAndHealthTests(unittest.TestCase):
    setUp = ClassEventTests.setUp
    schedule = ClassEventTests.schedule
    queued = ClassEventTests.queued
    stages = ClassEventTests.stages

    """Class checkpoints, urgent load override, daily summary honesty, notification recovery and failure alerts."""

    def sync_at(self, when):
        store_snapshot(self.db, dict(period="Odd", observed_at=when.isoformat(), issues=[],
                                     classes=[self.course], obligations=[self.attendance]))
        with self.db:
            self.db.execute("UPDATE sync_runs SET material_status='complete'")
            self.db.execute("UPDATE scheduler_state SET needs_sync=0")
            self.db.execute("UPDATE session_schedule SET observed_at=? WHERE class_id='lab'", (when.isoformat(),))

    def test_class_schedule_is_confirmed_ninety_minutes_before_when_the_last_sync_is_old(self):
        self.sync_at(at(12, 15))  # after the 12:10 assignment checkpoint, so only the class point is left
        reason, alarm, _ = scheduler.schedule(self.db, at(12, 20), self.settings.schedule)
        self.assertEqual((reason, alarm), (None, at(15, 50)))
        self.assertIsNone(scheduler.schedule(self.db, at(15, 40), self.settings.schedule)[0])
        self.assertEqual(scheduler.schedule(self.db, at(15, 55), self.settings.schedule)[0], "class schedule verification")

    def test_a_recent_sync_already_confirms_the_schedule(self):
        self.sync_at(at(14, 0))
        self.assertIsNone(scheduler.schedule(self.db, at(15, 55), self.settings.schedule)[0])

    def test_missed_class_checkpoint_is_recovered_when_the_laptop_returns(self):
        self.sync_at(at(12, 15))
        # laptop was off through the 15:50 checkpoint and wakes at 16:30, before the class
        self.assertEqual(scheduler.schedule(self.db, at(16, 30), self.settings.schedule)[0], "class schedule verification")

    def test_a_checkpoint_just_before_the_daily_check_moves_to_the_daily_check(self):
        morning = dict(start=at(9, 20))
        later = dict(start=at(17, 20))
        noon = dict(start=at(10, 0))
        self.assertEqual(class_checkpoints([morning, later, noon], self.settings.schedule), [at(8, 0), at(8, 30), at(15, 50)])

    def test_imminent_class_overrides_load_deferral_but_a_distant_one_does_not(self):
        self.sync_at(at(8, 5))
        with self.db:
            self.db.execute("UPDATE scheduler_state SET enabled=1,needs_sync=1")
        busy = lambda config: True
        ran = []
        def refresh():
            ran.append(1)
            return 0
        self.assertEqual(scheduler.dispatch(self.db, self.settings.schedule, refresh, clock=lambda: at(10, 0),
                                            backend=Mock(), busy=busy), 0)
        self.assertEqual(ran, [])  # nothing is imminent: deferred
        self.assertEqual(self.db.execute("SELECT last_result FROM scheduler_state").fetchone()[0], "load deferred")
        scheduler.dispatch(self.db, self.settings.schedule, refresh, clock=lambda: at(11, 30), backend=Mock(), busy=busy)
        self.assertEqual(ran, [1])  # the class is within six hours: no deferral

    def test_reminders_are_never_gated_by_load_deferral(self):
        import inspect
        self.assertNotIn("high_load", inspect.getsource(telegram.poll) + inspect.getsource(telegram.academic_events))

    def daily(self):
        return self.db.execute("SELECT event,body FROM telegram_outbox WHERE event LIKE 'daily:%'").fetchall()

    def test_daily_summary_is_marked_outdated_when_the_morning_sync_did_not_finish(self):
        self.queued(at(9, 0))
        self.assertEqual(self.daily(), [])  # still waiting for the morning sync
        self.queued(at(10, 30))
        (event, body), = self.daily()
        self.assertIn("Outdated", body)
        self.assertIn("08 Dec 10:00 WIB", body)
        self.sync_at(at(10, 40))
        self.queued(at(10, 45))
        (event, body), = self.daily()
        self.assertNotIn("Outdated", body)  # the unsent note updates once fresh data exists

    def test_a_returning_laptop_drops_notes_about_earlier_days_and_keeps_current_ones(self):
        with self.db:
            for key in ("daily:2026-12-09", "failure:2026-12-09:auth:1", "failure:2026-12-10:network:1", "partial:2026-12-08:1"):
                telegram.queue(self.db, key, key)
        self.queued(at(9, 0))
        left = sorted(r[0] for r in self.db.execute("SELECT event FROM telegram_outbox WHERE event NOT LIKE 'class:%' "
                                       "AND event NOT LIKE 'stale:%'"))
        self.assertEqual(left, ["failure:2026-12-10:network:1"])

    def test_class_reminder_survives_a_temporary_network_failure_and_does_not_block_others(self):
        self.queued(at(16, 25))
        with self.db:
            telegram.queue(self.db, "reply:1", "hello")
        bot = Mock()
        bot.call.side_effect = [telegram.TelegramError("timeout"), {}, {}, {}, {}]
        with self.assertRaises(telegram.TelegramError):
            telegram.flush(self.db, bot, 123, Mock())
        states = dict(self.db.execute("SELECT event,sent FROM telegram_outbox WHERE event NOT LIKE 'stale:%'").fetchall())
        self.assertEqual(sorted(states.values()), [0, 1, 1])  # class note, daily summary, reply
        self.assertEqual([v for k, v in states.items() if k.startswith("class:")], [0])
        telegram.flush(self.db, bot, 123, Mock())
        self.assertEqual(self.db.execute("SELECT count(*) FROM telegram_outbox WHERE sent!=1").fetchone()[0], 0)

    def test_a_reminder_left_unconfirmed_by_an_interrupted_send_is_offered_again_while_current(self):
        self.queued(at(16, 25))
        with self.db:
            self.db.execute("UPDATE telegram_outbox SET sent=2 WHERE event LIKE 'class:%'")  # the process died mid-send
        self.queued(at(16, 40))
        self.assertEqual(self.db.execute("SELECT sent FROM telegram_outbox WHERE event LIKE 'class:%:hour'").fetchone()[0], 0)
        with self.db:
            self.db.execute("UPDATE telegram_outbox SET sent=2 WHERE event LIKE 'class:%'")
        self.queued(at(17, 30))  # the class has begun: an obsolete unconfirmed note is not revived
        self.assertEqual(self.db.execute("SELECT sent FROM telegram_outbox WHERE event LIKE 'class:%:hour'").fetchone()[0], 2)

    def test_urgent_class_note_goes_before_older_routine_notes(self):
        with self.db:
            for number in range(25):
                telegram.queue(self.db, f"change:{number}", "routine")
        self.queued(at(16, 25))
        bot = Mock()
        telegram.flush(self.db, bot, 123, Mock())
        first = bot.call.call_args_list[0].kwargs["text"]
        self.assertIn("Virtual class starts in", first)

    def test_failure_alerts_tell_sign_in_network_and_unconfirmed_sessions_apart(self):
        verified = "08 Dec 10:00 WIB"
        cases = {"Discovery stopped: login_required.": "auth", "Discovery stopped: connection_or_service_error.": "network",
                 "Discovery stopped: unverified.": "unverified", "Discovery stopped: access_denied.": "denied",
                 "something else": "other"}
        for text, kind in cases.items():
            self.assertEqual(telegram.failure_notice(RuntimeError(text), 1, verified)[0], kind, text)
        self.assertEqual(telegram.failure_notice(TimeoutError("slow"), 1, verified)[0], "network")
        _, first = telegram.failure_notice(RuntimeError("Discovery stopped: unverified."), 1, verified)
        _, third = telegram.failure_notice(RuntimeError("Discovery stopped: unverified."), 3, verified)
        self.assertIn("Attempt 1.", first)
        self.assertIn("last verified 08 Dec 10:00 WIB", first)
        self.assertNotIn("Repeated failure", first)
        self.assertIn("Repeated failure: the data may be out of date.", third)
        self.assertIn("sign-in", telegram.failure_notice(RuntimeError("login_required"), 1, "")[1])
