"""Google Calendar scheduling: identity, idempotency, reconcile, failures, preferences, Telegram screens."""
import base64
from datetime import datetime, timedelta
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
import urllib.parse
import urllib.request
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from binus_failsafe import calendar_sync as cs, google_auth, telegram_calendar as tc, telegram_ui as ui
from binus_failsafe.calendar_worker import Worker
from binus_failsafe.database import database, store_snapshot
from binus_failsafe.discovery import WIB
from binus_failsafe.google_calendar import ApiError, GoogleCalendar
from binus_failsafe.priority import class_events
from binus_failsafe.settings import load_settings

NOW = datetime(2026, 12, 9, 8, tzinfo=WIB)
OWNER = 123


class FakeApi:
    """In-memory Google Calendar with the real id semantics: deleted ids stay cancelled and are reused."""

    def __init__(self):
        self.store, self.calendars, self.calls = {}, set(), []
        self.fail = {}      # event id -> ApiError raised on upsert
        self.fail_all = None

    def ensure_calendar(self, known):
        if known and known in self.calendars:
            return known, False
        cal = f"cal{len(self.calendars) + 1}"
        self.calendars.add(cal)
        return cal, True

    def upsert(self, cal, eid, body):
        self.calls.append(("upsert", eid))
        if self.fail_all:
            raise self.fail_all
        if eid in self.fail:
            raise self.fail[eid]
        verb = "updated" if eid in self.store else "created"
        self.store[eid] = dict(body, id=eid, status="confirmed")
        return verb

    def delete(self, cal, eid):
        self.calls.append(("delete", eid))
        if self.fail_all:
            raise self.fail_all
        event = self.store.get(eid)
        if not event or event["status"] == "cancelled":
            return "absent"
        event["status"] = "cancelled"
        return "deleted"

    def live(self):
        return {k: v for k, v in self.store.items() if v["status"] != "cancelled"}

    def events(self, cal):
        return self.live()


class Keep:
    """Wraps a connection so the worker's close() does not end the test database."""

    def __init__(self, db):
        self.db = db

    def close(self):
        pass

    def __getattr__(self, name):
        return getattr(self.db, name)

    def __enter__(self):
        return self.db.__enter__()

    def __exit__(self, *a):
        return self.db.__exit__(*a)


class Base(unittest.TestCase):
    N = 3

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.db = self.enterContext(database(self.root / "db" / "academic.sqlite3"))
        self.api = FakeApi()
        self.settings = load_settings()
        self.load_classes([NOW + timedelta(days=d, hours=9) for d in range(1, self.N + 1)])
        with self.db:
            self.db.execute("UPDATE calendar_account SET status='ok'")

    def load_classes(self, starts):
        self.classes = [dict(class_id=f"k{i}", period_id="p", period_code="P", title=f"Course {i}", course_id=f"c{i}",
                        course_code=f"CRS{i}", component="LEC", section="1", url="https://lms.binus.ac.id/",
                        sessions=[dict(id=f"s{i}", number="1", end_raw="x", end_at=None)]) for i in range(len(starts))]
        run = self.start_sync(NOW)
        for i, start in enumerate(starts):
            self.move(i, start)
        self.finish_sync(run)

    def start_sync(self, when, classes=None):
        return store_snapshot(self.db, dict(period="Odd", observed_at=when.isoformat(), issues=[],
                                            classes=self.classes if classes is None else classes, obligations=[]))

    def finish_sync(self, run, status="complete"):
        with self.db:
            self.db.execute("UPDATE sync_runs SET material_status=? WHERE id=?", (status, run))

    def move(self, i, start, minutes=100):
        with self.db:
            self.db.execute("""UPDATE session_schedule SET start_at=?,end_at=?,delivery_mode='Virtual Class - VC_1',
                status='Verified',observed_at=? WHERE class_id=? AND session_id=?""",
                            (start.isoformat(), (start + timedelta(minutes=minutes)).isoformat(), NOW.isoformat(), f"k{i}", f"s{i}"))

    def run_jobs(self, now=NOW):
        done = []
        while (job := cs.process(self.db, lambda: self.api, lambda: now)):
            done.append(job)
        return done

    def last(self, job):
        return json.loads(job["result"])

    def schedule_all(self):
        cs.enqueue(self.db, "all")
        return self.run_jobs()

    def events(self):
        return class_events(self.db, NOW)

    def states(self):
        return cs.indicators(self.db, self.events(), NOW)


class IdentityAndIdempotency(Base):
    def test_ids_are_valid_stable_and_ignore_the_start_time(self):
        key = cs.item_key(self.events()[0])
        eid = cs.event_id(key)
        self.assertRegex(eid, r"^[0-9a-v]{5,1024}$")
        self.assertNotEqual(eid, cs.event_id(key, "alarm"))
        self.move(0, NOW + timedelta(days=1, hours=3))
        self.assertEqual(cs.item_key(self.events()[0]), key)

    def test_schedule_all_creates_one_event_per_class_in_jakarta_time_and_repeats_are_noops(self):
        job = self.schedule_all()[0]
        self.assertEqual(len(self.api.live()), 3)
        body = next(iter(self.api.store.values()))
        self.assertEqual(body["start"]["timeZone"], "Asia/Jakarta")
        self.assertTrue(body["start"]["dateTime"].endswith("+07:00"))
        self.assertEqual(body["reminders"]["overrides"], [{"method": "popup", "minutes": 30}])
        self.assertEqual(self.api.calls.count(("upsert", cs.event_id("class:k0:s0"))), 1)
        calls = len(self.api.calls)
        again = self.schedule_all()[0]
        self.assertEqual(len(self.api.calls), calls)
        self.assertIn("3 already up to date", self.last(again)["summary"])
        self.assertEqual(job["state"], "done")

    def test_double_tap_queues_one_job_and_a_second_job_makes_no_duplicate(self):
        a, new_a = cs.enqueue(self.db, "all", "", 1, 2)
        b, new_b = cs.enqueue(self.db, "all", "", 1, 2)
        self.assertEqual((a, new_a, new_b), (b, True, False))
        self.run_jobs()
        self.schedule_all()
        self.assertEqual(len(self.api.live()), 3)

    def test_lost_local_state_cannot_duplicate_remote_events(self):
        self.schedule_all()
        with self.db:
            self.db.execute("DELETE FROM calendar_items")
        self.schedule_all()
        self.assertEqual(len(self.api.live()), 3)


