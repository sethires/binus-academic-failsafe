"""Dashboard synchronization, workload pause/ready notices, sound and deduplication (synthetic Bot and clocks)."""
from types import SimpleNamespace
import sqlite3
import sys
import threading
import time
import unittest
from unittest.mock import Mock, patch
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from binus_failsafe import study_batch as batch, study_jobs as jobs, study_sync as sync, telegram_listener, telegram_ui as ui
from binus_failsafe.telegram_api import Rejected, TelegramError
import test_telegram_ui as base


class Clock:
    def __init__(self, start=1000.0):
        self.now = start

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class SyncCase(unittest.TestCase):
    def setUp(self):
        base.UiTests.setUp(self)
        self.clock = Clock()
        self.bot.call.side_effect = lambda method, **f: {"message_id": f.get("message_id") or 900 + self.bot.call.call_count}
        with self.db:
            self.db.execute("UPDATE study_batch SET state='Running',pid=NULL")

    def handle(self, update, now=base.NOW):
        return base.UiTests.handle(self, update, now)

    def connect(self):
        db = sqlite3.connect(self.dbpath)
        db.row_factory = sqlite3.Row
        return db

    def watcher(self, bot=True, blocked=lambda config: "", sound=True, player=None, session=lambda: True):
        self.played = getattr(self, "played", [])
        return sync.Watcher(self.connect, bot=self.bot if bot else None, sound=sound, clock=self.clock,
                            blocked=blocked, monotonic=self.clock, session=session,
                            player=player or (lambda kind: self.played.append(kind)))

    def sent(self, method=None):
        return [c for c in self.bot.call.call_args_list if method in (None, c.args[0])]

    def state(self):
        return jobs.control(self.db)["state"]

    def defer(self, kind="fullscreen"):
        self.assertTrue(jobs.defer(self.db, kind))


class WorkloadTests(SyncCase):
    def test_monitor_defers_with_kind_and_not_as_a_worker_failure(self):
        monitor = batch.Monitor(self.db, SimpleNamespace(max_cpu_percent=0))
        monitor.pause = Mock()
        with patch.object(batch, "gaming", return_value=True), patch.object(batch, "fullscreen", return_value=True), \
                self.assertRaises(batch.Interrupted):
            monitor.check()
        row = jobs.control(self.db)
        self.assertEqual(row["state"], "Deferred")
        self.assertIn("full-screen", row["detail"])
        self.assertEqual(sync.events(self.db)["pause_kind"], "fullscreen")
        self.assertEqual(jobs.workload_pause(self.db), "fullscreen")
        self.assertEqual(jobs.snapshot(self.db)["failures"], [])
        monitor.pause.assert_called_once()

    def test_brief_spike_that_clears_during_confirmation_does_not_pause(self):
        monitor = batch.Monitor(self.db, SimpleNamespace(max_cpu_percent=0), )
        monitor.pause = Mock()
        with patch.object(batch, "gaming", side_effect=[True, False]), \
                patch.object(batch, "state", return_value={"enabled": 0}):
            monitor.check()
        self.assertEqual(self.state(), "Running")
        self.assertEqual(sync.events(self.db)["pause_seq"], 0)

    def test_sync_priority_deferral_is_not_a_workload_pause(self):
        self.defer("sync")
        self.assertEqual(jobs.workload_pause(self.db), "")
        w = self.watcher()
        w.tick()
        self.assertEqual((self.sent("sendMessage"), self.played), ([], []))

    def test_schedule_never_resumes_a_workload_pause(self):
        with self.db:
            self.db.execute("UPDATE study_batch SET automatic=1")
        self.defer("load")
        with patch.object(jobs, "spawn") as launch:
            jobs.request(self.db, "Scheduled")
            launch.assert_not_called()
        self.assertEqual(self.state(), "Deferred")


