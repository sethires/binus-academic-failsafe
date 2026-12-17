from dataclasses import replace
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import Mock, call

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from binus_failsafe.database import database, store_snapshot
from binus_failsafe.materials import BLOB_HOST, Material, MaterialError
from binus_failsafe.material_sync import Collector
from binus_failsafe.settings import Settings
from binus_failsafe.dashboard_data import records as dashboard_records
from binus_failsafe.study_session import queue as study_queue


class Phase3Tests(unittest.TestCase):
    def test_study_queue_requires_open_nonassessment_and_fresh_completion(self):
        url = "https://lms.binus.ac.id/lms/course/c/session/s"
        collector = Collector(Mock(url=url),self.db,1,self.settings)
        slide = dict(id="slide",name="Deck",tabName="Slide",resourceType="Document",isAssessment=False,
                     classSessionId="s",isOpen=True,resourceStatus="publish",progressStatus=0)
        video = dict(slide,id="video",name="Recording",tabName="Video",resourceType="Video",progressStatus=2)
        rows = [slide,video,dict(slide,id="closed",isOpen=False),dict(video,id="form",isAssessment=True),
                dict(slide,id="unknown",isAssessment=None),dict(slide,id="forum",tabName="Forum")]
        collector.save_study_resources("c","s",rows)
        collector.save_study_resources("c","s",rows)
        groups = dashboard_records(self.db)
        materials = {e.key:e for e in groups["Study Materials"]}
        self.assertEqual(set(materials),{"c/s/slide","c/s/closed","c/s/video"})
        self.assertEqual(materials["c/s/slide"].values[0],"Deck")
        self.assertTrue(materials["c/s/slide"].study_available)
        self.assertFalse(materials["c/s/closed"].study_available)
        self.assertEqual(materials["c/s/closed"].values[-1],"Not open yet")
        self.assertTrue(all(e.url==url for e in materials.values()))
        self.assertEqual({e["title"] for e in study_queue(self.db,include_completed=True)},{"Deck","Recording"})
        self.assertEqual(groups["All assignments"][0].destination,"Open classroom")
        # A separate verified assessment page takes priority over its session.
        direct = "https://lms.binus.ac.id/lms/course/work/classId/c/resourceId/r/sessionId/s/0"
        self.db.execute("INSERT INTO assignment_views VALUES(1,1,?)",(direct,))
        self.assertEqual(dashboard_records(self.db)["All assignments"][0].url,direct)
        verified = dashboard_records(self.db)["All assignments"][0]
        self.assertEqual((verified.link,verified.values[-1]),("direct","Assignment page"))
        store_snapshot(self.db,dict(self.report,observed_at="2026-12-02"))
        queue = dashboard_records(self.db)["Study Materials"]
        self.assertTrue(all(not e.study_complete and e.values[4]=="Needs recheck"
                            and e.values[-1]=="Needs recheck" for e in queue))
        collector.page.url="https://lms.binus.ac.id/lms/course/c/session/other"
        with self.assertRaises(MaterialError):
            collector.save_study_resources("c","s",[])
        self.assertEqual(len(dashboard_records(self.db)["Study Materials"]),3)

    def test_unavailable_resource_is_separate_from_progress_and_deadline(self):
        collector = Collector(Mock(url="https://lms.binus.ac.id/lms/course/c/session/s"),self.db,1,self.settings)
        base = dict(id="later",name="Future note",tabName="Lecture Notes",resourceType="Pdf",isAssessment=False,
                    classSessionId="s",isOpen=False,resourceStatus="publish",progressStatus=0,
                    dueDate="2026-12-05T05:30:00Z")
        collector.save_study_resources("c","s",[base])
        self.assertEqual(study_queue(self.db),[])
        item, = study_queue(self.db,include_unavailable=True)
        self.assertEqual(item["availability"],"Not yet available")
        self.assertEqual(item["progress"],"Not started")
        self.assertEqual(item["due"],"2026-12-05T12:30:00+07:00")
        entry, = dashboard_records(self.db)["Study Materials"]
        self.assertFalse(entry.study_available)
        self.assertTrue(entry.study_unavailable)
        self.assertFalse(entry.study_unverified)
        self.assertFalse(entry.study_complete)
        self.assertEqual(entry.values[-1],"Not open yet")

        with self.db:
            self.db.execute("UPDATE study_batch SET automatic=1")
        collector.save_study_resources("c","s",[dict(base,isOpen=True)])
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM study_inbox").fetchone()[0],1)
        self.assertEqual([r["availability"] for r in study_queue(self.db)],["Available"])

    def test_unknown_schedule_is_visible_and_reviewable_when_resource_is_accessible(self):
        collector = Collector(Mock(url="https://lms.binus.ac.id/lms/course/c/session/s"),self.db,1,self.settings)
        row = dict(id="note",name="Lecture note",tabName="Lecture Notes",resourceType="Pdf",isAssessment=False,
                   classSessionId="s",isOpen=True,resourceStatus="publish",progressStatus=0)
        collector.save_study_resources("c","s",[row])
        with self.db:
            self.db.execute("UPDATE session_availability SET state='Available' WHERE class_id='c' AND session_id='s'")
            self.db.execute("UPDATE session_schedule SET status='Unverified',start_at=NULL WHERE class_id='c' AND session_id='s'")
        entry, = dashboard_records(self.db)["Study Materials"]
        self.assertEqual(entry.values[3],"1 (Unverified)")
        self.assertEqual(entry.values[-1],"Ready")
        self.assertTrue(entry.study_available)
        self.assertTrue(entry.study_session_available)
        self.assertTrue(entry.study_time_eligible)
        self.assertTrue(entry.study_unverified)
        self.assertFalse(entry.study_unavailable)
        self.assertEqual([r["resource_id"] for r in study_queue(self.db,active_only=True)],["note"])

    def test_unavailable_session_blocks_processing_even_if_resource_flag_is_stale(self):
        collector = Collector(Mock(url="https://lms.binus.ac.id/lms/course/c/session/s"),
                              self.db,1,self.settings)
        slide = dict(id="future",name="Future note",tabName="Lecture Notes",resourceType="Pdf",
                     isAssessment=False,classSessionId="s",isOpen=True,resourceStatus="publish",progressStatus=0)
        collector.save_study_resources("c","s",[slide])
        resource_state = self.db.execute(
            "SELECT state,observed_at FROM study_resource_availability WHERE class_id='c' AND session_id='s' AND resource_id='future'"
        ).fetchone()
        collector.current_class_id = "c"
        collector.set_session_availability({"id":"s"},"Not yet available")
        self.assertEqual(self.db.execute(
            "SELECT state,observed_at FROM study_resource_availability WHERE class_id='c' AND session_id='s' AND resource_id='future'"
        ).fetchone(),resource_state)
        self.assertEqual(study_queue(self.db),[])
        self.assertEqual([item["resource_id"] for item in study_queue(self.db,include_unavailable=True)],["future"])
        from binus_failsafe.study_jobs import set_automatic, note_discoveries, prepare
        with self.db:
            set_automatic(self.db,True)
            note_discoveries(self.db,[("c","s","future","Lecture Notes","Future note","Not started",None)],
                             {("c","s","future"):"Available"})
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM study_inbox").fetchone()[0],0)
        self.assertFalse(prepare(self.db,False))

    def test_disabled_session_is_not_a_sync_error_and_is_not_navigated(self):
        sessions = [
            dict(id="11111111-1111-1111-1111-111111111111",number="1",end_raw=None,end_at=None),
            dict(id="22222222-2222-2222-2222-222222222222",number="2",end_raw=None,end_at=None),
        ]
        course = dict(self.course,sessions=sessions)
        run = store_snapshot(self.db,dict(period="Odd",observed_at="2026-12-03",issues=[],
            classes=[course],obligations=[]))
        page = Mock(url=f"https://lms.binus.ac.id/lms/course/c/session/{sessions[0]['id']}")
        collector = Collector(page,self.db,run,self.settings)
        collector.offered_sessions = Mock(return_value={"1"})
        def read_session(*_args,**_kwargs):
            collector.sessions += 1
        collector.session = Mock(side_effect=read_session)
        collector.classroom(course)
        statuses = dict(self.db.execute("SELECT session_id,state FROM session_availability"))
        self.assertEqual(statuses[sessions[0]["id"]],"Available")
        self.assertEqual(statuses[sessions[1]["id"]],"Not yet available")
        self.assertEqual(collector.session.call_count,1)
        self.assertEqual((collector.errors,collector.sessions),(0,1))
        self.assertEqual(collector.skipped["not yet available sessions"],1)

    def test_classroom_timeout_is_reported_as_a_timeout_and_other_failures_keep_the_generic_reason(self):
        from playwright.sync_api import Error as PlaywrightError, TimeoutError as PlaywrightTimeout
        course = dict(self.course,sessions=[dict(id="11111111-1111-1111-1111-111111111111",number="1",end_raw=None,end_at=None)])
        run = store_snapshot(self.db,dict(period="Odd",observed_at="2026-12-03",issues=[],classes=[course],obligations=[]))
        collector = Collector(Mock(),self.db,run,self.settings)
        collector.attach, collector.recycle_page = Mock(), Mock()
        for failure in (PlaywrightTimeout("Page.wait_for_url: Timeout 35000ms exceeded."),PlaywrightError("Target closed")):
            collector.classroom = Mock(side_effect=failure)
            collector.collect({"classes":[course],"obligations":[]})
        reasons = [r[0] for r in self.db.execute("SELECT reason FROM material_errors WHERE run_id=? ORDER BY rowid",(run,))]
        self.assertEqual(reasons,["The classroom page did not respond in time.","Classroom navigation or schema mismatch."])

    def test_snapshot_normalizes_session_end_without_treating_it_as_release_time(self):
        course = dict(self.course,sessions=[dict(id="s",number="1",
            end_raw="2026-12-05T05:30:00Z",end_at="2026-12-05T12:30:00+07:00")])
        store_snapshot(self.db,dict(period="Odd",observed_at="2026-12-03",issues=[],
            classes=[course],obligations=[]))
        state,end_at = self.db.execute(
            "SELECT state,end_at FROM session_availability WHERE class_id='c' AND session_id='s'").fetchone()
        self.assertEqual((state,end_at),("Unknown","2026-12-05T12:30:00+07:00"))

    def test_v1_database_bootstraps_availability_tables_without_losing_rows(self):
        path = self.data/"database"/"legacy.sqlite3"
        with database(path) as old:
            store_snapshot(old,self.report)
            with old:
                run = old.execute("SELECT id FROM sync_runs ORDER BY id DESC LIMIT 1").fetchone()[0]
                old.execute("INSERT INTO classroom_views VALUES('c','s',?,?)",(run,self.course["url"]))
                old.execute("INSERT INTO study_resources VALUES('c','s','r','Slide','Deck','Not started',NULL)")
                old.execute("DROP TABLE study_resource_availability")
                old.execute("DROP TABLE session_availability")
                old.execute("DROP TABLE session_schedule")
                old.execute("PRAGMA user_version=1")
        with database(path) as upgraded:
            self.assertEqual(upgraded.execute("PRAGMA user_version").fetchone()[0],3)
            self.assertEqual(upgraded.execute("SELECT id FROM sessions").fetchone()[0],"s")
            self.assertEqual(upgraded.execute(
                "SELECT state FROM session_availability WHERE session_id='s'").fetchone()[0],"Unknown")
            self.assertEqual(upgraded.execute(
                "SELECT status FROM session_schedule WHERE session_id='s'").fetchone()[0],"Unverified")
            self.assertEqual(upgraded.execute(
                "SELECT state FROM study_resource_availability WHERE resource_id='r'").fetchone()[0],"Unknown")

    def test_v2_database_adds_session_schedule_without_losing_session_rows(self):
        path = self.data/"database"/"v2.sqlite3"
        with database(path) as old:
            store_snapshot(old,self.report)
            with old:
                old.execute("DROP TABLE session_schedule")
                old.execute("PRAGMA user_version=2")
        with database(path) as upgraded:
            self.assertEqual(upgraded.execute("PRAGMA user_version").fetchone()[0],3)
            self.assertEqual(upgraded.execute("SELECT id FROM sessions").fetchone()[0],"s")
            self.assertEqual(upgraded.execute(
                "SELECT status FROM session_schedule WHERE session_id='s'").fetchone()[0],"Unverified")

    def test_new_material_tab_requires_fresh_network_evidence(self):
        old = Mock()
        new = old.context.new_page.return_value
        collector = Collector(old,Mock(),1,Settings("https://lms.binus.ac.id/",5,1))
        collector.results[("session","Resource/Student")] = object()
        collector.recycle_page()
        old.close.assert_called_once()
        self.assertIs(collector.page,new)
        self.assertFalse(collector.results)
        network = new.context.new_cdp_session.return_value
        self.assertNotIn(call("Network.setCacheDisabled",{"cacheDisabled":True}),network.send.call_args_list)  # static assets stay cached; API data is fresh by headers and guarded
        network.send.assert_any_call("Network.setBypassServiceWorker",{"bypass":True})
        new.on.assert_called_once_with("response",collector.observe)

    def setUp(self):
        self.data = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.db = self.enterContext(database(self.data / "database" / "academic.sqlite3"))
        self.course = dict(class_id="c", period_id="p", period_code="2026", title="Example", course_id="component",
                           course_code="A", component="LEC", section="1", url="https://lms.binus.ac.id/",
                           sessions=[dict(id="s", number="1", end_raw=None)])
        self.assignment = dict(class_id="c", id="a", session_id="s", title="Lab", category="Assignment", mode="group",
                               start=None, due="2026-12-01", raw_status="Not Started", status="not_started",
                               restricted=False, assessment_list_url=self.course["url"])
        self.report = dict(period="Odd", observed_at="2026-12-01", issues=[], classes=[self.course], obligations=[self.assignment])
        store_snapshot(self.db, self.report)
        with self.db:
            self.db.execute("UPDATE session_availability SET state='Available'")
            self.db.execute("""UPDATE session_schedule SET start_at='2020-01-01T00:00:00+07:00',
                end_at='2035-01-01T23:59:00+07:00',delivery_mode='Online - OL',
                status='Verified',observed_at='2026-12-04T00:00:00+07:00'""")
        self.settings = Settings("https://lms.binus.ac.id/", 5, 1)
        self.item = Material("c", "s", "r", "../sample", "lecture_notes", f"https://{BLOB_HOST}/files/original.pdf?sig=test")

    def test_an_expired_link_needs_no_reload_because_nothing_is_downloaded(self):
        from unittest.mock import patch
        row = dict(id="r", classSessionId="s", isOpen=True, resourceStatus="publish", resourceType="Pdf",
                   url=self.item.url + "&se=2001-01-01T00:00:00Z", contentLength=10,
                   contentLastModifiedUtc="2026-11-01T00:00:00Z", name="n", tabName="Lecture Notes")
        main = dict(courseCode="A", sessionNumber="1", ssrComponent="LEC", resources=[row])
        collector = Collector(Mock(), self.db, 1, self.settings)
        c = dict(class_id="c", course_code="A", component="LEC", period_code="Odd")
        with patch("binus_failsafe.material_sync.reload") as reload, patch.object(collector, "response", side_effect=lambda sid, kind: main if kind == "Resource/Student" else []),                 patch("binus_failsafe.study_session.record_session_schedule"), patch.object(collector, "resources"),                 patch.object(collector, "save_study_resources"), patch("binus_failsafe.material_sync.cache_check"):
            collector.session(c, dict(id="s", number="1"))
        self.assertEqual(reload.call_count, 0)

    def test_material_metadata_is_recorded_without_download_or_signed_query(self):
        collector = Collector(Mock(), self.db, 1, self.settings)
        collector.record(self.item)
        collector.record(replace(self.item, title="Renamed"))  # repeat updates in place
        rows = self.db.execute("SELECT title,source_url,sha256 FROM materials").fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["title"], "Renamed")
        self.assertEqual(rows[0]["source_url"], f"https://{BLOB_HOST}/files/original.pdf")
        self.assertIsNone(rows[0]["sha256"])
        self.assertEqual(self.db.execute("SELECT count(*) FROM material_versions").fetchone()[0], 0)
        self.assertEqual(collector.material_records, 2)

    def test_material_from_an_unrecognized_origin_is_not_recorded(self):
        collector = Collector(Mock(), self.db, 1, self.settings)
        collector.record(replace(self.item, url="https://example.org/a.pdf?x=1"))
        self.assertEqual(self.db.execute("SELECT count(*) FROM materials").fetchone()[0], 0)
        self.assertEqual(collector.skipped["attachment from an unrecognized origin"], 1)
