"""Release 2: deadline events in the BINUS Calendar and the overdue section of the daily summary."""
from datetime import datetime, timedelta
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from binus_failsafe import calendar_deadlines as cd, calendar_sync as cs, google_auth, telegram
from binus_failsafe.database import database, store_snapshot
from binus_failsafe.discovery import WIB
from binus_failsafe.google_calendar import ApiError
from binus_failsafe.settings import load_settings

NOW = datetime(2026, 12, 17, 9, 0, tzinfo=WIB)
LMS = "https://lms.binus.ac.id/lms/course/k1/assessment/"


class FakeApi:
    def __init__(self):
        self.store, self.calls = {}, []

    def ensure_calendar(self, known):
        return (known, False) if known else ("cal1", True)

    def upsert(self, cal, eid, body):
        self.calls.append(("upsert", eid))
        verb = "updated" if eid in self.store else "created"
        self.store[eid] = dict(body, id=eid, status="confirmed")
        return verb

    def delete(self, cal, eid):
        self.calls.append(("delete", eid))
        event = self.store.get(eid)
        if not event or event["status"] == "cancelled":
            return "absent"
        event["status"] = "cancelled"
        return "deleted"

    def events(self, cal):
        return {k: v for k, v in self.store.items() if v["status"] != "cancelled"}

    def live(self):
        return self.events(None)


def task(id, title, due, status="not_started", category="Personal Assignment", restricted=False, session=None):
    raw = {"not_started": "Not Started", "in_progress": "In Progress", "completed": "Completed"}[status]
    return dict(id=id, class_id="k1", session_id=session, title=title, category=category, mode="individual", start=None,
                due=due.isoformat() if due else None, raw_status=raw, status=status, restricted=restricted,
                assessment_list_url=LMS)