class NoticeTests(SyncCase):
    def test_pause_notice_and_sound_once_even_with_two_watchers_and_repeated_ticks(self):
        telegram_side, desktop_side = self.watcher(sound=False), self.watcher(bot=False)
        self.defer("fullscreen")
        for _ in range(4):
            telegram_side.tick()
            desktop_side.tick()
        notes = self.sent("sendMessage")
        self.assertEqual(len(notes), 1)
        self.assertIn("full-screen", notes[0].kwargs["text"])
        self.assertIn("will not resume by itself", notes[0].kwargs["text"])
        self.assertEqual(self.played, ["pause"])

    def test_ready_notice_has_working_resume_button_and_waits_for_hysteresis(self):
        blocked = Mock(side_effect=[""] * 20)
        w = self.watcher(blocked=blocked)
        self.defer("load")
        w.tick()
        self.assertEqual(self.sent("sendMessage")[0].kwargs["text"][:1], "⏸")
        for _ in range(sync.CLEAR_SAMPLES - 1):
            self.clock.advance(sync.CLEAR_SAMPLE_GAP)
            w.tick()
        self.assertEqual(len(self.sent("sendMessage")), 1)  # not ready until the third consecutive clear sample
        self.clock.advance(sync.CLEAR_SAMPLE_GAP)
        w.tick()
        ready = self.sent("sendMessage")[1].kwargs
        self.assertIn("ready to resume", ready["text"])
        data = [b["callback_data"] for row in ready["reply_markup"]["inline_keyboard"] for b in row]
        self.assertIn("c:r", data)
        self.assertEqual(self.played, ["pause", "ready"])
        self.assertEqual(self.state(), "Deferred")  # never resumes without the owner
        for _ in range(5):  # no repeats
            self.clock.advance(sync.CLEAR_SAMPLE_GAP)
            w.tick()
        self.assertEqual((len(self.sent("sendMessage")), self.played), (2, ["pause", "ready"]))
        with patch.object(jobs, "spawn", return_value=SimpleNamespace(pid=batch.os.getpid())):
            self.handle(base.callback(1, "c:r"))
        self.assertEqual(self.state(), "Queued")

    def test_fluctuating_load_resets_the_clear_streak(self):
        readings = iter(["", "", "load", "", "", "", ""])
        w = self.watcher(blocked=lambda config: next(readings))
        self.defer("load")
        for _ in range(4):
            self.clock.advance(sync.CLEAR_SAMPLE_GAP)
            w.tick()
        self.assertEqual(sync.events(self.db)["ready_seq"], 0)
        for _ in range(3):
            self.clock.advance(sync.CLEAR_SAMPLE_GAP)
            w.tick()
        self.assertEqual(sync.events(self.db)["ready_seq"], 1)

    def test_resume_before_clear_cancels_ready_and_stale_notice(self):
        w = self.watcher(blocked=lambda config: "x")
        self.defer("load")
        with patch.object(jobs, "spawn", return_value=SimpleNamespace(pid=batch.os.getpid())):
            jobs.request(self.db, "Resume")
        self.assertFalse(jobs.mark_ready(self.db))
        w.tick()
        self.assertEqual(self.sent("sendMessage"), [])  # the pause already ended: no stale notice

    def test_repeated_pause_within_two_minutes_is_quiet_but_a_new_one_later_notifies(self):
        w = self.watcher()
        self.defer("load")
        w.tick()
        with self.db:
            self.db.execute("UPDATE study_batch SET state='Running'")
        self.defer("load")
        w.tick()
        self.assertEqual((len(self.sent("sendMessage")), self.played), (1, ["pause"]))
        with self.db:
            self.db.execute("UPDATE study_batch SET state='Running'")
            self.db.execute("UPDATE study_events SET pause_at=pause_at-500")
        self.defer("fullscreen")
        w.tick()
        self.assertEqual((len(self.sent("sendMessage")), self.played), (2, ["pause", "pause"]))

    def test_sound_waits_for_an_interactive_session_and_telegram_failure_retries(self):
        service = self.watcher(bot=False, session=lambda: False)
        self.defer("load")
        service.tick()
        self.assertEqual(self.played, [])
        self.watcher(bot=False).tick()
        self.assertEqual(self.played, ["pause"])
        self.bot.call.side_effect = TelegramError("offline")
        w = self.watcher(sound=False)
        w.tick()
        self.assertEqual(sync.events(self.db)["tg_pause"], 0)  # released for a retry
        self.bot.call.side_effect = None
        w.tick()
        self.assertEqual(len(self.sent("sendMessage")), 1)  # held back, not retried at once
        self.clock.advance(sync.RETRY_DELAY + 1)
        w.tick()
        self.assertEqual(len(self.sent("sendMessage")), 2)
        self.assertEqual(sync.events(self.db)["tg_pause"], 1)


