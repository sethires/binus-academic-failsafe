from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from binus_failsafe.database import database, store_snapshot
from binus_failsafe.discovery import WIB
from binus_failsafe.priority import active_rows, checkpoints, daily_bounds, deadline_candidate, priority
from binus_failsafe.scheduler import arm, dispatch, install, remove, schedule, SchedulerError, state, urgent_notices
from binus_failsafe.settings import Schedule


class DeadlineTests(unittest.TestCase):
    def setUp(self):
        self.config = Schedule()
        self.now = datetime(2026, 12, 2, 12, tzinfo=WIB)
        self.task = dict(status="not_started", restricted=0, mode="group", category="Team Assignment")

    def test_boundaries_and_invalid_values(self):
        for hours, expected in ((73, "upcoming"), (72, "approaching"), (24, "high"), (6, "emergency"),
                                (1, "critical"), (0, "expired"), (-1, "expired")):
            self.task["due"] = (self.now + timedelta(hours=hours)).astimezone(timezone.utc).isoformat()
            self.assertEqual(priority(self.task, self.now, self.config), expected)
        for invalid in (None, "", "not a date"):
            self.task["due"] = invalid
            self.assertEqual(priority(self.task, self.now, self.config), "unverified")
        self.task["status"] = "submitted"
        self.assertEqual(priority(self.task, self.now, self.config), "resolved")
        for invalid in ({"critical_hours": 6}, {"daily_time": "24:00"}, {"max_cpu_percent": -1}):
            with self.assertRaises(ValueError):
                replace(self.config, **invalid)

    def test_cross_midnight_and_restricted_work(self):
        due = self.now.replace(day=3, hour=2)
        self.task["due"] = due.isoformat()
        times = checkpoints([self.task], self.config)
        self.assertEqual(times, [due-timedelta(hours=6), due.replace(hour=0), due-timedelta(hours=1)])
        self.task.update(title="Exercise")
        self.assertTrue(deadline_candidate(self.task, times[1]))
        for changes in (dict(status="completed"), dict(restricted=1), dict(status="unknown"), dict(category="Quiz"),
                        dict(title="Final exam"), dict(due=None), dict(due=times[1].isoformat()),
                        dict(due=(due + timedelta(days=1)).isoformat())):
            self.assertFalse(deadline_candidate(dict(self.task, **changes), times[1]))
        self.assertEqual(daily_bounds(self.now.astimezone(timezone.utc), self.config)[0].hour, 8)

    def test_custom_thresholds_and_daily_clock(self):
        config = replace(self.config, daily_time="17:45", critical_hours=2, emergency_hours=9)
        due = self.now + timedelta(hours=2)
        self.task["due"] = due.isoformat()
        self.assertEqual(priority(self.task, self.now, config), "critical")
        self.assertIn(due-timedelta(hours=9), checkpoints([self.task], config))
        self.assertEqual(daily_bounds(self.now,config)[1], self.now.replace(hour=17,minute=45))