class DeadlineBase(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.db = self.enterContext(database(root / "db" / "academic.sqlite3"))
        self.api = FakeApi()
        self.course = dict(class_id="k1", period_id="p", period_code="P", title="Specialized Platform Development",
                           course_id="c1", course_code="TEST1001001", component="LEC", section="1", url=LMS,
                           sessions=[dict(id="s7", number="7", end_raw="x", end_at=None)])
        with self.db:
            self.db.execute("UPDATE calendar_account SET status='ok',calendar_id='cal1'")
        self.tasks = [
            task("a", "Team Assignment 1", NOW + timedelta(days=3, hours=2)),
            task("q", "Quiz 1", NOW + timedelta(days=4), category="Quiz"),
            task("x", "Final Exam", NOW + timedelta(days=30, hours=1), status="in_progress", category="Exam"),
            task("d", "Done Assignment", NOW + timedelta(days=2), status="completed"),
            task("n", "Undated Assignment", None),
            task("p", "Past Assignment", NOW - timedelta(days=1)),
            task("r", "Restricted Quiz", NOW + timedelta(days=5), category="Quiz", restricted=True),
        ]
        self.run_id = self.snapshot(NOW - timedelta(hours=1), self.tasks)

    def snapshot(self, observed, tasks, status="complete"):
        run = store_snapshot(self.db, dict(issues=[], observed_at=observed.isoformat(), period="Odd",
                                           classes=[self.course], obligations=tasks))
        with self.db:
            self.db.execute("UPDATE sync_runs SET material_status=? WHERE id=?", (status, run))
        return run

    def reconcile(self, now=NOW):
        return cd.reconcile(self.db, self.api, "cal1", now)

    def stored(self):
        return {k: r for k, r in cs.items(self.db).items() if k.startswith(cd.PREFIX)}


class PlanAndEventTests(DeadlineBase):
    def test_preview_lists_only_verified_unfinished_dated_future_assessments(self):
        creates, updates, deletes, same = cd.plan(self.db, NOW)
        labels = sorted(label for _, label, _ in creates)
        self.assertEqual(labels, ["[BINUS due] TEST1001001 Final Exam", "[BINUS due] TEST1001001 Quiz 1",
                                  "[BINUS due] TEST1001001 Restricted Quiz (availability unconfirmed)",
                                  "[BINUS due] TEST1001001 Team Assignment 1"])
        self.assertEqual((updates, deletes, same), ([], [], []))
        self.assertIn("4 to create", cd.preview_text(self.db, NOW))
        self.assertEqual(self.api.calls, [])

    def test_events_keep_the_exact_deadline_zone_reminders_course_title_and_link(self):
        self.reconcile()
        event = next(e for e in self.api.live().values() if "Quiz 1" in e["summary"] and "Restricted" not in e["summary"])
        due = NOW + timedelta(days=4)
        self.assertEqual(event["start"], {"dateTime": due.isoformat(timespec="seconds"), "timeZone": "Asia/Jakarta"})
        self.assertEqual([r["minutes"] for r in event["reminders"]["overrides"]], [1440, 60])
        self.assertFalse(event["reminders"]["useDefault"])
        self.assertIn("Specialized Platform Development", event["description"])
        self.assertIn("Quiz 1", event["description"])
        self.assertIn(LMS, event["description"])
        self.assertEqual(event["extendedProperties"]["private"]["binus"], "1")
        restricted = next(e for e in self.api.live().values() if "Restricted" in e["summary"])
        self.assertIn("not confirmed", restricted["description"])

    def test_second_run_makes_no_calls_and_a_changed_deadline_updates_the_same_event(self):
        self.reconcile()
        self.assertEqual(len(self.api.live()), 4)
        self.api.calls.clear()
        self.assertTrue(all(r["status"] == "unchanged" for r in self.reconcile()))
        self.assertEqual(self.api.calls, [])
        moved = [dict(t, due=(NOW + timedelta(days=6)).isoformat()) if t["id"] == "a" else t for t in self.tasks]
        self.snapshot(NOW - timedelta(minutes=30), moved)
        results = self.reconcile()
        self.assertEqual([r["detail"] for r in results if r["status"] == "ok"], ["updated"])
        self.assertEqual(len(self.api.live()), 4)
        changed = next(e for e in self.api.live().values() if "Team Assignment 1" in e["summary"])
        self.assertTrue(changed["start"]["dateTime"].startswith((NOW + timedelta(days=6)).strftime("%Y-%m-%dT%H:%M")))


class SafetyTests(DeadlineBase):
    def test_completion_removes_only_the_managed_event_of_that_assessment(self):
        self.reconcile()
        foreign = {"summary": "My own appointment", "status": "confirmed"}
        self.api.store["manual"] = foreign
        done = [dict(t, status="completed", raw_status="Completed") if t["id"] == "a" else t for t in self.tasks]
        self.snapshot(NOW - timedelta(minutes=30), done)
        results = self.reconcile()
        self.assertEqual([r["status"] for r in results if r["status"] == "removed"], ["removed"])
        self.assertEqual(len(self.api.live()), 4)  # three assessments plus the manual event
        self.assertIs(self.api.store["manual"], foreign)
        self.assertEqual(foreign["status"], "confirmed")
        self.assertNotIn("deadline:k1:a:", self.stored())

    def test_an_assessment_missing_from_a_snapshot_is_never_deleted(self):
        self.reconcile()
        self.snapshot(NOW - timedelta(minutes=30), [t for t in self.tasks if t["id"] != "q"])
        self.api.calls.clear()
        self.reconcile()
        self.assertFalse([c for c in self.api.calls if c[0] == "delete"])
        self.assertEqual(len(self.api.live()), 4)

    def test_a_stale_snapshot_changes_nothing(self):
        self.reconcile()
        self.api.calls.clear()
        results = self.reconcile(NOW + timedelta(days=3))
        self.assertEqual([r["status"] for r in results], ["skipped"])
        self.assertEqual(self.api.calls, [])

    def test_a_partial_material_run_still_creates_deadlines_but_a_failed_one_has_no_snapshot(self):
        self.snapshot(NOW - timedelta(minutes=10), self.tasks, status="partial")
        self.assertEqual(len(cd.plan(self.db, NOW)[0]), 4)
        self.snapshot(NOW - timedelta(minutes=5), self.tasks, status="pending")
        self.assertIsNone(cd.plan(self.db, NOW))

    def test_class_reconciliation_never_removes_or_rewrites_deadline_events(self):
        self.reconcile()
        before = dict(self.stored())
        out = cs.reconcile(self.db, self.api, "cal1", cs.prefs(self.db), NOW, [], set())
        self.assertEqual(out, [])
        self.assertEqual(set(self.stored()), set(before))
        self.assertFalse([c for c in self.api.calls if c[0] == "delete"])

    def test_a_manually_deleted_deadline_event_is_recreated_and_other_errors_do_not_block_the_rest(self):
        self.reconcile()
        gone = next(k for k in self.api.store if k == cs.event_id("deadline:k1:q:"))
        self.api.store[gone]["status"] = "cancelled"
        cs.refresh(self.db, self.api, "cal1")
        results = cd.reconcile(self.db, self.api, "cal1", NOW)
        self.assertEqual([r["status"] for r in results if r["status"] == "ok"], ["ok"])
        self.assertEqual(len(self.api.live()), 4)

        original = self.api.upsert
        def refuse(cal, eid, body):
            if eid == cs.event_id("deadline:k1:a:"):
                raise ApiError("client", "Google Calendar rejected the request (HTTP 400): bad", 400)
            return original(cal, eid, body)
        self.api.upsert = refuse
        self.snapshot(NOW - timedelta(minutes=20), [dict(t, due=(NOW + timedelta(days=9)).isoformat())
                                                     if t["id"] in ("a", "x") else t for t in self.tasks])
        results = cd.reconcile(self.db, self.api, "cal1", NOW)
        self.assertEqual(sorted(r["status"] for r in results if r["status"] != "unchanged"), ["failed", "ok"])
        self.assertEqual(self.stored()["deadline:k1:a:"]["state"], "failed")


class QueueAndHealthTests(DeadlineBase):
    def test_disabled_until_the_owner_enables_it_then_queued_once_per_sync(self):
        self.assertFalse(cs.queue_deadlines_after_sync(self.db, NOW))
        cs.set_pref(self.db, "deadlines", 1)
        self.assertTrue(cs.queue_deadlines_after_sync(self.db, NOW))
        self.assertFalse(cs.queue_deadlines_after_sync(self.db, NOW))
        job = cs.process(self.db, lambda: self.api, lambda: NOW)
        self.assertEqual((job["kind"], job["state"]), ("deadlines", "done"))
        self.assertEqual(len(self.api.live()), 4)
        self.assertFalse(cs.queue_deadlines_after_sync(self.db, NOW))
        self.assertEqual(cs.prefs(self.db)["deadline_run"], self.run_id)

    def test_a_partial_sync_triggers_it_and_an_unauthorized_calendar_does_not(self):
        cs.set_pref(self.db, "deadlines", 1)
        run = self.snapshot(NOW - timedelta(minutes=5), self.tasks, status="partial")
        self.assertTrue(cs.queue_deadlines_after_sync(self.db, NOW))
        job = cs.process(self.db, lambda: self.api, lambda: NOW)
        self.assertEqual(job["state"], "done")
        self.assertEqual(cs.prefs(self.db)["deadline_run"], run)
        later = self.snapshot(NOW - timedelta(minutes=2), self.tasks)
        with self.db:
            self.db.execute("UPDATE calendar_account SET status='reauthorize'")
        self.assertFalse(cs.queue_deadlines_after_sync(self.db, NOW))
        self.assertNotEqual(cs.prefs(self.db)["deadline_run"], later)

    def test_token_health_reports_a_refused_refresh(self):
        def broken():
            raise google_auth.AuthError("reauthorize", "Authorization expired.")
        self.assertEqual(cd.token_health(self.db, lambda: Mock(request=Mock(side_effect=ApiError("auth", "Authorization expired.")))),
                         (False, "Authorization expired."))
        ok = cd.token_health(self.db, lambda: Mock(request=Mock(return_value=(200, {}))))
        self.assertTrue(ok[0])


class OverdueSummaryTests(DeadlineBase):
    def test_daily_summary_separates_open_manual_check_and_closed_items(self):
        past = NOW - timedelta(days=2)
        tasks = [task("o1", "Late Essay", past, session="s7"), task("o2", "Old Forum", past - timedelta(days=9)),
                 task("o3", "Closed Quiz", past, category="Quiz", restricted=True),
                 task("f", "Future", NOW + timedelta(days=2))]
        self.snapshot(NOW - timedelta(minutes=30), tasks)
        with self.db:
            self.db.execute("UPDATE session_availability SET state='Available',end_at=? WHERE session_id='s7'",
                            ((NOW + timedelta(days=1)).isoformat(),))
        block = telegram.overdue_block(self.db, NOW)
        self.assertIn("Open in the LMS", block)
        self.assertIn("Late Essay", block)
        self.assertIn("Needs a manual LMS check", block)
        self.assertIn("Old Forum", block)
        self.assertNotIn("Closed Quiz", block)
        self.assertIn("1 past item BINUS marks closed or unavailable (not listed as tasks).", block)
        self.assertNotIn("Future", block)

    def test_the_daily_summary_carries_the_overdue_block_and_nothing_extra_is_scheduled(self):
        self.snapshot(NOW - timedelta(minutes=30), [task("o2", "Old Forum", NOW - timedelta(days=3))])
        with self.db:
            self.db.execute("INSERT INTO telegram_account(id,owner,bot,history_seq) VALUES(1,123,456,999)")
            telegram.academic_events(self.db, load_settings(), NOW)
        rows = dict(self.db.execute("SELECT event,body FROM telegram_outbox WHERE event LIKE 'daily:%'").fetchall())
        (body,) = rows.values()
        self.assertIn("Overdue and unresolved:", body)
        self.assertIn("Old Forum", body)
        self.assertFalse(self.db.execute("SELECT 1 FROM telegram_outbox WHERE event LIKE 'overdue%'").fetchone())


class PartialNoticeTests(unittest.TestCase):
    def test_partial_notice_separates_fresh_assessments_from_incomplete_materials(self):
        text = telegram.partial_notice("2026-12-16T19:44:24.980104+07:00", 3, 6)
        self.assertIn("incomplete classroom materials (3 pages", text)
        self.assertIn("Assessments and deadlines were verified at 16 Dec 19:44 WIB and are current", text)
        self.assertIn("attempt 6", text)
        self.assertNotIn("last verified data is kept", text)
        self.assertIn("1 page could", telegram.partial_notice(None, 1, 1))
        self.assertIn("this run", telegram.partial_notice(None, 1, 1))


if __name__ == "__main__":
    unittest.main()