class DashboardTests(SyncCase):
    def open_study(self, mid=50):
        self.handle(base.callback(1, "m:s", message_id=mid))
        with self.db:
            self.db.execute("UPDATE study_dashboard SET edited=?", (self.clock() - 100,))
        self.bot.call.reset_mock()

    def test_tracks_the_study_page_and_forgets_it_after_navigation(self):
        self.open_study()
        self.assertEqual(sync.tracked(self.db)["message_id"], 50)
        self.handle(base.callback(2, "m:h", message_id=50))
        self.assertIsNone(sync.tracked(self.db)["message_id"])
        w = self.watcher()
        with self.db:
            self.db.execute("UPDATE study_batch SET state='Paused'")
        self.bot.call.reset_mock()
        w.tick()
        self.assertEqual(self.sent("editMessageText"), [])  # never overwrites another page

    def test_confirmation_prompt_is_not_overwritten(self):
        self.open_study()
        with self.db:
            self.db.execute("UPDATE study_batch SET state='Paused'")
        self.handle(base.callback(3, "m:s", message_id=50))
        self.handle(base.callback(4, "c:x:none", message_id=50))
        self.assertIsNone(sync.tracked(self.db)["message_id"])

    def test_command_from_desktop_edits_the_telegram_message_once_then_nothing(self):
        self.open_study()
        w = self.watcher()
        w.tick()
        self.assertEqual(self.sent("editMessageText"), [])  # nothing changed, no API call
        self.clock.advance(5)
        jobs.request(self.db, "Pause")
        w.tick()
        edit, = self.sent("editMessageText")
        self.assertEqual(edit.kwargs["message_id"], 50)
        self.assertIn("Paused", edit.kwargs["text"])
        buttons = [b["text"] for r in edit.kwargs["reply_markup"]["inline_keyboard"] for b in r]
        self.assertTrue(any("Resume" in b for b in buttons))
        self.assertFalse(any("Pause" in b for b in buttons))
        for _ in range(5):
            self.clock.advance(3)
            w.tick()
        self.assertEqual(len(self.sent("editMessageText")), 1)

    def test_progress_edits_are_debounced_but_state_changes_are_prompt(self):
        with self.db:
            self.db.executemany("INSERT INTO study_batch_items(class_id,session_id,resource_id,title,kind) VALUES('c','s1',?,?,'Slide')",
                                [(f"r{n}", f"R{n}") for n in range(4)])
        self.open_study()
        w = self.watcher()
        self.clock.advance(10)
        with self.db:
            self.db.execute("UPDATE study_batch_items SET outcome='Completed' WHERE resource_id='r0'")
        w.tick()
        self.assertEqual(len(self.sent("editMessageText")), 1)
        with self.db:
            self.db.execute("UPDATE study_batch_items SET outcome='Completed' WHERE resource_id='r1'")
        self.clock.advance(2)
        w.tick()
        self.assertEqual(len(self.sent("editMessageText")), 1)  # progress only: inside the 6 s gap
        self.clock.advance(5)
        w.tick()
        self.assertEqual(len(self.sent("editMessageText")), 2)
        jobs.request(self.db, "Pause")
        self.clock.advance(2)
        w.tick()
        self.assertEqual(len(self.sent("editMessageText")), 3)  # a state change needs only the short gap

    def test_deleted_message_is_forgotten_without_posting_a_replacement(self):
        self.open_study()
        def fail(method, **fields):
            error = Rejected("message to edit not found")
            error.description = "Bad Request: message to edit not found"
            raise error
        self.bot.call.side_effect = fail
        with self.db:
            self.db.execute("UPDATE study_batch SET state='Paused'")
        self.clock.advance(10)
        self.watcher().tick()
        self.assertIsNone(sync.tracked(self.db)["message_id"])
        self.assertEqual(self.sent("sendMessage"), [])

    def test_failed_batch_and_completion_are_reflected(self):
        self.open_study()
        w = self.watcher()
        with self.db:
            self.db.execute("INSERT INTO study_batch_errors VALUES('Worker stopped — RuntimeError while opening')")
            self.db.execute("UPDATE study_batch SET state='Paused',detail='Worker stopped.'")
        self.clock.advance(10)
        w.tick()
        self.assertIn("Resume", str(self.sent("editMessageText")[-1].kwargs["reply_markup"]))
        with self.db:
            self.db.execute("INSERT INTO study_batch_items(class_id,session_id,resource_id,title,kind,outcome) VALUES('c','s1','z','Z','Slide','Completed')")
            self.db.execute("UPDATE study_batch SET state='Finished'")
        self.clock.advance(10)
        w.tick()
        self.assertIn("Last run", self.sent("editMessageText")[-1].kwargs["text"])

    def test_study_command_message_becomes_the_live_dashboard(self):
        self.bot.call.side_effect = lambda method, **f: {"message_id": 777}
        self.handle(base.message(5, "/study"))
        self.assertEqual(sync.tracked(self.db)["message_id"], 777)