class Pagination(Base):
    N = 12

    def test_schedule_all_covers_every_page(self):
        text, _ = tc.classes_screen(self.db, NOW, 0)
        self.assertIn("(12)", text)
        self.schedule_all()
        self.assertEqual(len(self.api.live()), 12)
        for page, count in ((0, 5), (1, 5), (2, 2)):
            _, rows = tc.classes_screen(self.db, NOW, page)
            self.assertTrue(all(r[0]["text"].startswith("📆") for r in rows[:count]))

    def test_preview_numbers(self):
        text, rows = tc.preview(self.db, NOW)
        self.assertIn("Upcoming classes: 12", text)
        self.assertIn("Already scheduled: 0", text)
        self.assertIn("To schedule or update: 12", text)
        self.assertIn("30 min before", text)
        self.assertIn("disabled until the phone test passes", text)
        self.assertEqual(rows[0][0]["callback_data"][:4], "q:g:")


class ScheduleChanges(Base):
    def test_reschedule_updates_the_same_event_and_flags_needs_update_first(self):
        self.schedule_all()
        eid = cs.event_id("class:k0:s0")
        self.move(0, NOW + timedelta(days=1, hours=12))
        key = cs.item_key(self.events()[0])
        self.assertEqual(self.states()[key], cs.NEEDS_UPDATE)
        cs.enqueue(self.db, "reconcile")
        self.run_jobs()
        self.assertEqual(set(self.api.live()), {cs.event_id(f"class:k{i}:s{i}") for i in range(3)})
        self.assertIn("T20:00:00+07:00", self.api.store[eid]["start"]["dateTime"])
        self.assertEqual(self.states()[key], cs.SCHEDULED)

    def test_cancelled_class_is_removed_and_a_removed_schedule_can_come_back(self):
        self.schedule_all()
        with self.db:
            self.db.execute("DELETE FROM session_schedule WHERE class_id='k2'")
        cs.enqueue(self.db, "reconcile")
        self.run_jobs()
        self.assertNotIn(cs.event_id("class:k2:s2"), self.api.live())
        self.assertIsNone(self.db.execute("SELECT 1 FROM calendar_items WHERE item_key='class:k2:s2'").fetchone())
        cs.enqueue(self.db, "remove", "class:k0:s0")
        self.run_jobs()
        self.assertNotIn(cs.event_id("class:k0:s0"), self.api.live())
        cs.enqueue(self.db, "one", "class:k0:s0")
        self.run_jobs()
        self.assertIn(cs.event_id("class:k0:s0"), self.api.live())
        self.assertEqual(len(self.api.store), 3)

    def test_mass_disappearance_is_not_deleted(self):
        self.schedule_all()
        with self.db:
            self.db.execute("DELETE FROM session_schedule WHERE class_id IN ('k0','k1')")
        cs.enqueue(self.db, "reconcile")
        job = self.run_jobs()[0]
        self.assertEqual(len(self.api.live()), 3)
        self.assertIn("nothing was deleted", self.last(job)["summary"])

    def test_removal_cap_ignores_past_rows(self):
        self.schedule_all()
        with self.db:
            for n in range(3):
                self.db.execute("""INSERT INTO calendar_items(item_key,event_id,state,fingerprint,start_at,end_at,title,updated)
                    VALUES(?,?,'scheduled','x',?,?,'old',0)""", (f"class:old{n}:s", f"old{n}",
                                                                (NOW - timedelta(hours=5)).isoformat(), (NOW - timedelta(hours=4)).isoformat()))
            self.db.execute("DELETE FROM session_schedule WHERE class_id IN ('k0','k1','k2')")
        cs.enqueue(self.db, "reconcile")
        job = self.run_jobs()[0]
        self.assertEqual(len(self.api.live()), 3)
        self.assertIn("nothing was deleted", self.last(job)["summary"])

    def test_stale_sync_blocks_reconcile(self):
        self.schedule_all()
        with self.db:
            self.db.execute("UPDATE sync_runs SET observed_at=?", ((NOW - timedelta(days=3)).isoformat(),))
            self.db.execute("DELETE FROM session_schedule WHERE class_id='k2'")
        cs.enqueue(self.db, "reconcile")
        self.run_jobs()
        self.assertEqual(len(self.api.live()), 3)

    def test_manually_deleted_event_is_reported_by_refresh_and_recreated_on_request(self):
        self.schedule_all()
        self.api.store[cs.event_id("class:k1:s1")]["status"] = "cancelled"
        cs.enqueue(self.db, "refresh")
        self.run_jobs()
        self.assertEqual(self.states()[cs.item_key(self.events()[1])], cs.NEEDS_UPDATE)
        self.schedule_all()
        self.assertEqual(len(self.api.live()), 3)

    def test_changing_reminder_preference_marks_everything_for_update(self):
        self.schedule_all()
        cs.set_pref(self.db, "reminder_min", 60)
        self.assertEqual(set(self.states().values()), {cs.NEEDS_UPDATE})
        self.schedule_all()
        self.assertEqual(self.api.store[cs.event_id("class:k0:s0")]["reminders"]["overrides"][0]["minutes"], 60)

    def test_auto_schedule_after_a_new_sync_only_when_enabled(self):
        self.assertFalse(cs.queue_reconcile_after_sync(self.db, NOW))
        cs.set_pref(self.db, "auto", 1)
        with self.db:
            self.db.execute("UPDATE calendar_account SET reconciled_run=NULL")
        self.assertTrue(cs.queue_reconcile_after_sync(self.db, NOW))
        self.run_jobs()
        self.assertEqual(len(self.api.live()), 3)
        self.assertFalse(cs.queue_reconcile_after_sync(self.db, NOW))


