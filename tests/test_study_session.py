from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch


sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"src"))
from binus_failsafe import study_session as study
from binus_failsafe.database import database,store_snapshot
from binus_failsafe.discovery import DiscoveryError


class StudySessionTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.db = self.enterContext(database(root/"database"/"test.db"))
        self.url = "https://lms.binus.ac.id/lms/course/c/session/s"
        course = dict(class_id="c",period_id="p",period_code="P",title="Example",course_id="x",
            course_code="TEST",component="LEC",section="1",url=self.url,sessions=[dict(id="s",number="1",end_raw=None)])
        store_snapshot(self.db,dict(period="P",observed_at="2026-12-04",classes=[course],obligations=[],issues=[]))
        with self.db:
            self.db.execute("UPDATE session_availability SET state='Available' WHERE class_id='c' AND session_id='s'")
            self.db.execute("""UPDATE session_schedule SET start_raw='01 Jan 2020, 00:00 UTC+7',
                start_at='2020-01-01T00:00:00+07:00',end_raw='01 Jan 2035, 23:59 UTC+7',
                end_at='2035-01-01T23:59:00+07:00',delivery_mode='Online - OL',
                status='Verified',observed_at='2026-12-04T00:00:00+07:00'
                WHERE class_id='c' AND session_id='s'""")
            self.db.execute("INSERT INTO classroom_views VALUES('c','s',1,?)",(self.url,))
            self.db.executemany("INSERT INTO study_resources VALUES('c','s',?,?,?,?,NULL)",[
                ("s1","Slide","Slides","Not started"),("v1","Video","Video","Not started"),("old","Slide","Old","Completed")])
            self.db.executemany("""INSERT INTO study_resource_availability
                VALUES('c','s',?,'Available','2026-12-04')""",[("s1",),("v1",),("old",)])
        self.rows = [dict(id=k,name=t,tabName=kind,resourceType=typ,classSessionId="s",isAssessment=False,
            isOpen=True,resourceStatus="publish",progressStatus=0) for k,t,kind,typ in
            (("s1","Slides","Slide","Document"),("v1","Video","Video","Video"))]

    def test_live_identity_flags_progress_and_duplicate_title_guard(self):
        item = study.queue(self.db)[0]
        self.assertEqual(item["resource_id"],"s1")
        page = Mock()
        for change in (dict(isAssessment=True),dict(isOpen=False),dict(tabName="Form"),dict(resourceType="Assessment"),
                       dict(classSessionId="other"),dict(id="different"),dict(name="Changed"),dict(progressStatus=2),
                       dict(progressStatus=9),dict(progressStatus=True)):
            self.assertFalse(study.launch_item(page,item,[dict(self.rows[0],**change)]))
        self.assertFalse(study.launch_item(page,item,[self.rows[0],dict(self.rows[0],id="other")]))
        page.locator.assert_not_called()
        self.assertTrue(study.same_classroom(self.url+"?materialTab=Slide",item))
        self.assertFalse(study.same_classroom(self.url+"/other",item))
        self.assertFalse(study.same_classroom(self.url+"?unverified=1",item))

    def test_unknown_schedule_keeps_available_material_in_manual_queue(self):
        with self.db:
            self.db.execute("UPDATE session_schedule SET status='Unverified',start_at=NULL")
        item = study.queue(self.db,active_only=True)[0]
        self.assertEqual(item["session_time_status"],"Unknown")
        self.assertTrue(item["completion_time_eligible"])
        with patch.object(study,"open_card",return_value=True) as opened:
            self.assertTrue(study.launch_item(Mock(),item,[self.rows[0]]))
            opened.assert_called_once()

    def test_future_unavailable_resource_cannot_enter_processing_queue_or_viewer(self):
        with self.db:
            self.db.execute("UPDATE session_schedule SET start_at='2099-01-01T00:00:00+07:00'")
            self.db.execute("UPDATE study_resource_availability SET state='Not yet available' WHERE resource_id='s1'")
        item = next(r for r in study.queue(self.db,include_unavailable=True)
                    if r["resource_id"]=="s1")
        self.assertEqual(item["session_time_status"],"Future")
        self.assertFalse(item["completion_time_eligible"])
        self.assertNotIn("s1",[r["resource_id"] for r in study.queue(self.db,active_only=True)])
        page = Mock()
        self.assertFalse(study.launch_item(page,item,[self.rows[0]]))
        page.locator.assert_not_called()

    def test_rendered_schedule_storage_fails_closed_without_erasing_prior_values(self):
        class RenderedPage:
            def __init__(self,url,text):
                self.url,self.text=url,text
                self.waited=False
            def locator(self, _):
                return self
            def inner_text(self):
                return self.text
            def wait_for_function(self, *_args, **_kwargs):
                self.waited=True
                if hasattr(self,"ready_text"):
                    self.text=self.ready_text

        page = RenderedPage(self.url,"Loading classroom details")
        page.ready_text = "Start\n30 Nov 2026, 00:00 UTC+7\nEnd\n06 Des 2026, 23:59 UTC+7\nDelivery Mode\nOnline - OL"
        self.assertTrue(study.record_session_schedule(self.db,"c","s",page))
        self.assertTrue(page.waited)
        row = self.db.execute("SELECT * FROM session_schedule WHERE session_id='s'").fetchone()
        self.assertEqual((row["start_at"],row["end_at"],row["delivery_mode"],row["status"]),
                         ("2026-11-30T00:00:00+07:00","2026-12-06T23:59:00+07:00","Online - OL","Verified"))
        page.text = "Start\n30 Nov 2026, 00:00 UTC+7\nEnd\nunknown\nDelivery Mode\nOnline - OL"
        page.ready_text = page.text
        self.assertFalse(study.record_session_schedule(self.db,"c","s",page))
        row = self.db.execute("SELECT * FROM session_schedule WHERE session_id='s'").fetchone()
        self.assertEqual(row["status"],"Unverified")
        self.assertEqual(row["start_at"],"2026-11-30T00:00:00+07:00")
