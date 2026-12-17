from datetime import datetime
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"src"))
from binus_failsafe.dashboard_data import portal_url, records
from binus_failsafe.database import database, store_snapshot
from binus_failsafe.discovery import WIB
from binus_failsafe.telegram import summary
from binus_failsafe.scheduler import recorded_refresh


class DashboardTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.db = self.enterContext(database(self.root/"database"/"test.db"))
        self.course = dict(class_id="class",period_id="period",period_code="P",title="Example",course_id="C",
            course_code="MATH",component="LEC",section="1",url="https://lms.binus.ac.id/",sessions=[])
        self.task = dict(class_id="class",id="a",session_id=None,title="Task",category="Assignment",mode="individual",
            start=None,due="2026-12-02T00:00:00+07:00",raw_status="Not Started",status="not_started",restricted=False,
            assessment_list_url=self.course["url"])

    def save(self,day,**changes):
        store_snapshot(self.db,dict(period="Example",observed_at=f"2026-12-{day:02}T10:00:00+07:00",
            issues=[],classes=[self.course],obligations=[dict(self.task,**changes)]))

    def view(self,day):
        return records(self.db,datetime(2026,12,day,12,tzinfo=WIB))

    def test_overdue_requires_observation_and_survives_resolution(self):
        self.save(1)
        self.assertEqual(len(self.view(1)["Upcoming"]),1)
        self.assertIn("needs checking",self.view(2)["Overdue & missed"][0].values[-2])
        self.save(2)
        self.assertEqual(self.view(2)["Overdue & missed"][0].values[-2],"Observed overdue")
        self.save(3,raw_status="Completed",status="completed")
        view = self.view(3)
        self.assertEqual(view["Overdue & missed"][0].values[-2],"Since resolved")
        self.assertEqual(len(view["All assignments"]),1)
        self.assertFalse(view["Upcoming"])

    def test_changed_deadline_and_first_observed_complete(self):
        self.save(2,status="completed",raw_status="Completed")
        self.assertFalse(self.view(3)["Overdue & missed"])
        self.save(3)
        self.save(4,due="2026-12-07T00:00:00+07:00")
        view = self.view(4)
        self.assertEqual(view["Overdue & missed"][0].values[-2],"Previous deadline")
        self.assertEqual(len(view["Upcoming"]),1)

    def test_overdue_work_leads_the_to_do_list_with_plain_labels(self):
        self.save(1,due="2026-12-02T00:00:00+07:00")
        self.save(2)
        upcoming = self.view(5)["Upcoming"]
        first = upcoming[0]
        self.assertEqual((first.tier,first.course,first.course_label),("overdue","MATH","Example"))
        self.assertEqual(first.values[1:4],("Task","Assignment","Example"))
        self.assertIn("overdue",first.values[0])
        self.assertEqual(first.values[-1],"Classroom (no direct link)" if first.destination=="Open classroom"
                         else "Class list (no direct link)")
        self.assertEqual(first.link,"fallback")

    def test_telegram_overdue_explains_last_observation(self):
        after = datetime(2026,12,3,12,tzinfo=WIB)
        self.save(1)
        self.assertIn("status needs checking",summary(self.db,after,None,"/overdue"))
        self.save(2)
        self.assertIn("observed overdue",summary(self.db,after,None,"/overdue"))
        self.save(3,status="submitted",raw_status="Submitted")
        self.assertIn("No matching deadlines",summary(self.db,after,None,"/overdue"))

    def test_portal_boundaries(self):
        self.assertEqual(portal_url("https://lms.binus.ac.id.example/"),"")

    def test_attempt_without_snapshot_and_interrupted_recovery(self):
        now = lambda:datetime(2026,12,3,12,tzinfo=WIB)
        def failed():
            raise ValueError("Failed discovery")
        with self.assertRaises(ValueError):
            recorded_refresh(self.db,failed,True,now)
        self.assertEqual(self.view(3)["Sync history"][0].values[1:3],("failed","No snapshot"))
        with self.db:
            self.db.execute("""INSERT INTO sync_attempt_log(started,origin,outcome,previous_run)
                VALUES('2026-12-02T10:00:00+07:00','Manual','running',0)""")
        def recovered():
            self.save(3)
            return 0
        recorded_refresh(self.db,recovered,False,now)
        history = self.view(3)["Sync history"]
        self.assertEqual({r.values[1] for r in history},{"interrupted","complete","failed"})
        self.assertEqual(len(history),3)