class SyncReconciliation(Base):
    def setUp(self):
        super().setUp()
        self.schedule_all()
        self.now = NOW + timedelta(minutes=15)
        self.worker = Worker(lambda: Keep(self.db), None, self.settings, make_api=lambda: self.api,
                             lock_dir=self.root / "lock", now_fn=lambda: self.now)

    def test_two_hour_reschedule_is_applied_after_the_pass_and_is_idempotent(self):
        run = self.start_sync(NOW + timedelta(minutes=1))
        event = self.events()[0]
        eid = cs.event_id(cs.item_key(event))
        moved = event["start"] + timedelta(hours=2)
        calls = list(self.api.calls)
        self.assertFalse(self.worker.jobs_tick())
        self.assertFalse(cs.active_jobs(self.db))
        self.assertIsNone(cs.account(self.db)["reconciled_run"])
        for i, current in enumerate(self.events()):
            self.move(i, moved if i == 0 else current["start"])
        self.assertFalse(self.worker.jobs_tick())
        self.assertEqual(self.api.calls, calls)

        self.finish_sync(run)
        self.assertTrue(self.worker.jobs_tick())
        self.assertEqual(cs.account(self.db)["reconciled_run"], run)
        self.assertEqual(self.api.store[eid]["start"]["dateTime"], moved.isoformat())
        self.assertEqual(len(self.api.live()), 3)
        self.assertEqual(self.api.calls, calls + [("upsert", eid)])
        self.assertFalse(self.worker.jobs_tick())
        self.assertFalse(cs.active_jobs(self.db))
        cs.enqueue(self.db, "reconcile")
        self.assertTrue(self.worker.jobs_tick())
        self.assertEqual(self.api.calls, calls + [("upsert", eid)])

    def test_prequeued_jobs_wait_through_partial_and_interrupted_passes(self):
        cs.set_pref(self.db, "auto", 1)
        self.assertTrue(cs.queue_reconcile_after_sync(self.db, NOW))
        pending_ids = [job["id"] for job in cs.active_jobs(self.db)]
        self.assertEqual(len(pending_ids), 2)
        self.assertFalse(cs.queue_reconcile_after_sync(self.db, NOW))
        starts = [event["start"] for event in self.events()]
        calls = list(self.api.calls)
        partial = self.start_sync(NOW + timedelta(minutes=1), self.classes[:2])
        self.assertFalse(self.worker.jobs_tick())
        self.finish_sync(partial, "partial")
        self.assertFalse(self.worker.jobs_tick())
        self.start_sync(NOW + timedelta(minutes=2), self.classes[:2])  # interrupted before the classroom pass
        self.assertFalse(self.worker.jobs_tick())
        self.assertIsNone(cs.account(self.db)["reconciled_run"])
        self.assertEqual(self.api.calls, calls)
        self.assertEqual([job["id"] for job in cs.active_jobs(self.db)], pending_ids)

        complete = self.start_sync(NOW + timedelta(minutes=3))
        for i, start in enumerate(starts):
            self.move(i, start)
        self.finish_sync(complete)
        self.assertTrue(self.worker.jobs_tick())
        self.assertTrue(self.worker.jobs_tick())
        self.assertFalse(self.worker.jobs_tick())
        self.assertEqual(cs.account(self.db)["reconciled_run"], complete)
        self.assertEqual(self.api.calls, calls)
        self.assertEqual(len(self.api.live()), 3)

    def test_complete_pass_preserves_a_class_with_unverified_session_times(self):
        eid = cs.event_id("class:k0:s0")
        with self.db:
            self.db.execute("""UPDATE session_schedule SET status='Unverified',start_at=NULL,end_at=NULL
                WHERE class_id='k0'""")
            self.db.execute("UPDATE session_availability SET state='Available' WHERE class_id='k0'")
        calls = list(self.api.calls)
        self.assertTrue(self.worker.jobs_tick())
        self.assertIn(eid, self.api.live())
        self.assertEqual(self.api.calls, calls)

    def test_new_reconciliation_runs_before_auto_job_left_from_previous_sync(self):
        cs.set_pref(self.db, "auto", 1)
        self.assertTrue(self.worker.jobs_tick())  # Leaves the automatic bulk job queued.
        starts = [event["start"] for event in self.events()]
        run = self.start_sync(NOW + timedelta(minutes=1))
        for i, start in enumerate(starts):
            self.move(i, start)
        self.finish_sync(run)
        self.assertTrue(self.worker.jobs_tick())
        self.assertEqual(cs.account(self.db)["reconciled_run"], run)
        self.assertTrue(self.worker.jobs_tick())
        self.assertFalse(self.worker.jobs_tick())
        self.assertEqual(self.db.execute("SELECT count(*) FROM calendar_jobs WHERE ref='auto'").fetchone()[0], 1)

    def test_new_pass_starting_during_google_read_does_not_replace_captured_classes(self):
        complete = cs.latest_run(self.db)["id"]
        read_events = self.api.events

        def start_new_pass(calendar):
            self.start_sync(NOW + timedelta(minutes=1), self.classes[:2])
            return read_events(calendar)

        calls = list(self.api.calls)
        with patch.object(self.api, "events", side_effect=start_new_pass):
            self.assertTrue(self.worker.jobs_tick())
        self.assertEqual(cs.account(self.db)["reconciled_run"], complete)
        self.assertEqual(self.api.calls, calls)
        self.assertIn(cs.event_id("class:k2:s2"), self.api.live())
        self.assertFalse(self.worker.jobs_tick())


