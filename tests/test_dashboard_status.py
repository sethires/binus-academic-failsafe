"""Plain-language status cells and urgency labels shown on the dashboard."""
from datetime import datetime, timedelta
from pathlib import Path
import runpy
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from binus_failsafe.dashboard_data import item_type, urgency, when_label
from binus_failsafe.discovery import WIB
from binus_failsafe.settings import Schedule

APP = runpy.run_path(str(Path(__file__).resolve().parents[1] / "Dashboard.pyw"))
health, age_text = APP["health"], APP["age_text"]
NOW = datetime(2026, 12, 8, 12, tzinfo=WIB)


def run(hours_ago, material="complete"):
    return dict(observed_at=(NOW - timedelta(hours=hours_ago)).isoformat(), material_status=material)


TASKS = [dict(state=3, next="2026-12-09T08:00:00+07:00"), dict(state=3, next="2026-12-13T00:00:00+07:00"),
         dict(state=3, next="2026-12-08T12:15:00+07:00")]


def cells(**changes):
    args = dict(run=run(3), attempt=dict(finished="x", outcome="complete"), control=dict(enabled=1),
                tasks=TASKS, telegram=("ok", "Connected", "Fixture poll succeeded."))
    args.update(changes)
    return {c[0]: c for c in health(NOW, args["run"], args["attempt"], args["control"], args["tasks"], args["telegram"])}


class StatusCellTests(unittest.TestCase):
    def test_healthy_system_reports_four_ok_cells(self):
        result = cells()
        self.assertEqual([c[1] for c in result.values()], ["ok"] * 4)
        self.assertEqual(result["Data"][2], "Up to date")

    def test_freshness_degrades_with_age_and_unfinished_attempts(self):
        self.assertEqual(cells(run=run(30))["Data"][1], "warn")
        self.assertEqual(cells(run=run(60))["Data"][1], "bad")
        self.assertEqual(cells(attempt=dict(finished="x", outcome="partial"))["Data"][1], "warn")
        self.assertEqual(cells(run=run(2, "partial"))["Data"][1], "warn")
        self.assertEqual(cells(run=None, attempt=None)["Data"][1], "bad")

    def test_sign_in_is_only_confirmed_by_a_completed_sync(self):
        self.assertEqual(cells()["Sign-in"][2], "Valid at last sync")
        failed = cells(attempt=dict(finished="x", outcome="failed"))["Sign-in"]
        self.assertEqual((failed[1], failed[2]), ("warn", "Not confirmed"))
        self.assertEqual(cells(attempt=None)["Sign-in"][2], "Not checked yet")

    def test_scheduler_states(self):
        self.assertEqual(cells(tasks=None)["Updates"][1], "bad")
        self.assertEqual(cells(control=dict(enabled=0))["Updates"][2], "Off")
        missing = [dict(state=-1, next=None)] * 3
        self.assertEqual(cells(tasks=missing)["Updates"][2], "Not installed")
        running = [dict(TASKS[0], state=4)] + TASKS[1:]
        self.assertEqual(cells(tasks=running)["Updates"][2], "Running now")

    def test_telegram_states(self):
        self.assertEqual(cells(telegram=("warn", "Not paired", ""))["Telegram"][2], "Not paired")
        unconfirmed = cells(telegram=("warn", "2 unconfirmed", ""))["Telegram"]
        self.assertEqual((unconfirmed[1], unconfirmed[2]), ("warn", "2 unconfirmed"))
        waiting = cells(telegram=("warn", "Starting up", "Always-on connection active."))["Telegram"]
        self.assertEqual((waiting[1], waiting[2]), ("warn", "Starting up"))

    def test_age_text(self):
        self.assertEqual([age_text(NOW - timedelta(seconds=s), NOW) for s in (30, 600, 7200, 200000)],
                         ["1 min", "10 min", "2 h", "2 d"])


class LabelTests(unittest.TestCase):
    def test_deadline_labels_show_relative_time_in_either_direction(self):
        self.assertEqual(when_label("2026-12-13T23:59:00+07:00", NOW), "13 Dec, 23:59 · in 5 d 11 h")
        self.assertEqual(when_label("2026-12-08T18:00:00+07:00", NOW), "08 Dec, 18:00 · in 6 h")
        self.assertEqual(when_label("2026-12-11T17:20:00+07:00", NOW), "11 Dec, 17:20 · in 3 d 5 h")
        self.assertEqual(when_label("2026-12-30T12:00:00+07:00", NOW), "30 Dec, 12:00 · in 22 d")
        self.assertEqual(when_label("2026-11-30T12:00:00+07:00", NOW), "30 Nov, 12:00 · 8 d overdue")
        self.assertEqual(when_label("2026-12-08T11:30:00+07:00", NOW), "08 Dec, 11:30 · 30 min overdue")
        self.assertEqual(when_label(None, NOW), "No deadline")

    def test_urgency_bands(self):
        row = lambda due, status="not_started": dict(due=due.isoformat(), status=status)
        bands = Schedule()
        self.assertEqual(urgency(row(NOW - timedelta(hours=1)), NOW, bands), "overdue")
        self.assertEqual(urgency(row(NOW + timedelta(minutes=30)), NOW, bands), "urgent")
        self.assertEqual(urgency(row(NOW + timedelta(hours=20)), NOW, bands), "urgent")
        self.assertEqual(urgency(row(NOW + timedelta(hours=60)), NOW, bands), "soon")
        self.assertEqual(urgency(row(NOW + timedelta(days=10)), NOW, bands), "")
        self.assertEqual(urgency(row(NOW - timedelta(days=1), "completed"), NOW, bands), "")

    def test_item_kinds_use_plain_words(self):
        self.assertEqual(item_type("THEORY: Forum Discussion"), "Forum")
        self.assertEqual(item_type("THEORY: Quiz"), "Quiz")
        self.assertEqual(item_type("THEORY: Team Assignment"), "Assignment")
        self.assertEqual(item_type("Attendance", "Session 3"), "Attendance")
        self.assertEqual(item_type("LAB Project Team"), "Project")


if __name__ == "__main__":
    unittest.main()


class DataCellWordingTests(unittest.TestCase):
    def test_partial_and_outdated_cells_say_what_is_current_and_what_is_not(self):
        partial = cells(run=dict(run(2, "partial"), material_errors=3))["Data"]
        self.assertEqual(partial[2], "Partly updated")
        self.assertIn("Checked 2 h ago.", partial[3])
        self.assertIn("Deadlines are current.", partial[3])
        self.assertIn("3 classrooms could not be updated", partial[3])
        stale = cells(run=run(30))["Data"]
        self.assertTrue(stale[2].startswith("Outdated"))
        self.assertIn("may have changed", stale[3])
        failed = cells(run=run(2), attempt=dict(finished="x", outcome="failed"))["Data"]
        self.assertEqual(failed[2], "Last update failed")
        self.assertIn("Deadlines shown are from 2 h ago", failed[3])