class SchedulerTests(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "db" / "test.sqlite3"
        self.db = self.enterContext(database(self.path))
        self.now = datetime(2026, 12, 7, 11, 10, tzinfo=WIB)
        self.config = Schedule()
        self.backend = Mock()
        self.course = dict(class_id="c", period_id="p", period_code="p", title="Course", course_id="course",
                           course_code="C", component="LEC", section="A", url="https://lms.binus.ac.id/", sessions=[])
        self.task = dict(id="one", class_id="c", session_id=None, title="Exercise", category="Personal Assignment",
                         mode="individual", start=None, due=self.now.replace(hour=12,minute=0).isoformat(),
                         raw_status="Not Started", status="not_started", restricted=False,
                         assessment_list_url=self.course["url"])

    def snapshot(self, at, tasks):
        run = store_snapshot(self.db, dict(issues=[], observed_at=at.isoformat(), period="Odd",
                                          classes=[self.course], obligations=tasks))
        with self.db:
            self.db.execute("UPDATE sync_runs SET material_status='complete' WHERE id=?", (run,))
        return 0

    def enabled(self):
        with self.db:
            self.db.execute("UPDATE scheduler_state SET enabled=1,needs_sync=0")

    def run_worker(self, refresh, **kw):
        return dispatch(self.db, self.config, refresh, clock=lambda:self.now, backend=self.backend, **kw)

    def test_recover_days_offline_even_when_all_completed(self):
        self.enabled()
        done = dict(self.task, status="completed", raw_status="Completed")
        self.snapshot(self.now-timedelta(days=4), [done])
        refresh = Mock(side_effect=lambda:self.snapshot(self.now, [done,dict(self.task,id="published")]))
        self.assertEqual(self.run_worker(refresh), 0)
        self.assertEqual(len(active_rows(self.db)), 2)
        self.assertEqual(self.run_worker(refresh), 0)
        refresh.assert_called_once()
        self.assertEqual(self.db.execute("SELECT count(*) FROM deadline_notices").fetchone()[0], 1)

    def test_empty_roster_keeps_daily_discovery(self):
        self.enabled()
        self.snapshot(self.now-timedelta(days=2), [])
        refresh = Mock(side_effect=lambda:self.snapshot(self.now, []))
        self.run_worker(refresh)
        refresh.assert_called_once()
        self.assertIsNone(state(self.db)["alarm_at"])
        self.assertEqual(schedule(self.db,self.now,self.config)[2], self.now.replace(day=8,hour=8,minute=0))

    def test_deadline_missed_after_daily_and_mid_sync(self):
        self.enabled()
        self.snapshot(self.now.replace(hour=8,minute=1), [self.task])
        self.assertEqual(schedule(self.db,self.now,self.config)[0], "deadline verification")
        # A scan started before the one-hour boundary and finished just after it.
        arm(self.db,self.now,self.config,self.backend)
        self.assertEqual(state(self.db)["alarm_at"], (self.now+timedelta(minutes=1)).isoformat())

    def test_moved_deadline_and_submission_replace_alarm(self):
        self.enabled()
        future = dict(self.task,due=(self.now+timedelta(days=2)).isoformat())
        self.snapshot(self.now,[future])
        arm(self.db,self.now,self.config,self.backend)
        first = state(self.db)["alarm_at"]
        later = self.now+timedelta(minutes=2)
        future["due"] = (later+timedelta(days=3)).isoformat()
        self.snapshot(later,[future])
        arm(self.db,later,self.config,self.backend)
        self.assertNotEqual(first,state(self.db)["alarm_at"])
        future["status"] = "submitted"
        self.snapshot(later+timedelta(seconds=1),[future])
        arm(self.db,later+timedelta(seconds=1),self.config,self.backend)
        self.backend.assert_called_with("Alarm",None)

    def test_failure_and_restart_do_not_consume_missed_work(self):
        self.enabled()
        self.snapshot(self.now-timedelta(days=1), [self.task])
        self.assertEqual(self.run_worker(lambda:3), 3)
        with database(self.path) as reopened:
            self.assertEqual(state(reopened)["last_result"], "partial")
            self.assertIsNone(schedule(reopened,self.now,self.config)[0])
            self.assertTrue(schedule(reopened,self.now+timedelta(minutes=11),self.config)[0])
        self.assertEqual(self.db.execute("SELECT count(*) FROM deadline_notices").fetchone()[0],0)
        self.now += timedelta(minutes=11)
        with self.assertRaises(OSError):
            self.run_worker(Mock(side_effect=OSError("offline")))
        self.assertEqual(state(self.db)["failures"], 2)

    def test_native_retry_never_fires_before_fractional_checkpoint(self):
        self.enabled()
        self.now = self.now.replace(microsecond=850000)
        self.snapshot(self.now-timedelta(days=1), [])
        self.run_worker(lambda: 3)
        alarm = datetime.fromisoformat(state(self.db)["alarm_at"])
        retry = datetime.fromisoformat(state(self.db)["retry_at"])
        self.assertLessEqual(retry, alarm)
        self.assertLess(alarm - retry, timedelta(seconds=1))
        self.assertTrue(schedule(self.db, alarm, self.config)[0])

    def test_shutdown_during_refresh_keeps_due_work_on_next_login(self):
        self.enabled()
        self.snapshot(self.now, [])
        # The process died after committing the start of a manual or scheduled sync.
        with self.db:
            self.db.execute("UPDATE scheduler_state SET needs_sync=1,last_result='running'")
        with database(self.path) as reopened:
            refresh = Mock(side_effect=lambda: self.snapshot(self.now+timedelta(seconds=1), []))
            dispatch(reopened, self.config, refresh, clock=lambda: self.now+timedelta(seconds=1), backend=self.backend)
            refresh.assert_called_once()
            self.assertEqual(state(reopened)["last_result"], "complete")
            self.assertFalse(state(reopened)["needs_sync"])

    def test_load_deferral_is_bounded_and_urgent_bypasses_it(self):
        self.enabled()
        self.config = replace(self.config, max_cpu_percent=80)
        self.snapshot(self.now-timedelta(days=2), [])
        refresh = Mock(side_effect=lambda:self.snapshot(self.now, []))
        self.run_worker(refresh,busy=lambda _:True)
        refresh.assert_not_called()
        start = self.now
        for minute in (10,20,30):
            self.now = start+timedelta(minutes=minute)
            self.run_worker(refresh,busy=lambda _:True)
        refresh.assert_called_once()
        self.now = start
        self.snapshot(self.now-timedelta(days=1), [self.task])
        self.run_worker(refresh,busy=lambda _:True)
        self.assertEqual(refresh.call_count,2)

    def test_low_free_memory_defers_heavy_work_and_disabled_thresholds_do_not(self):
        from binus_failsafe import scheduler
        config = Schedule(max_cpu_percent=60, max_gpu_percent=30)
        gib = 1024**3
        with patch.object(scheduler.psutil, "virtual_memory", return_value=Mock(available=2 * gib)):
            self.assertTrue(scheduler.high_load(config))
            self.assertFalse(scheduler.high_load(Schedule(max_cpu_percent=0, max_gpu_percent=0)))
        with patch.object(scheduler.psutil, "virtual_memory", return_value=Mock(available=8 * gib)),              patch.object(scheduler, "native", return_value="29"), patch.object(scheduler.ctypes, "windll", create=True) as win:
            win.kernel32.GetSystemTimes.return_value = 0  # CPU sample unavailable: only memory and GPU decide
            self.assertFalse(scheduler.high_load(config))
        with patch.object(scheduler.psutil, "virtual_memory", return_value=Mock(available=8 * gib)),              patch.object(scheduler, "native", return_value="31"), patch.object(scheduler.ctypes, "windll", create=True) as win:
            win.kernel32.GetSystemTimes.return_value = 0
            self.assertTrue(scheduler.high_load(config))  # a frame-capped game at 31 percent 3D load is noticed

    def test_notice_dedup_and_unknown_is_verify_only(self):
        self.snapshot(self.now,[self.task,dict(self.task,id="x",status="unknown")])
        self.assertEqual(urgent_notices(self.db,self.now,self.config), ["critical"])
        self.assertEqual(urgent_notices(self.db,self.now,self.config), [])

    def test_material_failure_keeps_deadline_notice_and_retry(self):
        self.enabled()
        self.snapshot(self.now-timedelta(days=1), [])
        def failed_transfer():
            self.snapshot(self.now, [self.task])
            with self.db:
                self.db.execute("UPDATE sync_runs SET material_status='partial' WHERE id=(SELECT max(id) FROM sync_runs)")
            return 3
        self.assertEqual(self.run_worker(failed_transfer), 3)
        self.assertEqual(self.db.execute("SELECT tier FROM deadline_notices").fetchone()[0], "critical")
        self.assertTrue(state(self.db)["needs_sync"])

    def test_install_remove_and_disabled_manual_sync(self):
        with self.assertRaises(SchedulerError):
            install(self.db,self.config,self.now,self.backend)
        self.snapshot(self.now,[])
        install(self.db,self.config,self.now,self.backend)
        self.assertTrue(state(self.db)["enabled"])
        remove(self.db,self.backend)
        refresh = Mock(return_value=0)
        self.run_worker(refresh)
        refresh.assert_not_called()
        self.run_worker(refresh,manual=True)
        refresh.assert_called_once()