class Failures(Base):
    def test_partial_failure_reports_each_class_and_retry_completes(self):
        self.api.fail[cs.event_id("class:k1:s1")] = ApiError("transient", "Google Calendar is busy (HTTP 503).")
        summary = self.last(self.schedule_all()[0])["summary"]
        self.assertIn("2 scheduled or updated", summary)
        self.assertIn("1 failed", summary)
        self.assertIn("CRS1", summary)
        self.assertEqual(sorted(self.states().values()), sorted([cs.SCHEDULED, cs.SCHEDULED, cs.FAILED]))
        self.api.fail.clear()
        self.schedule_all()
        self.assertEqual(len(self.api.live()), 3)

    def test_revoked_authorization_stops_the_job_and_notifies_once(self):
        self.api.fail_all = ApiError("auth", "Google rejected the access token.")
        job = self.schedule_all()[0]
        self.assertEqual(job["state"], "failed")
        self.assertEqual(cs.account(self.db)["status"], "reauthorize")
        self.schedule_all()
        notices = self.db.execute("SELECT body FROM telegram_outbox WHERE event LIKE 'calendar:%'").fetchall()
        self.assertEqual(len(notices), 1)
        self.assertIn("calendar-authorize", notices[0][0])
        self.assertIn("expired", cs.status_text(self.db)[0])
        text, rows = tc.classes_screen(self.db, NOW)
        self.assertIn("Calendar API: authorization expired", text)
        self.assertNotIn("q:p", [b["callback_data"] for r in rows for b in r])

    def test_unauthorized_token_error_from_auth_module(self):
        def failing():
            raise google_auth.AuthError("reauthorize", "Google rejected the stored authorization (invalid_grant).")
        cs.enqueue(self.db, "all")
        job = cs.process(self.db, failing, lambda: NOW)
        self.assertEqual(cs.account(self.db)["status"], "reauthorize")
        self.assertIn("invalid_grant", self.last(job)["summary"])

    def test_restart_recovers_a_job_whose_worker_died(self):
        job_id, _ = cs.enqueue(self.db, "all")
        with self.db:
            self.db.execute("UPDATE calendar_jobs SET state='running',pid=99999999,birth=1,started=? WHERE id=?",
                            (NOW.timestamp(), job_id))
        self.assertEqual(len(self.run_jobs()), 1)
        self.assertEqual(len(self.api.live()), 3)

    def test_state_survives_reopening_the_database(self):
        self.schedule_all()
        with database(self.root / "db" / "academic.sqlite3") as other:
            self.assertEqual(set(cs.indicators(other, class_events(other, NOW), NOW).values()), {cs.SCHEDULED})

    def test_calendar_deleted_outside_the_app_is_recreated_and_items_flagged(self):
        self.schedule_all()
        self.api.calendars.clear()
        self.api.store.clear()
        cs.enqueue(self.db, "refresh")
        self.run_jobs()
        self.assertEqual(set(self.states().values()), {cs.NEEDS_UPDATE})
        self.schedule_all()
        self.assertEqual(len(self.api.live()), 3)


