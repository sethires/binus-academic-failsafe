"""Regression tests for the 'Worker stopped - IndexError' failure (empty-message exceptions masked the real cause)."""
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
import json
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from playwright.sync_api import Error as BrowserError

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"src"))
from binus_failsafe import study_batch as batch, study_jobs as jobs
from binus_failsafe.navigation_telemetry import safe_error
import test_study_session as fixtures


class EmptyMessageTests(unittest.TestCase):
    def test_exceptions_without_a_message_do_not_raise(self):
        for error in (batch.Interrupted(),TimeoutError(),KeyError(),RuntimeError("")):
            self.assertEqual(safe_error(error),"")
        self.assertEqual(safe_error(RuntimeError("first\nsecond")),"first")
        self.assertIn("failed (Error)",batch.reason(BrowserError("")))


class WorkerFailureTests(unittest.TestCase):
    def setUp(self):
        fixtures.StudySessionTests.setUp(self)
        self.logs = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(batch,"ROOT",self.logs))
        self.enterContext(patch.object(batch,"page_counter",return_value=[0]))
        with self.db:
            self.assertTrue(jobs.prepare(self.db,False))
            self.db.execute("UPDATE study_batch SET state='Running'")
            self.db.execute("UPDATE study_batch_items SET outcome='Completed' WHERE resource_id='s1'")

    @contextmanager
    def browser(self,*args,**kwargs):
        yield Mock()

    def test_pause_in_the_middle_of_a_batch_is_not_a_worker_failure(self):
        """The original defect: Interrupted() raised inside process() reached telemetry and became IndexError."""
        settings = SimpleNamespace(schedule=None,navigation_detail=False)
        with patch.object(batch,"verified_page",side_effect=self.browser),patch.object(batch,"gaming",return_value=False), \
             patch.object(batch,"classroom_batch",side_effect=batch.Interrupted),self.assertRaises(batch.Interrupted):
            batch.process(self.db,None,settings)

    def test_unexpected_failure_keeps_progress_logs_traceback_and_can_resume(self):
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO study_worker_claim VALUES(1,'tok')")
            self.db.execute("UPDATE study_batch SET state='Queued'")
            self.db.execute("UPDATE study_stage SET stage='Opening the material',course='Example (TEST)'")
        directory = Path(self.db.execute("PRAGMA database_list").fetchone()[2]).parent
        with patch.object(batch,"process",side_effect=IndexError("list index out of range")),self.assertRaises(IndexError):
            batch.run(self.db,directory,None,"tok")
        row = jobs.control(self.db)
        self.assertEqual((row["state"],row["pid"]),("Paused",None))
        data = jobs.snapshot(self.db)
        self.assertEqual(data["confirmed"],1)  # completed progress survives
        self.assertTrue(any("IndexError while opening the material" in event for event in data["failures"]))
        record = json.loads(next((self.logs/"logs").glob("study-worker-*.log")).read_text(encoding="utf-8").splitlines()[0])
        self.assertEqual((record["type"],record["stage"],record["outcomes"]),
                         ("IndexError","Opening the material",{"Completed":1,"pending":1}))
        self.assertIn("IndexError: list index out of range",record["traceback"])
        with patch.object(jobs,"spawn",return_value=SimpleNamespace(pid=batch.os.getpid())) as launch:
            jobs.request(self.db,"Resume")
            launch.assert_called_once()
        self.assertEqual(jobs.control(self.db)["state"],"Queued")

    def test_traceback_redacts_private_addresses(self):
        try:
            raise ValueError("https://lms.example/course/secret-id/session/abc?token=xyz failed")
        except ValueError as exc:
            batch.worker_failure(self.db,exc)
        text = next((self.logs/"logs").glob("study-worker-*.log")).read_text(encoding="utf-8")
        self.assertNotIn("token=xyz",text)
        self.assertNotIn("secret-id",text)


if __name__ == "__main__":
    unittest.main()