class ConcurrencyAndCostTests(SyncCase):
    def test_simultaneous_start_from_both_interfaces_starts_one_worker(self):
        with self.db:
            self.db.execute("UPDATE study_batch SET state='Idle'")
        with patch.object(jobs, "spawn", return_value=SimpleNamespace(pid=batch.os.getpid())) as launch, \
                patch.object(jobs, "prepare", return_value=True):
            first = ui.study_start(self.db, "all")
            other = self.connect()
            self.addCleanup(other.close)
            second = ui.study_start(other, "all")
        self.assertEqual(launch.call_count, 1)
        self.assertIn("started", first)
        self.assertIn("already processing", second)

    def test_pause_then_resume_from_opposite_sides_converge(self):
        jobs.request(self.db, "Pause")
        self.assertEqual(self.state(), "Paused")
        with patch.object(jobs, "spawn", return_value=SimpleNamespace(pid=batch.os.getpid())):
            self.handle(base.callback(7, "c:r"))
            other = self.connect()
            self.addCleanup(other.close)
            jobs.request(other, "Resume")  # a duplicate resume is ignored
        self.assertEqual(self.state(), "Queued")

    def test_idle_tick_makes_no_telegram_calls_and_is_cheap(self):
        w = self.watcher()
        with self.db:
            self.db.execute("UPDATE study_batch SET state='Idle'")
        started = time.perf_counter()
        for _ in range(200):
            self.assertEqual(w.tick(), sync.IDLE_DELAY)
        per_tick = (time.perf_counter() - started) / 200
        self.assertEqual(self.bot.call.call_count, 0)
        self.assertLess(per_tick, 0.05)

    def test_token_is_stable_when_nothing_changes_and_moves_when_it_does(self):
        before = jobs.change_token(self.db)
        self.assertEqual(before, jobs.change_token(self.db))
        jobs.request(self.db, "Pause")
        self.assertNotEqual(before, jobs.change_token(self.db))

    def test_listener_watch_thread_survives_a_failing_tick(self):
        stop = threading.Event()
        calls = []
        class Fake:
            def __init__(self, *a, **k):
                pass
            def tick(self):
                calls.append(1)
                if len(calls) == 1:
                    raise sqlite3.OperationalError("locked")
                stop.set()
                return 0
        with patch.object(sync.time, "monotonic", time.monotonic), patch.object(stop, "wait", lambda d: None):
            telegram_listener.watch(SimpleNamespace(schedule=None), stop, bot=Mock(), make_watcher=Fake)
        self.assertEqual(len(calls), 2)


if __name__ == "__main__":
    unittest.main()