class AutomaticRecovery(Base):
    def setUp(self):
        super().setUp()
        self.now = NOW
        cs.set_pref(self.db, "auto", 1)

    def tick(self, db=None):
        db = self.db if db is None else db
        cs.queue_reconcile_after_sync(db, self.now)
        return cs.process(db, lambda: self.api, lambda: self.now)

    def new_sync(self, *, complete=True):
        events = self.events()
        run = self.start_sync(self.now)
        for i, event in enumerate(events):
            self.move(i, event["start"] + timedelta(hours=2))
        if complete:
            self.finish_sync(run)
        return run

    def test_account_outage_recovers_after_restart_using_latest_complete_sync(self):
        self.schedule_all()
        eid = cs.event_id("class:k0:s0")
        old_time = self.api.live()[eid]["start"]["dateTime"]
        with patch.object(self.api, "ensure_calendar", side_effect=ApiError("transient", "Timed out", 503, 90)):
            job = self.tick()
        self.assertEqual(job["state"], "pending")
        self.assertIsNone(cs.account(self.db)["reconciled_run"])
        self.now += timedelta(seconds=89)
        with database(self.root / "db" / "academic.sqlite3") as reopened:
            self.assertIsNone(self.tick(reopened))
            self.now += timedelta(seconds=1)
            run = self.new_sync(complete=False)
            self.assertIsNone(self.tick(reopened))
            self.assertEqual(self.api.live()[eid]["start"]["dateTime"], old_time)
            self.finish_sync(run)
            recovered = self.tick(reopened)
            self.assertEqual((recovered["id"], recovered["state"]), (job["id"], "done"))
            self.assertEqual(cs.account(reopened)["reconciled_run"], run)
            self.assertEqual(self.api.live()[eid]["start"]["dateTime"], self.events()[0]["start"].isoformat())
            self.assertEqual(self.tick(reopened)["state"], "done")
            self.assertIsNone(self.tick(reopened))
        self.assertEqual(len(self.api.live()), 3)

    def test_legacy_transient_status_without_pending_jobs_is_recoverable(self):
        cs.set_status(self.db, "transient", "Old outage")
        self.assertEqual(self.tick()["state"], "done")
        self.assertEqual(cs.account(self.db)["status"], "ok")
        self.assertEqual(self.tick()["state"], "done")
        self.assertEqual(len(self.api.live()), 3)

    def test_retry_budget_is_bounded_for_one_sync_and_resets_for_fresh_sync(self):
        with patch.object(self.api, "ensure_calendar", side_effect=ApiError("transient", "Outage")) as remote:
            for i, delay in enumerate(cs.RETRY_DELAYS):
                self.assertEqual(self.tick()["state"], "pending")
                self.now += timedelta(seconds=delay - 1)
                self.assertIsNone(self.tick())
                self.assertEqual(remote.call_count, i + 1)
                self.now += timedelta(seconds=1)
            exhausted = self.tick()
            self.assertEqual(exhausted["state"], "failed")
            self.assertIn("attempts exhausted", self.last(exhausted)["summary"])
            self.now += timedelta(hours=1)
            self.assertIsNone(self.tick())
            self.assertEqual(remote.call_count, cs.MAX_ATTEMPTS)
        run = self.new_sync()
        self.assertEqual(self.tick()["state"], "done")
        self.assertEqual(cs.account(self.db)["reconciled_run"], run)
        self.assertEqual(self.tick()["state"], "done")
        self.assertEqual(len(self.api.live()), 3)

    def test_interrupted_automatic_job_preserves_attempt_and_cooldown(self):
        class Interrupted(BaseException):
            pass

        with patch.object(self.api, "ensure_calendar", side_effect=Interrupted):
            with self.assertRaises(Interrupted):
                self.tick()
        with database(self.root / "db" / "academic.sqlite3") as reopened, patch.object(cs, "alive", return_value=False):
            self.assertIsNone(self.tick(reopened))
            row = reopened.execute("SELECT attempts FROM calendar_job_retry").fetchone()
            self.assertEqual(row["attempts"], 1)
            self.now += timedelta(seconds=cs.RETRY_DELAYS[0])
            self.assertEqual(self.tick(reopened)["state"], "done")
            self.assertEqual(reopened.execute("SELECT max(attempts) FROM calendar_job_retry").fetchone()[0], 2)

    def test_permanent_failures_pause_automatic_work_without_retry(self):
        for kind, status in (("auth", "reauthorize"), ("config", "config"), ("client", "request_refused")):
            with self.subTest(kind=kind):
                cs.set_status(self.db, "ok")
                with patch.object(self.api, "ensure_calendar", side_effect=ApiError(kind, "Setup problem")) as remote:
                    self.assertEqual(self.tick()["state"], "failed")
                    self.assertEqual(cs.account(self.db)["status"], status)
                    self.now += timedelta(minutes=20)
                    self.assertIsNone(self.tick())
                    self.assertEqual(remote.call_count, 1)
        cs.set_status(self.db, "ok")
        self.assertEqual(self.tick()["state"], "done")

    def test_ambiguous_event_insert_reuses_id_and_honors_rate_limit_across_jobs(self):
        self.assertEqual(self.tick()["kind"], "reconcile")
        aid = cs.event_id("class:k0:s0")
        upsert = self.api.upsert

        def ambiguous(calendar, eid, body):
            upsert(calendar, eid, body)
            raise ApiError("transient", "Response lost; rate limited", 429, 75)

        with patch.object(self.api, "upsert", side_effect=ambiguous) as mock:
            job = self.tick()
            self.assertEqual(job["state"], "pending")
            mock.assert_called_once()
        cs.enqueue(self.db, "refresh")
        self.now += timedelta(seconds=74)
        self.assertIsNone(self.tick())
        self.now += timedelta(seconds=1)
        self.assertEqual(self.tick()["kind"], "refresh")
        recovered = self.tick()
        self.assertEqual((recovered["id"], recovered["state"]), (job["id"], "done"))
        self.assertEqual(self.api.calls.count(("upsert", aid)), 2)
        self.assertEqual(len(self.api.live()), 3)
        self.assertEqual(len(self.api.store), 3)


class Alarms(Base):
    def test_alarm_triggers_stay_off_until_the_phone_test_is_reported(self):
        cs.set_pref(self.db, "alarm_on", 1)
        self.schedule_all()
        self.assertTrue(all(not e["summary"].startswith("ALARM:") for e in self.api.live().values()))
        self.assertEqual(len(self.api.live()), 3)

    def test_callback_refuses_to_enable_alarms_before_the_test(self):
        tc.callback(self.db, Mock(), 1, 2, ["q", "l", "1"], NOW, self.settings)
        self.assertEqual(cs.prefs(self.db)["alarm_on"], 0)

    def test_after_a_passed_test_triggers_are_separate_events_and_never_called_verified(self):
        cs.set_pref(self.db, "phone_test", "passed")
        cs.set_pref(self.db, "alarm_on", 1)
        self.schedule_all()
        alarms = [e for e in self.api.live().values() if e["summary"].startswith("ALARM:")]
        self.assertEqual(len(alarms), 3)
        self.assertEqual(len(self.api.live()), 6)
        key = cs.item_key(self.events()[0])
        gap = (datetime.fromisoformat(self.api.live()[cs.event_id(key)]["start"]["dateTime"])
               - datetime.fromisoformat(self.api.live()[cs.event_id(key, "alarm")]["start"]["dateTime"]))
        self.assertEqual(gap, timedelta(minutes=10))
        self.assertEqual(set(self.states().values()), {cs.ALARM_PENDING})
        for label in cs.LABEL.values():
            self.assertNotIn("armed", label.lower())
        self.assertIn("phone verification pending", cs.LABEL[cs.ALARM_PENDING])
        cs.set_pref(self.db, "alarm_on", 0)
        self.assertEqual(set(self.states().values()), {cs.NEEDS_UPDATE})
        self.schedule_all()
        self.assertEqual(len([e for e in self.api.live().values() if e["summary"].startswith("ALARM:")]), 0)

    def test_test_trigger_is_one_event(self):
        for _ in range(2):
            cs.enqueue(self.db, "alarmtest")
            self.run_jobs()
        self.assertEqual(len(self.api.live()), 1)
        self.assertEqual(next(iter(self.api.live().values()))["summary"], "ALARM: test")


class TelegramScreens(Base):
    def setUp(self):
        super().setUp()
        self.bot = Mock()
        with self.db:
            self.db.execute("INSERT INTO telegram_account(id,owner,bot,history_seq) VALUES(1,?,456,99)", (OWNER,))

    def cb(self, *parts):
        return tc.callback(self.db, self.bot, 1, 2, list(parts), NOW, self.settings)

    def test_indicators_beside_each_class_and_legend(self):
        cs.enqueue(self.db, "one", "class:k0:s0")
        self.run_jobs()
        text, rows = tc.classes_screen(self.db, NOW)
        labels = [r[0]["text"] for r in rows[:3]]
        self.assertTrue(labels[0].startswith("📆"))
        self.assertTrue(labels[1].startswith("⚪"))
        self.assertIn("1 on Calendar", text)
        self.assertLessEqual(max(len(label) for label in labels), 60)

    def test_schedule_all_confirmation_flow_binds_to_the_previewed_plan(self):
        token = tc.preview(self.db, NOW)[1][0][0]["callback_data"].split(":")[2]
        self.cb("q", "g", "stale")
        self.assertFalse(cs.job_busy(self.db))
        self.cb("q", "g", token)
        self.assertTrue(cs.job_busy(self.db))
        self.cb("q", "g", token)
        self.assertEqual(self.db.execute("SELECT count(*) FROM calendar_jobs").fetchone()[0], 1)
        self.assertIn("⏳ Scheduling all classes", self.bot.call.call_args.kwargs["text"])

    def test_preferences_screen_changes_values_and_reports_stale_schedules(self):
        self.schedule_all()
        self.cb("q", "r", "60")
        self.assertIn("need updating", self.bot.call.call_args.kwargs["text"])
        self.cb("q", "a", "15")
        self.cb("q", "u", "1")
        p = cs.prefs(self.db)
        self.assertEqual((p["reminder_min"], p["alarm_min"], p["auto"]), (60, 15, 1))
        self.cb("q", "r", "7")
        self.assertEqual(cs.prefs(self.db)["reminder_min"], 60)

    def test_defaults_are_30_and_10_with_auto_off(self):
        p = cs.prefs(self.db)
        self.assertEqual((p["reminder_min"], p["alarm_min"], p["auto"], p["alarm_on"]), (30, 10, 0, 0))

    def test_without_the_api_links_remain_and_no_schedule_buttons_show(self):
        with self.db:
            self.db.execute("UPDATE calendar_account SET status='not_configured'")
        text, rows = ui.class_screen(self.db, NOW, ui.class_key(self.events()[0]))
        data = [b.get("callback_data", "") for r in rows for b in r]
        self.assertFalse(any(d.startswith("q:o") for d in data))
        self.assertTrue(any("url" in b for r in rows for b in r))
        self.assertTrue(any(d.startswith("r:e:") for d in data))

    def test_class_detail_offers_schedule_then_remove(self):
        token = ui.class_key(self.events()[0])
        data = lambda: [b.get("callback_data", "") for r in ui.class_screen(self.db, NOW, token)[1] for b in r]
        self.assertIn(f"q:o:{token}", data())
        self.cb("q", "o", token)
        self.cb("q", "o", token)
        self.assertEqual(self.db.execute("SELECT count(*) FROM calendar_jobs").fetchone()[0], 1)
        self.run_jobs()
        self.assertIn(f"q:x:{token}", data())
        self.assertNotIn(f"q:o:{token}", data())

    def test_callback_data_fits_telegram_limit(self):
        for screen in (tc.classes_screen(self.db, NOW), tc.preview(self.db, NOW), tc.prefs_screen(self.db),
                       ui.class_screen(self.db, NOW, ui.class_key(self.events()[0]))):
            for row in screen[1]:
                for b in row:
                    self.assertLessEqual(len(b.get("callback_data", "").encode()), 64)

    def test_tracked_message_follows_the_job_and_shows_the_result(self):
        tc.track(self.db, 1, 77, "m:c:0")
        cs.enqueue(self.db, "all", "", 1, 77)
        edits, clock = [], [1000.0]
        bot = Mock()
        bot.call.side_effect = lambda method, **kw: edits.append((method, kw))
        worker = Worker(lambda: Keep(self.db), bot, self.settings, make_api=lambda: self.api, lock_dir=self.root / "lock",
                        clock=lambda: clock[0], now_fn=lambda: NOW)
        self.assertTrue(worker.jobs_tick())
        clock[0] += 5
        worker.view_tick()
        kwargs = edits[-1][1]
        self.assertIn("3 scheduled or updated", kwargs["text"])
        self.assertTrue(kwargs["reply_markup"]["inline_keyboard"][0][0]["text"].startswith("📆"))
        before = len(edits)
        clock[0] += 5
        worker.view_tick()
        self.assertEqual(len(edits), before)

    def test_result_goes_to_chat_when_the_owner_left_the_screen(self):
        cs.enqueue(self.db, "all", "", 1, 77)
        bot = Mock()
        worker = Worker(lambda: Keep(self.db), bot, self.settings, make_api=lambda: self.api, lock_dir=self.root / "lock",
                        now_fn=lambda: NOW)
        worker.jobs_tick()
        self.assertEqual(bot.call.call_args.args[0], "sendMessage")
        self.assertIn("3 scheduled", bot.call.call_args.kwargs["text"])


class Responses:
    """Scripted HTTP transport for the Google client."""

    def __init__(self, *answers):
        self.answers, self.requests = list(answers), []

    def __call__(self, method, url, token, body=None):
        self.requests.append((method, url, body))
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


class ClientTests(unittest.TestCase):
    def test_calendar_transport_passes_retry_after_to_the_job(self):
        from io import BytesIO
        from urllib.error import HTTPError
        from binus_failsafe import google_calendar

        response = HTTPError("https://example.invalid", 429, "Busy", {"Retry-After": "180"}, BytesIO(b"{}"))
        with patch.object(google_calendar, "urlopen", side_effect=response), self.assertRaises(ApiError) as caught:
            GoogleCalendar(lambda: "fixture").ensure_calendar("fixture-calendar")
        self.assertEqual((caught.exception.kind, caught.exception.retry_after), ("transient", 180))

    def test_retry_after_accepts_an_http_date_and_ignores_invalid_values(self):
        now = datetime(2026, 12, 9, 12, tzinfo=WIB).timestamp()
        self.assertEqual(google_auth.retry_after_seconds({"Retry-After": "Wed, 09 Dec 2026 05:02:00 GMT"}, now), 120)
        self.assertEqual(google_auth.retry_after_seconds({"Retry-After": "invalid"}, now), 0)

    def test_token_transport_preserves_retry_after_without_attempting_calendar(self):
        from io import BytesIO
        from urllib.error import HTTPError

        response = HTTPError("https://example.invalid", 503, "Busy", {"Retry-After": "240"}, BytesIO(b"{}"))
        def tokens():
            google_auth.http_post(google_auth.TOKEN_URL, {"fixture": "value"})
        call = Mock()
        with patch.object(google_auth, "urlopen", side_effect=response), self.assertRaises(ApiError) as caught:
            GoogleCalendar(tokens, call=call).ensure_calendar("fixture-calendar")
        self.assertEqual((caught.exception.kind, caught.exception.retry_after), ("transient", 240))
        call.assert_not_called()

    def client(self, *answers):
        http = Responses(*answers)
        return GoogleCalendar(lambda: "tok", call=http), http

    def test_conflict_becomes_a_patch_that_restores_confirmed(self):
        api, http = self.client((409, {"error": {"message": "exists"}}), (200, {}))
        self.assertEqual(api.upsert("cal", "abc12", {"summary": "x"}), "updated")
        self.assertEqual([r[0] for r in http.requests], ["POST", "PATCH"])
        self.assertEqual(http.requests[1][2]["status"], "confirmed")
        self.assertNotIn("id", http.requests[1][2])

    def test_delete_of_missing_event_is_not_an_error(self):
        for status in (404, 410):
            api, _ = self.client((status, {}))
            self.assertEqual(api.delete("cal", "abc12"), "absent")

    def test_calendar_is_reused_and_recreated_only_when_gone(self):
        api, _ = self.client((200, {"id": "cal1"}))
        self.assertEqual(api.ensure_calendar("cal1"), ("cal1", False))
        api, http = self.client((404, {}), (200, {"id": "cal2"}))
        self.assertEqual(api.ensure_calendar("cal1"), ("cal2", True))
        self.assertEqual(http.requests[1][2]["timeZone"], "Asia/Jakarta")
        self.assertEqual(http.requests[1][2]["summary"], "BINUS Academic Schedule")

    def test_error_classes(self):
        for status, body, kind in ((401, {}, "auth"), (403, {"error": {"errors": [{"reason": "accessNotConfigured"}]}}, "config"),
                                   (403, {"error": {"errors": [{"reason": "rateLimitExceeded"}]}}, "transient"),
                                   (503, {}, "transient"), (403, {"error": {"message": "odd"}}, "client"), (400, {"error": {"message": "bad"}}, "client")):
            api, _ = self.client((status, body))
            with self.assertRaises(ApiError) as caught:
                api.request("GET", "/x")
            self.assertEqual(caught.exception.kind, kind, status)

    def test_auth_failure_inside_token_provider_is_reported_as_auth(self):
        def tokens():
            raise google_auth.AuthError("reauthorize", "revoked")
        with self.assertRaises(ApiError) as caught:
            GoogleCalendar(tokens, call=Responses()).request("GET", "/x")
        self.assertEqual(caught.exception.kind, "auth")

    def test_events_listing_skips_cancelled_and_follows_pages(self):
        api, http = self.client((200, {"items": [{"id": "a", "status": "confirmed"}, {"id": "b", "status": "cancelled"}],
                                       "nextPageToken": "n"}), (200, {"items": [{"id": "c", "status": "confirmed"}]}))
        self.assertEqual(set(api.events("cal")), {"a", "c"})
        self.assertIn("privateExtendedProperty=binus%3D1", http.requests[0][1])


class AuthTests(unittest.TestCase):
    def memory(self):
        data = {}

        def store(value=None, *, target):
            if value is None:
                return data.get(target)
            data[target] = value
        return store, data

    def test_refresh_is_cached_until_expiry(self):
        store, data = self.memory()
        data[google_auth.CLIENT_TARGET] = json.dumps({"client_id": "id", "client_secret": "sec"})
        data[google_auth.TOKEN_TARGET] = "refresh"
        calls, clock = [], [0.0]

        def post(url, form):
            calls.append(form)
            return 200, {"access_token": "acc", "expires_in": 3600}
        tokens = google_auth.Tokens(post=post, store=store, clock=lambda: clock[0])
        self.assertEqual((tokens(), tokens()), ("acc", "acc"))
        self.assertEqual(len(calls), 1)
        clock[0] = 3600
        tokens()
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0]["grant_type"], "refresh_token")

    def test_invalid_grant_means_reauthorize_and_server_error_means_transient(self):
        store, data = self.memory()
        data[google_auth.CLIENT_TARGET] = json.dumps({"client_id": "id", "client_secret": "s"})
        data[google_auth.TOKEN_TARGET] = "refresh"
        with self.assertRaises(google_auth.AuthError) as caught:
            google_auth.Tokens(post=lambda u, f: (400, {"error": "invalid_grant"}), store=store)()
        self.assertEqual(caught.exception.kind, "reauthorize")
        self.assertIn("calendar-authorize", caught.exception.detail)
        with self.assertRaises(google_auth.AuthError) as caught:
            google_auth.Tokens(post=lambda u, f: (503, {}), store=store)()
        self.assertEqual(caught.exception.kind, "transient")

    def test_missing_client_or_token(self):
        store, data = self.memory()
        with self.assertRaises(google_auth.AuthError) as caught:
            google_auth.Tokens(post=None, store=store)()
        self.assertEqual(caught.exception.kind, "not_configured")
        data[google_auth.CLIENT_TARGET] = json.dumps({"client_id": "id"})
        with self.assertRaises(google_auth.AuthError) as caught:
            google_auth.Tokens(post=None, store=store)()
        self.assertEqual(caught.exception.kind, "needs_authorization")

    def test_save_client_accepts_only_desktop_clients(self):
        store, data = self.memory()
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        good, bad = root / "a.json", root / "b.json"
        good.write_text(json.dumps({"installed": {"client_id": "cid", "client_secret": "sec", "extra": 1}}))
        bad.write_text(json.dumps({"web": {"client_id": "cid"}}))
        self.assertEqual(google_auth.save_client(good, store), "cid")
        self.assertEqual(json.loads(data[google_auth.CLIENT_TARGET]), {"client_id": "cid", "client_secret": "sec"})
        with self.assertRaises(google_auth.AuthError):
            google_auth.save_client(bad, store)

    def flow(self, forged=False):
        store, data = self.memory()
        data[google_auth.CLIENT_TARGET] = json.dumps({"client_id": "id", "client_secret": "s"})
        seen = {}

        def opener(url):
            seen.update({k: v[0] for k, v in urllib.parse.parse_qs(urllib.parse.urlparse(url).query).items()})
            state = "forged" if forged else seen["state"]
            redirect = seen["redirect_uri"] + "?" + urllib.parse.urlencode({"code": "the-code", "state": state})
            threading.Thread(target=lambda: urllib.request.urlopen(redirect).read()).start()

        def post(url, form):
            seen["exchange"] = form
            return 200, {"refresh_token": "R", "scope": google_auth.SCOPE}
        return store, data, seen, dict(post=post, store=store, show=lambda *_: None, opener=opener, timeout=20)

    def test_loopback_flow_uses_pkce_state_and_the_single_scope(self):
        store, data, seen, kwargs = self.flow()
        google_auth.authorize(**kwargs)
        self.assertEqual(seen["scope"], "https://www.googleapis.com/auth/calendar.app.created")
        self.assertEqual((seen["code_challenge_method"], seen["access_type"], seen["prompt"]), ("S256", "offline", "consent"))
        self.assertTrue(seen["redirect_uri"].startswith("http://127.0.0.1:"))
        self.assertEqual(seen["exchange"]["code"], "the-code")
        self.assertEqual(data[google_auth.TOKEN_TARGET], "R")
        challenge = base64.urlsafe_b64encode(hashlib.sha256(seen["exchange"]["code_verifier"].encode()).digest()).rstrip(b"=").decode()
        self.assertEqual(challenge, seen["code_challenge"])

    def test_state_mismatch_stores_nothing(self):
        store, data, seen, kwargs = self.flow(forged=True)
        with self.assertRaises(google_auth.AuthError):
            google_auth.authorize(**kwargs)
        self.assertNotIn(google_auth.TOKEN_TARGET, data)


class LoopbackHardening(AuthTests):
    def test_stray_requests_do_not_end_the_wait(self):
        store, data, seen, kwargs = self.flow()

        def opener(url):
            seen.update({k: v[0] for k, v in urllib.parse.parse_qs(urllib.parse.urlparse(url).query).items()})
            base = seen["redirect_uri"]

            def hit():
                for path in ("/favicon.ico", "/?state=wrong&code=x", "/?" + urllib.parse.urlencode({"code": "good", "state": seen["state"]})):
                    try:
                        urllib.request.urlopen(base + path).read()
                    except Exception:
                        pass
            threading.Thread(target=hit).start()
        kwargs["opener"] = opener
        google_auth.authorize(**kwargs)
        self.assertEqual(seen["exchange"]["code"], "good")


class TestingStatus(Base):
    def test_testing_consent_warns_before_the_seven_day_lapse(self):
        cs.set_pref(self.db, "consent", "testing")
        with self.db:
            self.db.execute("UPDATE calendar_account SET authorized_at=?", (NOW.timestamp() - 6 * 86400,))
        line, detail = cs.status_text(self.db, NOW.timestamp())
        self.assertIn("expires soon", line)
        self.assertIn("Production", detail)
        cs.set_pref(self.db, "consent", "production")
        self.assertEqual(cs.status_text(self.db, NOW.timestamp())[0], "Calendar API: connected")


if __name__ == "__main__":
    unittest.main()
