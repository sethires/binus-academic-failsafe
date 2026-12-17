from base64 import b64encode
from contextlib import contextmanager, redirect_stdout
from io import BytesIO, StringIO
from pathlib import Path
from types import SimpleNamespace
import sys
import subprocess
import tkinter as tk
import time
import unittest
from unittest.mock import Mock, patch
import wave

from playwright.sync_api import sync_playwright

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"src"))
from binus_failsafe import study_batch as batch, study_jobs as jobs, study_session as study
from binus_failsafe.study_panel import BatchPanel
import test_study_session as fixtures


class BatchTests(unittest.TestCase):
    def setUp(self):
        fixtures.StudySessionTests.setUp(self)
        self.rows[0]["wording"] = "Minimum viewing time: 10 seconds"
        self.rows[1]["wording"] = "Watch the entire video"
        self.card = self.enterContext(patch.object(study,"material_card")).return_value
        self.card.inner_text.return_value = ""
        self.enterContext(patch.object(batch,"page_counter",return_value=[0]))
        self.waits = self.enterContext(patch.object(batch,"settle"))

    def prepare(self):
        with self.db:
            self.assertTrue(jobs.prepare(self.db,False))
            self.db.execute("UPDATE study_batch SET state='Running'")
        page = Mock()
        page.url = self.url
        page.is_closed.return_value = False
        page.context.pages = [page]
        return page

    def test_one_browser_grouped_verification_and_incomplete_retention(self):
        page = self.prepare()
        @contextmanager
        def browser(*args,**kwargs):
            yield page
        fresh = [dict(self.rows[0],progressStatus=2),dict(self.rows[1],progressStatus=1)]
        read = Mock(side_effect=[self.rows,fresh])
        show = Mock(side_effect=[None,batch.DiscoveryError("Playback was blocked.")])
        with patch.object(batch,"verified_page",side_effect=browser) as opened, patch.object(batch,"gaming",return_value=False), \
             patch.object(study,"classroom",read),patch.object(study,"open_card",return_value=page),patch.object(batch,"display",show):
            batch.process(self.db,None,SimpleNamespace(schedule=None))
        self.assertEqual([c.args[2]["resource_id"] for c in show.call_args_list],["s1","v1"])
        self.assertEqual(opened.call_count,1)
        self.assertEqual(read.call_count,2)
        self.assertEqual([r["progress"] for r in study.queue(self.db)],["In progress"])
        result = jobs.snapshot(self.db)
        self.assertEqual((result["state"],result["total"],result["processed"],result["confirmed"],result["failed"]),
                         ("Finished",2,2,1,1))

    def test_process_all_stage_timings_include_catalog_revisit_for_verification(self):
        import json
        from pathlib import Path
        import tempfile
        from binus_failsafe.navigation_telemetry import NavigationTelemetry, goto
        from test_navigation_telemetry import Page as TelemetryPage
        from binus_failsafe import study_inventory

        class Clock:
            value = 0.0
            def __call__(self):
                self.value += 0.1
                return self.value

        self.prepare()
        with self.db:
            self.db.execute("UPDATE study_stage SET scope='refresh'")
            self.db.execute("DELETE FROM study_inventory_check")
        self.assertEqual(self.db.execute("SELECT scope FROM study_stage").fetchone()[0],"refresh")
        self.assertEqual(self.db.execute("SELECT count(*) FROM study_inventory_check").fetchone()[0],0)
        page = TelemetryPage()
        page.url = self.url
        page.main_frame.url = self.url
        page.context = SimpleNamespace(pages=[page])
        group = NavigationTelemetry.group("TEST", "LEC", "1")
        room = dict(class_id="c",session_id="s",course_code="TEST",component="LEC",number="1")

        def refresh_inventory(db,tab_for,check,on_room,telemetry):
            check()
            loaded = tab_for(0)
            goto(loaded,self.url,"refresh study material catalog",group=group)
            on_room(loaded,room,self.rows)
            return 1,[]

        @contextmanager
        def browser(*_,**kwargs):
            kwargs["telemetry"].attach_page(page)
            yield page

        def verify_catalog(loaded,item,db=None):
            goto(loaded,item["url"],"refresh study material catalog")
            return [dict(self.rows[0],progressStatus=2),dict(self.rows[1],progressStatus=2)]

        with tempfile.TemporaryDirectory() as directory:
            original_init = NavigationTelemetry.__init__
            def timed_init(telemetry,**kwargs):
                kwargs["log_dir"] = Path(directory)
                kwargs["clock"] = Clock()
                original_init(telemetry,**kwargs)
            with patch.object(NavigationTelemetry,"__init__",new=timed_init), \
                 patch.object(batch,"verified_page",side_effect=browser),patch.object(batch,"gaming",return_value=False), \
                 patch.object(study_inventory,"refresh_rooms",side_effect=refresh_inventory), \
                 patch.object(study,"classroom",side_effect=verify_catalog) as catalog, \
                 patch.object(batch,"viewing_plan",return_value=((0,1.0,False),"")), \
                 patch.object(study,"launch_item",return_value=page),patch.object(batch,"display"):
                batch.process(self.db,None,SimpleNamespace(schedule=None,navigation_detail=False))
            log_path, = Path(directory).glob("navigation-telemetry-*.json")
            report = json.loads(log_path.read_text(encoding="utf-8"))

        self.assertEqual(catalog.call_count,1)
        self.assertEqual(jobs.control(self.db)["state"],"Finished")
        self.assertEqual(report["total_navigations"],2,report)
        self.assertEqual(report["unique_url_count"],1)
        self.assertEqual(report["repeated_visits"][0]["repeat_count"],1)
        self.assertEqual(report["operation_counts_by_reason"]["batch process classroom group"],1)
        for reason in ("batch process material","batch check current material status",
                       "batch check resource availability","batch read material instructions",
                       "batch open material viewer","batch render or play material",
                       "batch verify classroom progress"):
            expected = 1 if reason == "batch verify classroom progress" else 2
            self.assertEqual(report["operation_counts_by_reason"][reason],expected)
            self.assertGreater(report["operation_elapsed_ms_by_reason"][reason],0)
        self.assertEqual(report["groups"][0]["class_code"],"TEST")

    def test_video_plans_seek_to_the_end_unless_whole_video_viewing_is_stated(self):
        page=self.prepare()
        slide,video=study.queue(self.db)
        bare=dict(self.rows[1],wording=None,warningWordings=None,duration="682")
        self.assertEqual(batch.viewing_plan(page,video,bare),((682,1.0,True),""))
        self.assertIsNone(batch.viewing_plan(page,video,dict(bare,duration=None))[0])
        # a permitted speed never speeds the final second up
        self.assertEqual(batch.viewing_plan(page,video,dict(bare,warningWordings="Permitted playback speed: 2x"))[0],(682,1.0,True))
        # unrecognised instructions are reviewed, never seeked past
        plan,message=batch.viewing_plan(page,video,dict(bare,warningWordings="Quiz after viewing"))
        self.assertIsNone(plan)
        self.assertIn("need manual interpretation: quiz after viewing",message)
        # a stated whole-video requirement still means natural playback with no seeking
        self.assertEqual(batch.viewing_plan(page,video,dict(bare,wording="Watch the entire video"))[0],(682,1.0,False))

    def run_group(self,rows,after,display,feed=None):
        page=self.prepare()
        feed=feed or [rows]+[after]*12
        with patch.object(study,"classroom",side_effect=feed) as reads,patch.object(study,"open_card",return_value=page), \
             patch.object(batch,"display",display) as show:
            batch.classroom_batch(self.db,page,study.queue(self.db),Mock())
        self.reads=reads
        return show,dict(self.db.execute("SELECT kind,outcome FROM study_batch_items").fetchall())

    def bare(self):
        return [self.rows[0],dict(self.rows[1],wording=None,warningWordings=None,duration="30")]

    def failure_text(self,kind):
        return self.db.execute("SELECT failure FROM study_batch_items WHERE kind=?",(kind,)).fetchone()[0]

    def test_unstated_video_that_binus_does_not_confirm_is_retried_then_needs_review(self):
        rows=self.bare()
        still=[rows[0],dict(rows[1],progressStatus=1)]
        show,outcome=self.run_group(rows,still,Mock())
        calls=[c for c in show.call_args_list if c.args[2]["kind"]=="Video"]
        self.assertEqual(len(calls),batch.MAX_ATTEMPTS)
        self.assertTrue(all(c.kwargs["tail"] is True and c.args[4:6]==(30,1.0) for c in calls))  # never full-length playback
        self.assertEqual(outcome["Video"],"Review")
        self.assertIn("3 of 3 attempts",self.failure_text("Video"))
        self.assertEqual([c.args[1] for c in self.waits.call_args_list],list(batch.RETRY_DELAYS))
        self.assertEqual(jobs.snapshot(self.db)["retryable"],0)

    def test_completion_confirmed_by_binus_after_the_last_second_is_recorded_as_completed(self):
        rows=self.bare()
        confirmed=[dict(self.rows[0],progressStatus=2),dict(rows[1],progressStatus=2)]
        show,outcome=self.run_group(rows,confirmed,Mock())
        self.assertEqual(outcome["Video"],"Completed")
        self.assertEqual(self.failure_text("Video"),"")
        self.assertEqual(show.call_count,2)  # one attempt each
        self.waits.assert_not_called()

    def test_restricted_seeking_needs_review_without_retry_or_replay_and_does_not_block_others(self):
        rows=self.bare()
        def refuse(page,viewer,item,monitor,seconds,rate=1.0,*,format=".pptx",tail=False):
            if item["kind"]=="Video":
                raise batch.SeekRestricted("Seeking is restricted: The player does not allow seeking to the end.")
        show,outcome=self.run_group(rows,rows,Mock(side_effect=refuse))
        self.assertEqual(sum(c.args[2]["kind"]=="Video" for c in show.call_args_list),1)  # permanent: not retried
        self.assertEqual(outcome["Video"],"Review")
        self.assertIn("Seeking is restricted",self.failure_text("Video"))
        self.assertIn("1 of 3 attempts",self.failure_text("Video"))
        self.assertEqual(outcome["Slide"],"Review")  # the slide was still handled
        self.assertEqual(jobs.snapshot(self.db)["retryable"],0)

    def test_temporary_failure_is_retried_after_a_status_recheck_and_can_succeed(self):
        rows=self.bare()
        outcomes=[batch.Transient("Slide viewer closed or changed."),None]
        def flaky(page,viewer,item,monitor,seconds,rate=1.0,*,format=".pptx",tail=False):
            if item["kind"]=="Slide":
                step=outcomes.pop(0)
                if step: raise step
        done=[dict(self.rows[0],progressStatus=2),dict(rows[1],progressStatus=2)]
        # initial read, verification 1 (unfinished), recheck before attempt 2 (unfinished), verification 2 (completed)
        show,outcome=self.run_group(rows,None,Mock(side_effect=flaky),feed=[rows,rows,rows,done])
        self.assertEqual(sum(c.args[2]["kind"]=="Slide" for c in show.call_args_list),2)  # failed once, then succeeded
        self.assertEqual(outcome["Slide"],"Completed")

    def test_binus_status_is_rechecked_before_a_retry_and_a_completed_item_is_not_processed_again(self):
        rows=self.bare()
        def fail_once(page,viewer,item,monitor,seconds,rate=1.0,*,format=".pptx",tail=False):
            if item["kind"]=="Slide":
                raise batch.Transient("Native document rendering could not be verified within 35 seconds.")
        # first read (before attempt 1): unfinished; the verification and the recheck report the slide completed
        done=[dict(self.rows[0],progressStatus=2),dict(rows[1],progressStatus=2)]
        show,outcome=self.run_group(rows,done,Mock(side_effect=fail_once))
        self.assertEqual(sum(c.args[2]["kind"]=="Slide" for c in show.call_args_list),1)
        self.assertEqual(outcome["Slide"],"Completed")
        self.waits.assert_not_called()  # nothing left to retry

    def test_persistent_technical_error_fails_after_three_attempts_and_stays_retryable_by_the_owner(self):
        rows=self.bare()
        def always(page,viewer,item,monitor,seconds,rate=1.0,*,format=".pptx",tail=False):
            raise batch.Transient("Native document rendering could not be verified within 35 seconds.")
        show,outcome=self.run_group(rows,rows,Mock(side_effect=always))
        self.assertEqual(sum(c.args[2]["kind"]=="Slide" for c in show.call_args_list),3)
        self.assertEqual(sum(c.args[2]["kind"]=="Video" for c in show.call_args_list),3)
        text=self.failure_text("Slide")
        self.assertIn("could not be verified within 35 seconds",text)
        self.assertIn("3 of 3 attempts",text)
        self.assertNotEqual(outcome["Slide"],"Review")
        snapshot=jobs.snapshot(self.db)
        self.assertEqual((snapshot["failed"],snapshot["retryable"]),(2,2))

    def test_permanent_restrictions_are_not_retried(self):
        rows=self.bare()
        def blocked(page,viewer,item,monitor,seconds,rate=1.0,*,format=".pptx",tail=False):
            raise batch.DiscoveryError("Native player blocked playback, including muted playback.")
        show,outcome=self.run_group(rows,rows,Mock(side_effect=blocked))
        self.assertEqual(show.call_count,2)  # one attempt per item
        self.assertIn("1 of 3 attempts",self.failure_text("Video"))
        self.waits.assert_not_called()

    def test_a_failure_does_not_stop_unrelated_items_during_retries(self):
        rows=self.bare()
        def video_always_fails(page,viewer,item,monitor,seconds,rate=1.0,*,format=".pptx",tail=False):
            if item["kind"]=="Video":
                raise batch.Transient("Viewer closed or changed.")
        after=[dict(self.rows[0],progressStatus=2),rows[1]]
        show,outcome=self.run_group(rows,after,Mock(side_effect=video_always_fails))
        self.assertEqual(outcome["Slide"],"Completed")
        self.assertEqual(sum(c.args[2]["kind"]=="Video" for c in show.call_args_list),3)
        self.assertIn("3 of 3 attempts",self.failure_text("Video"))

    def test_notes_and_supporting_files_needing_owner_review_are_not_replayed(self):
        item=dict(class_id="c",session_id="s",resource_id="n",kind="Lecture Notes",title="LN",course_title="Course",course_code="TEST")
        with self.db:
            self.db.execute("INSERT INTO study_resources VALUES('c','s','n','Lecture Notes','LN','Not started',NULL)")
            self.db.execute("INSERT INTO study_batch_items(class_id,session_id,resource_id,title,kind) VALUES('c','s','n','LN','Lecture Notes')")
        pending=[(item,"",False,False,True,True,"Not started")]
        again=[]
        with patch.object(study,"progress_of",return_value="In progress"),patch.object(batch,"catalog",return_value=([],"")):
            batch.conclude(self.db,Mock(),[item],pending,1,again)
        self.assertEqual(again,[])
        row=self.db.execute("SELECT outcome,failure FROM study_batch_items WHERE resource_id='n'").fetchone()
        self.assertEqual(row["outcome"],"Review")
        self.assertIn("Review & complete",row["failure"])
        self.assertIn("1 of 3 attempts",row["failure"])

    def test_document_kinds_retry_technical_failures_but_never_replay_for_owner_review(self):
        for number,kind in enumerate(("Lecture Notes","Supporting Material","Slide","Video")):
            with self.subTest(kind=kind):
                rid=f"k{number}"
                item=dict(class_id="c",session_id="s",resource_id=rid,kind=kind,title=kind,course_title="Course",course_code="TEST")
                with self.db:
                    self.db.execute("INSERT INTO study_resources VALUES('c','s',?,?,?,'Not started',NULL)",(rid,kind,kind))
                    self.db.execute("INSERT INTO study_batch_items(class_id,session_id,resource_id,title,kind) VALUES('c','s',?,?,?)",(rid,kind,kind))
                with patch.object(study,"progress_of",return_value="Not started"),patch.object(batch,"catalog",return_value=([],"")):
                    # a temporary technical failure is retried for every kind until the third attempt
                    for attempt,expect_retry in ((1,True),(2,True),(3,False)):
                        again=[]
                        batch.conclude(self.db,Mock(),[item],[(item,"Waiting for document render — Viewer closed or changed.",False,False,True,True,"Not started")],attempt,again)
                        self.assertEqual(bool(again),expect_retry)
                    final=self.db.execute("SELECT outcome,failure FROM study_batch_items WHERE resource_id=?",(rid,)).fetchone()
                    self.assertNotIn(final["outcome"],("Completed","Review","pending"))
                    self.assertIn("3 of 3 attempts",final["failure"])
                    # a rendered item that BINUS leaves unfinished: tracked kinds retry, owner-review kinds stop at once
                    again=[]
                    batch.conclude(self.db,Mock(),[item],[(item,"",False,False,True,True,"Not started")],1,again)
                    self.assertEqual(bool(again),kind in ("Slide","Video"))
        self.assertIsNone(batch.document_format({"resourceType":"Link"},dict(kind="Supporting Material"))[0])

    def test_pause_during_the_retry_wait_leaves_unfinished_items_pending(self):
        rows=self.bare()
        page=self.prepare()
        self.waits.side_effect=batch.Interrupted
        with patch.object(study,"classroom",side_effect=[rows]+[rows]*6),patch.object(study,"open_card",return_value=page), \
             patch.object(batch,"display") as show,self.assertRaises(batch.Interrupted):
            batch.classroom_batch(self.db,page,study.queue(self.db),Mock())
        self.assertEqual(show.call_count,2)  # no second attempt after the pause
        self.assertEqual(self.db.execute("SELECT count(*) FROM study_batch_items WHERE outcome='pending'").fetchone()[0],2)

    def test_recheck_failure_gets_a_fresh_page_and_closed_window_is_replaced(self):
        rows=self.bare()
        page=self.prepare()
        fresh=Mock(url=self.url)
        fresh.is_closed.return_value=False
        fresh.context.pages=[fresh]
        page.context.new_page.return_value=fresh
        # a closed page is replaced before any work starts
        page.is_closed.return_value=True
        with patch.object(study,"classroom",side_effect=[rows]+[rows]*8),patch.object(study,"open_card",return_value=fresh), \
             patch.object(batch,"display"),patch.object(batch,"configure_read_page") as configure:
            result=batch.classroom_batch(self.db,page,study.queue(self.db),Mock())
        self.assertIs(result,fresh)
        configure.assert_called()

    def test_a_window_that_cannot_be_replaced_stops_the_group_and_leaves_items_pending(self):
        page=self.prepare()
        page.is_closed.return_value=True
        page.context.new_page.side_effect=batch.BrowserError("closed")
        with patch.object(study,"classroom") as reads,self.assertRaises(batch.BrowserError):
            batch.classroom_batch(self.db,page,study.queue(self.db),Mock())
        reads.assert_not_called()
        self.assertEqual(self.db.execute("SELECT count(*) FROM study_batch_items WHERE outcome='pending'").fetchone()[0],2)

    def test_blocked_states_are_decided_in_one_place(self):
        item=dict(progress="Not started",availability="Available",session_availability="Available",
                  completion_time_eligible=1,session_time_status="Active")
        self.assertIsNone(batch.blocked(item))
        self.assertEqual(batch.blocked(dict(item,progress="Completed")),("Completed",""))
        self.assertEqual(batch.blocked(item,progress="Optional"),("Optional",""))
        self.assertEqual(batch.blocked(dict(item,completion_time_eligible=0,session_time_status="Future")),("Not yet available",""))
        self.assertEqual(batch.blocked(dict(item,completion_time_eligible=0,session_time_status="Unknown"))[0],"Unverified")
        self.assertEqual(batch.blocked(dict(item,session_availability="Not yet available")),("Not yet available",""))
        self.assertEqual(batch.blocked(dict(item,session_availability="Unknown"))[0],"Unverified")
        self.assertEqual(batch.blocked(item,availability="Unavailable")[0],"Unverified")
        self.assertEqual(batch.blocked(item,availability="Not yet available"),("Not yet available",""))

    def test_one_unexpected_failure_does_not_block_the_next_resource(self):
        page=self.prepare()
        def plan(page,item,row):
            if item["kind"]=="Slide":
                raise KeyError("odd catalog field")
            return (0,1,False),""
        with patch.object(study,"classroom",side_effect=[self.rows]*12),patch.object(study,"open_card",return_value=page),              patch.object(batch,"viewing_plan",side_effect=plan),patch.object(batch,"display") as show:
            batch.classroom_batch(self.db,page,study.queue(self.db),Mock())
        self.assertTrue(all(c.args[2]["kind"]=="Video" for c in show.call_args_list))
        self.assertGreaterEqual(show.call_count,1)  # the video was processed although the slide failed
        failures=dict(self.db.execute("SELECT title,failure FROM study_batch_items").fetchall())
        self.assertTrue(any("KeyError" in text and "1 of 3 attempts" in text for text in failures.values()))

    def test_changed_assessment_and_uncertain_result(self):
        page=self.prepare()
        with patch.object(study,"classroom",side_effect=[[dict(self.rows[0],isAssessment=True),self.rows[1]],[]]), \
             patch.object(study,"open_card",return_value=page) as launch,patch.object(batch,"display"):
            batch.classroom_batch(self.db,page,study.queue(self.db),Mock())
        self.assertEqual(launch.call_count,1)
        self.assertEqual(launch.call_args.args[1]["kind"],"Video")
        self.assertEqual(len(study.queue(self.db)),2)
        self.assertEqual(jobs.snapshot(self.db)["failed"],2)

    def test_slide_duration_does_not_block_render_or_imply_completion(self):
        page=self.prepare()
        rows = [dict(r,wording=None,duration="600") for r in self.rows]
        with patch.object(study,"classroom",return_value=rows),patch.object(study,"open_card",return_value=page) as opened, \
             patch.object(batch,"display") as render:
            batch.classroom_batch(self.db,page,study.queue(self.db),Mock())
        self.assertEqual(opened.call_count,6)  # slide and video, 3 attempts each: BINUS never reports completion
        self.assertEqual(render.call_args_list[0].args[4],0)
        result=jobs.snapshot(self.db)
        self.assertEqual((result["review"],result["failed"],result["retryable"]),(2,0,0))
        self.assertEqual(len(study.queue(self.db)),2)

    def test_retry_failed_excludes_confirmed_and_unresolved(self):
        self.prepare()
        with self.db:
            self.db.execute("UPDATE study_batch SET state='Finished'")
            self.db.execute("UPDATE study_batch_items SET outcome='Completed' WHERE kind='Slide'")
            self.db.execute("UPDATE study_batch_items SET outcome='Unverified',failure='Network timeout' WHERE kind='Video'")
        with patch.object(jobs,"spawn",return_value=SimpleNamespace(pid=batch.os.getpid())) as launch:
            jobs.request(self.db,"Retry Failed")
            jobs.request(self.db,"Retry Failed")
            launch.assert_called_once()
        self.assertEqual([r[0] for r in self.db.execute("SELECT outcome FROM study_batch_items ORDER BY rowid")],
                         ["Completed","pending"])

    def test_resource_closed_before_batch_is_not_opened_or_counted_as_failure(self):
        page=self.prepare()
        slide=study.queue(self.db)[0]
        rows=[dict(self.rows[0],isOpen=False),self.rows[1]]
        with patch.object(study,"open_card") as opened,patch.object(batch,"display") as display:
            batch.classroom_batch(self.db,page,[slide],Mock(),initial_rows=rows)
        opened.assert_not_called()
        display.assert_not_called()
        outcome,failure=self.db.execute(
            "SELECT outcome,failure FROM study_batch_items WHERE resource_id='s1'").fetchone()
        self.assertEqual((outcome,failure),("Not yet available",""))
        result=jobs.snapshot(self.db)
        self.assertEqual((result["not_available"],result["failed"]),(1,0))
        self.assertNotIn("s1",[r["resource_id"] for r in study.queue(self.db)])

    def test_resource_classification_keeps_session_access_download_and_progress_separate(self):
        item=dict(study.queue(self.db)[0],session_availability="Not yet available")
        row=dict(self.rows[0],url="https://stbm7resourcesprod.blob.core.windows.net/fixture/notes.pdf")
        result=batch.classify_material(item,row)
        self.assertEqual(result["session_visibility"],"Not yet available")
        self.assertEqual(result["resource_access"],"Available")
        self.assertEqual(result["download_capability"],"supported direct file")
        self.assertEqual(result["download_eligibility"],"candidate")
        self.assertEqual(result["lms_progress"],"Not started")
        self.assertEqual(result["completion_eligibility"],"blocked: session not visible")

        item["session_availability"]="Available"
        result=batch.classify_material(item,dict(row,progressStatus=2))
        self.assertEqual(result["download_eligibility"],"candidate")
        self.assertEqual(result["lms_progress"],"Completed")
        self.assertEqual(result["completion_eligibility"],"not eligible: completed or optional")

    def test_unknown_schedule_does_not_block_accessible_processing_discovery(self):
        with self.db:
            self.db.execute("UPDATE session_schedule SET status='Unverified',start_at=NULL")
        item=study.queue(self.db,active_only=True)[0]
        row=dict(self.rows[0],url="https://stbm7resourcesprod.blob.core.windows.net/fixture/notes.pdf")
        result=batch.classify_material(item,row)
        self.assertEqual(item["session_time_status"],"Unknown")
        self.assertTrue(item["completion_time_eligible"])
        self.assertEqual(result["download_eligibility"],"candidate")
        self.assertFalse(result["completion_eligibility"].startswith("blocked: session start"))
        jobs.set_automatic(self.db,True)
        with self.db:
            jobs.note_discoveries(self.db,[("c","s","later","Video","Later","Not started",None)],
                                  {("c","s","later"):"Available"})
            self.db.execute("INSERT INTO study_resources VALUES('c','s','later','Video','Later','Not started',NULL)")
            self.db.execute("INSERT INTO study_resource_availability VALUES('c','s','later','Available','2026-12-05')")
            self.db.execute("UPDATE sync_runs SET material_status='complete' WHERE id=(SELECT max(id) FROM sync_runs)")
        self.assertEqual(self.db.execute("SELECT count(*) FROM study_inbox").fetchone()[0],1)
        self.assertTrue(jobs.prepare(self.db,True))

    def test_future_accessible_resource_keeps_explicit_release_eligibility(self):
        with self.db:
            self.db.execute("UPDATE session_schedule SET start_at='2099-01-01T00:00:00+07:00'")
        item=study.queue(self.db)[0]
        row=dict(self.rows[0],url="https://stbm7resourcesprod.blob.core.windows.net/fixture/notes.pdf")
        result=batch.classify_material(item,row)
        self.assertEqual(item["session_time_status"],"Future")
        self.assertEqual(result["resource_access"],"Available")
        self.assertEqual(result["download_eligibility"],"candidate")
        self.assertTrue(item["completion_time_eligible"])
        self.assertFalse(result["completion_eligibility"].startswith("blocked: future"))
        self.assertEqual([r["resource_id"] for r in study.queue(self.db,active_only=True)],
                         ["s1","v1"])
        jobs.set_automatic(self.db,True)
        with self.db:
            jobs.note_discoveries(self.db,[("c","s","later","Slide","Later","Not started",None)],
                                  {("c","s","later"):"Available"})
        self.assertEqual(self.db.execute("SELECT count(*) FROM study_inbox").fetchone()[0],1)
        self.assertFalse(jobs.prepare(self.db,True))

    def test_future_unavailable_resource_is_excluded_from_automatic_queue(self):
        with self.db:
            self.db.execute("UPDATE session_schedule SET start_at='2099-01-01T00:00:00+07:00'")
            self.db.execute("UPDATE study_resource_availability SET state='Not yet available' WHERE resource_id='s1'")
        item=next(r for r in study.queue(self.db,include_unavailable=True)
                  if r["resource_id"]=="s1")
        self.assertFalse(item["completion_time_eligible"])
        self.assertNotIn("s1",[r["resource_id"] for r in study.queue(self.db,active_only=True)])
        jobs.set_automatic(self.db,True)
        with self.db:
            jobs.note_discoveries(self.db,[("c","s","later","Slide","Later","Not started",None)],
                                  {("c","s","later"):"Not yet available"})
        self.assertEqual(self.db.execute("SELECT count(*) FROM study_inbox").fetchone()[0],0)

    def test_future_session_rejects_previously_queued_items_before_viewer_processing(self):
        page=self.prepare()
        with self.db:
            self.db.execute("UPDATE session_schedule SET start_at='2099-01-01T00:00:00+07:00'")
            self.db.execute("UPDATE study_resource_availability SET state='Not yet available'")
        room={"class_id":"c","session_id":"s"}
        with patch.object(batch,"classroom_batch") as process:
            batch.process_room(self.db,page,room,self.rows,"all",Mock())
        process.assert_not_called()
        outcomes=dict(self.db.execute("SELECT resource_id,outcome FROM study_batch_items"))
        self.assertEqual(outcomes,{"s1":"Not yet available","v1":"Not yet available"})

    def test_process_all_dry_run_refreshes_once_without_actions_or_production_writes(self):
        import json
        import tempfile
        from pathlib import Path
        from binus_failsafe import study_inventory
        from binus_failsafe.navigation_telemetry import NavigationTelemetry, goto
        from test_navigation_telemetry import Page as TelemetryPage

        with self.db:
            self.db.execute("UPDATE sync_runs SET material_status='complete'")
        page=TelemetryPage()
        page.context=SimpleNamespace(pages=[page])
        before={
            name:[tuple(row) for row in self.db.execute(f"SELECT * FROM {name}")]
            for name in ("study_resources","study_resource_availability","study_checks",
                         "study_inventory_check","study_batch","study_batch_items")
        }

        @contextmanager
        def browser(*_,**kwargs):
            kwargs["telemetry"].attach_page(page)
            yield page

        def read_catalog(loaded,room,db=None):
            goto(loaded,room["url"],"refresh study material catalog",wait_until="domcontentloaded")
            return self.rows

        with tempfile.TemporaryDirectory() as directory:
            telemetry_type=NavigationTelemetry
            def make_telemetry(**kwargs):
                return telemetry_type(log_dir=Path(directory),**kwargs)
            output=StringIO()
            with patch.object(batch,"verified_page",side_effect=browser), \
                 patch.object(batch,"gaming",return_value=False), \
                 patch.object(batch,"NavigationTelemetry",side_effect=make_telemetry), \
                 patch.object(study,"classroom",side_effect=read_catalog) as catalog, \
                 patch.object(study,"launch_item") as launch, \
                 patch.object(study,"open_card") as open_card, \
                 patch.object(study,"continue_to_viewer") as continue_viewer, \
                 patch.object(batch,"display") as display, \
                 patch.object(study,"check_selected") as completion_action, \
                 redirect_stdout(output):
                result=batch.dry_run(self.db,Path(directory),SimpleNamespace(
                    schedule=None,navigation_detail=False))
            report_path,=Path(directory).glob("navigation-telemetry-*.json")
            report=json.loads(report_path.read_text(encoding="utf-8"))

        self.assertEqual(result,0)
        self.assertEqual(catalog.call_count,1)
        self.assertEqual(page.context.pages,[page])
        for action in (launch,open_card,continue_viewer,display,completion_action):
            action.assert_not_called()
        after={
            name:[tuple(row) for row in self.db.execute(f"SELECT * FROM {name}")]
            for name in before
        }
        self.assertEqual(after,before)
        self.assertEqual(report["total_navigations"],1)
        self.assertEqual(report["navigation_reasons"],{"refresh study material catalog":1})
        self.assertEqual(report["operation_counts_by_reason"]["batch process classroom group"],1)
        self.assertIn("Viewer opens, rendering/playback",output.getvalue())
        self.assertNotIn("Slides",output.getvalue())

    def test_study_batch_dry_run_cli_uses_read_only_database_dispatch(self):
        import sqlite3
        import tempfile
        from contextlib import nullcontext
        from pathlib import Path
        from binus_failsafe import __main__ as cli

        with tempfile.TemporaryDirectory() as directory:
            data=Path(directory)
            path=data/"database"/"academic.sqlite3"
            path.parent.mkdir()
            sqlite3.connect(path).close()
            with patch.object(cli,"DATA",data),patch.object(cli,"private_root",return_value=data), \
                 patch.object(cli,"load_settings",return_value=SimpleNamespace()), \
                 patch.object(cli,"execution_lock",return_value=nullcontext()), \
                 patch("binus_failsafe.study_batch.dry_run",return_value=0) as dry_run, \
                 patch.object(cli,"database") as writable_database, \
                 patch.object(cli.sys,"argv",["binus","study-batch","--dry-run"]):
                self.assertEqual(cli.main(),0)
            dry_run.assert_called_once()
            writable_database.assert_not_called()

    def test_document_and_notes_scope_keep_videos_out_of_the_worker_queue(self):
        with self.db:
            self.db.execute("INSERT INTO study_resources VALUES('c','s','note','Lecture Notes','Reading','Not started',NULL)")
            self.db.execute("INSERT INTO study_resource_availability VALUES('c','s','note','Available','2026-12-04')")
            self.assertTrue(jobs.prepare(self.db,False,scope="documents"))
            self.assertCountEqual([r[0] for r in self.db.execute("SELECT kind FROM study_batch_items")],["Lecture Notes","Slide"])
            self.assertTrue(jobs.prepare(self.db,False,scope="notes"))
            self.assertEqual([r[0] for r in self.db.execute("SELECT kind FROM study_batch_items")],["Lecture Notes"])

    def test_optional_recording_and_required_supplement_remain_distinct(self):
        from binus_failsafe.material_sync import study_kind,study_progress,save_recording_links
        original = dict(self.rows[0],id="extra",name="Zoom Recording",tabName="Additional Resource",
                        resourceType="Link",isAssessment=None,resourceStatus=None,
                        url="https://binusianorg.sharepoint.com/sites/learn/recording.mp4?token=secret")
        self.assertEqual(study_kind(original,"s"),"Additional Resource")
        self.assertEqual(study_progress(original),"Optional")
        self.assertEqual(study_progress(dict(original,isRequired=True)),"Not started")
        self.assertEqual(study_progress(dict(original,name="Miscellaneous worksheet")),"Not started")
        self.assertIsNone(study_kind(dict(original,assessmentId="test"),"s"))
        with self.db:
            save_recording_links(self.db,"c","s",[original])
            self.db.execute("UPDATE study_resources SET progress='Optional' WHERE resource_id='s1'")
        self.assertCountEqual([r["resource_id"] for r in study.queue(self.db,include_completed=True)],["v1","old"])
        self.assertEqual(self.db.execute("SELECT url FROM study_recordings").fetchone()[0],
                         "https://binusianorg.sharepoint.com/sites/learn/recording.mp4")

    def test_verified_render_receipt_prevents_reopening_same_version(self):
        page=self.prepare()
        slide=study.queue(self.db)[0]
        with self.db:
            self.db.execute("INSERT INTO study_render_receipts VALUES('c','s','s1','version')")
        rows=[dict(self.rows[0],contentLastModifiedUtc="version",progressStatus=1)]
        with patch.object(study,"classroom",return_value=rows),patch.object(study,"open_card") as opened:
            batch.classroom_batch(self.db,page,[slide],Mock())
        opened.assert_not_called()
        self.assertEqual(study.queue(self.db)[0]["progress"],"In progress")
        outcome, reason = self.db.execute("SELECT outcome,failure FROM study_batch_items WHERE resource_id='s1'").fetchone()
        self.assertEqual(outcome,"Review")
        self.assertIn("Previously rendered",reason)

    def test_selected_recheck_reads_only_exact_resource(self):
        page = self.prepare()
        @contextmanager
        def browser(*_,**kwargs):
            yield page
        listing=[dict(self.rows[0],progressStatus=2),dict(self.rows[1],progressStatus=2)]
        with patch.object(study,"verified_page",side_effect=browser), \
             patch.object(study,"classroom",return_value=listing) as read:
            self.assertEqual(study.check_selected(self.db,None,None,"c/s/s1"),0)
            with self.assertRaises(batch.DiscoveryError):
                study.check_selected(self.db,None,None,"c/s/missing")
        read.assert_called_once()
        self.assertEqual([r["resource_id"] for r in study.queue(self.db)],["v1"])

    def test_reviewed_action_clicks_exact_row_once_and_rechecks(self):
        page = self.prepare()
        row = self.card.locator.return_value.filter.return_value
        row.count.return_value = 1
        label = row.get_by_text.return_value
        label.count.return_value = 1
        control = label.locator.return_value
        control.count.return_value = 1
        @contextmanager
        def browser(*_,**kwargs):
            yield page
        with patch.object(study,"verified_page",side_effect=browser), patch.object(study,"classroom",
            side_effect=[self.rows,self.rows,[self.rows[0],dict(self.rows[1],progressStatus=2)]]):
            self.assertEqual(study.check_selected(self.db,None,None,"c/s/v1",mark_reviewed=True),0)
        row.get_by_text.assert_called_once_with("Mark as complete",exact=True)
        control.click.assert_called_once()
        self.assertEqual([r["resource_id"] for r in study.queue(self.db)],["s1"])

    def test_instruction_scoping_and_explicit_speed(self):
        page=self.prepare()
        slide,video=study.queue(self.db)
        self.assertEqual(batch.viewing_plan(page,slide,self.rows[0])[0],(10,1,False))
        row=dict(self.rows[1],warningWordings="Permitted playback speed: 1.5x")
        self.assertEqual(batch.viewing_plan(page,video,row)[0],(0,1.5,False))
        row["warningWordings"]="Additional viewing conditions required"
        self.assertIsNone(batch.viewing_plan(page,video,row)[0])

    def test_manual_start_refreshes_new_items_in_the_same_browser(self):
        page=self.prepare()
        with self.db:
            self.db.execute("UPDATE study_stage SET scope='refresh'")
            self.db.execute("DELETE FROM study_inventory_check")
        extra=dict(self.rows[0],id="new",name="New slide",wording="")
        listing=[dict(r,wording="") for r in self.rows]+[extra]
        @contextmanager
        def browser(*_,**kwargs):
            yield page
        with patch.object(batch,"gaming",return_value=False),patch.object(batch,"verified_page",side_effect=browser) as edge, \
             patch.object(study,"classroom",return_value=listing) as reads,patch.object(study,"open_card",return_value=page), \
             patch.object(batch,"display"):
            batch.process(self.db,None,SimpleNamespace(schedule=None))
        edge.assert_called_once()
        self.assertEqual(reads.call_count,6)  # refresh read, then verification plus a recheck for each of the 3 attempts
        result=jobs.snapshot(self.db)
        self.assertEqual((result["total"],result["review"],result["state"]),(3,3,"Finished"))
        self.assertIsNotNone(result["eta"])

    def test_partial_inventory_retains_evidence_and_continues_to_next_room(self):
        from binus_failsafe.study_inventory import refresh_rooms
        with self.db:
            self.db.execute("INSERT INTO sessions VALUES('c','s2','2',NULL,'2026-12-04')")
            self.db.execute("INSERT INTO session_availability VALUES('c','s2','Available',NULL,'2026-12-04')")
            self.db.execute("INSERT INTO classroom_views VALUES('c','s2',1,?)",(self.url+'2',))
        incoming=[dict(self.rows[0],classSessionId="s2",id="new")]
        offline=batch.DiscoveryError("Offline")
        with patch.object(study,"classroom",side_effect=[offline,incoming]) as reads:
            count,errors=refresh_rooms(self.db,Mock(),Mock())
        self.assertEqual(reads.call_count,2)
        self.assertEqual(count,1)
        self.assertIn("session 1",errors[0])
        self.assertEqual(len(study.queue(self.db)),3)
        self.assertFalse(self.db.execute("SELECT 1 FROM study_inventory_check").fetchone())

    def test_inventory_failure_logs_timestamp_operation_and_catalog_context(self):
        import json
        import tempfile
        from pathlib import Path
        from binus_failsafe.navigation_telemetry import NavigationTelemetry
        from binus_failsafe.study_inventory import refresh_rooms
        with tempfile.TemporaryDirectory() as directory:
            telemetry=NavigationTelemetry(log_dir=Path(directory),task="study-batch")
            with patch.object(study,"classroom",side_effect=batch.DiscoveryError("catalog response timed out")):
                checked,errors=refresh_rooms(self.db,Mock(),Mock(),telemetry=telemetry)
            path=telemetry.finish()
            report=json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(checked,0)
        self.assertIn("diagnostic "+telemetry.operation_id[:8],errors[0])
        error,=report["errors"]
        self.assertEqual(error["operation_id"],telemetry.operation_id)
        self.assertIn("timestamp",error)
        self.assertEqual(error["error_type"],"DiscoveryError")
        self.assertEqual(error["exception"],"catalog response timed out")
        self.assertEqual(error["context"]["catalogs"],["Resource/Student","AdditionalResources"])
        self.assertEqual(error["context"]["initial_count"],"unverified")

    def test_pause_mid_item_rechecks_and_resume_does_not_repeat_confirmed(self):
        page=self.prepare()
        def pause(*_,**__):
            jobs.request(self.db,"Pause")
            raise batch.Interrupted
        with patch.object(study,"classroom",side_effect=[self.rows,self.rows]),patch.object(study,"open_card",return_value=page), \
             patch.object(batch,"display",side_effect=pause),self.assertRaises(batch.Interrupted):
            batch.classroom_batch(self.db,page,study.queue(self.db),Mock())
        self.assertEqual(jobs.snapshot(self.db)["processed"],0)
        with patch.object(jobs,"spawn",return_value=SimpleNamespace(pid=batch.os.getpid())) as launch:
            jobs.request(self.db,"Scheduled")
            launch.assert_not_called()
            jobs.request(self.db,"Resume")
            jobs.request(self.db,"Process All")
            launch.assert_called_once()
        jobs.request(self.db,"Cancel")
        self.assertEqual(jobs.control(self.db)["state"],"Cancelled")
        with patch.object(batch,"verified_page") as browser:
            batch.run(self.db,Path(self.db.execute("PRAGMA database_list").fetchone()[2]).parent,None,
                      self.db.execute("SELECT token FROM study_worker_claim").fetchone()[0])
            browser.assert_not_called()
        self.assertIsNone(jobs.control(self.db)["pid"])

    def test_scheduled_request_does_not_resume_deferred_batch_when_automatic_off(self):
        self.prepare()
        with self.db:
            self.db.execute("UPDATE study_batch SET state='Deferred',automatic=0,pid=NULL")
        with patch.object(jobs,"spawn") as launch:
            jobs.request(self.db,"Scheduled")
            launch.assert_not_called()
        self.assertEqual(jobs.control(self.db)["state"],"Deferred")

    def test_game_defers_before_edge_opens_and_recovers_from_dead_worker(self):
        self.prepare()
        with patch.object(batch,"gaming",return_value=True),patch.object(batch,"verified_page") as browser, self.assertRaises(batch.Interrupted):
            batch.process(self.db,None,SimpleNamespace(schedule=None))
        browser.assert_not_called()
        self.assertEqual(jobs.snapshot(self.db)["state"],"Deferred")
        with self.db:
            self.db.execute("UPDATE study_batch SET state='Running',pid=?,birth=-1",(batch.os.getpid(),))
        self.assertEqual(jobs.snapshot(self.db)["state"],"Paused")
        self.assertEqual(jobs.snapshot(self.db)["processed"],0)

    def test_auto_new_only_after_successful_download_pass(self):
        rows = [("c","s","s1","Slide","Slides","Not started",None),
                ("c","s","new","Video","New video","Not started",None),
                ("c","s","missing","Slide","Missing file","Not started",None)]
        availability = {r[:3]:"Available" for r in rows}
        with self.db:
            jobs.note_discoveries(self.db,rows,availability)
        self.assertEqual(self.db.execute("SELECT count(*) FROM study_inbox").fetchone()[0],0)
        jobs.set_automatic(self.db,True)
        with self.db:
            jobs.note_discoveries(self.db,rows,availability)
            self.db.executemany("INSERT INTO study_resources VALUES(?,?,?,?,?,?,?)",rows[1:])
            self.db.executemany("""INSERT INTO study_resource_availability
                VALUES(?,?,?,'Available','2026-12-04')""",[r[:3] for r in rows[1:]])
            jobs.note_discoveries(self.db,rows,availability)
            self.assertFalse(jobs.prepare(self.db,True))
            self.db.execute("UPDATE sync_runs SET material_status='complete'")
            self.assertTrue(jobs.prepare(self.db,True))
        self.assertEqual([r[0] for r in self.db.execute("SELECT resource_id FROM study_batch_items")],["new"])
        self.assertFalse(jobs.prepare(self.db,True))
        with self.db:
            self.db.execute("INSERT INTO blobs VALUES('hash',4,'fixture.pdf')")
            self.db.execute("""INSERT INTO materials(class_id,session_id,lms_id,title,category,last_seen,sha256)
                VALUES('c','s','missing','Missing file','presentations','now','hash')""")
            self.assertTrue(jobs.prepare(self.db,True))
        self.assertEqual([r[0] for r in self.db.execute("SELECT resource_id FROM study_batch_items")],["missing"])
        jobs.set_automatic(self.db,False)
        self.assertEqual(self.db.execute("SELECT count(*) FROM study_inbox").fetchone()[0],0)

    def test_windows_child_claim_and_clean_exit(self):
        path = Path(self.db.execute("PRAGMA database_list").fetchone()[2])
        worker = """import sys
from pathlib import Path
from binus_failsafe.database import database
from binus_failsafe.study_batch import run
from types import SimpleNamespace
from unittest.mock import patch
path = Path(sys.argv[1])
with database(path) as db, patch('binus_failsafe.study_batch.gaming', return_value=True):
    sys.exit(run(db,path.parent,SimpleNamespace(schedule=None),sys.argv[2]))
"""
        processes = []
        def spawn(token):
            proc = subprocess.Popen([sys.executable,"-c",worker,str(path),token],cwd=jobs.ROOT/"src")
            processes.append(proc)
            return proc
        with patch.object(jobs,"spawn",side_effect=spawn):
            jobs.request(self.db,"Process All")
            self.assertEqual(processes[0].wait(timeout=20),0)
        row = jobs.snapshot(self.db)
        self.assertEqual((row["pid"],row["state"],row["processed"]),(None,"Deferred",0))

    def test_panel_controls_and_preference(self):
        root = tk.Tk()
        self.addCleanup(root.destroy)
        @contextmanager
        def connect():
            yield self.db
        with patch.object(jobs,"connection",connect),patch.object(jobs,"spawn",return_value=SimpleNamespace(pid=batch.os.getpid())) as launch:
            panel = BatchPanel(root,Mock())
            panel.unfinished = 2
            panel.enable_controls()
            panel.buttons["Process All"].invoke()
            panel.buttons["Process All"].invoke()
            launch.assert_called_once()
            panel.buttons["Pause"].invoke()
            self.assertEqual(panel.data["state"],"Paused")
            panel.buttons["Cancel"].invoke()
            self.assertEqual(panel.data["state"],"Cancelled")
            panel.automatic.set(True)
            panel.change("Setting")
            self.assertTrue(jobs.control(self.db)["automatic"])


class BatchPlaybackTests(unittest.TestCase):
    def test_continue_gate_clicks_once_then_waits_for_the_viewer(self):
        with sync_playwright() as pw:
            browser = pw.chromium.launch(channel="msedge",headless=True,chromium_sandbox=True)
            try:
                page = browser.new_page()
                for kind,tag,separate in (
                    ("Slide","<iframe title='Article Viewer'></iframe>",False),
                    ("Lecture Notes","<iframe id='fred'></iframe>",True),
                    ("Supporting Material","<iframe title='Article Viewer'></iframe>",False),
                    ("Video","<video style='width:100px;height:100px'></video>",True),
                ):
                    page.set_content("<button>Continue Learning</button><main></main>")
                    page.locator("button").evaluate("""(b, tag) => b.onclick = () => {
                        window.clicks = (window.clicks || 0)+1; b.remove();
                        setTimeout(() => document.querySelector('main').innerHTML=tag,100);
                    }""",tag)
                    before = page.evaluate("window.clicks || 0")
                    study.continue_to_viewer(page,{"kind":kind},separate=separate)
                    study.continue_to_viewer(page,{"kind":kind},separate=separate)
                    self.assertEqual(page.evaluate("window.clicks"),before+1)
            finally:
                browser.close()
    def test_document_discovery_keeps_unknown_formats_and_excludes_assessment_links(self):
        from binus_failsafe.material_sync import study_kind
        base=dict(classSessionId="s",isOpen=True,resourceStatus="publish",isAssessment=False,
                  tabName="Reference readings",resourceType="Pdf",
                  url="https://stbm7resourcesprod.blob.core.windows.net/docs/reading.pdf")
        self.assertEqual(study_kind(base,"s"),"Reference readings")
        word = dict(base,tabName="Additional Resource",resourceType="Document",resourceStatus=None,
                    url="https://stbm7resourcesprod.blob.core.windows.net/example.docx")
        self.assertIsNone(study_kind(dict(word,isAssessment=True),"s"))
        self.assertIsNone(study_kind(dict(word,isAssessment=None,isOpen=None),"s"))
        self.assertEqual(study_kind(dict(word,isAssessment=None),"s"),"Additional Resource")
        self.assertEqual(batch.document_format(base,{"kind":"Reference readings"})[0],None)
        for change in (dict(assignmentId="a"),dict(assessmentType="Graded"),dict(tabName="Student discussions"),
                       dict(isAssessment=True),dict(resourceType="Form")):
            self.assertIsNone(study_kind(dict(base,**change),"s"))
        external=dict(base,tabName="Supporting Material",resourceType="Link",url="https://example.com/read.pdf")
        self.assertEqual(study_kind(external,"s"),"Supporting Material")
        self.assertIsNone(batch.document_format(external,{"kind":"Supporting Material"})[0])

    def test_stall_and_advancing_long_media_have_distinct_outcomes(self):
        url="https://lms.binus.ac.id/lms/course/c/session/s"
        item=dict(kind="Video",url=url)
        page=Mock(url=url)
        page.is_closed.return_value=False
        page.locator.return_value.count.return_value=1
        media=page.frame_locator.return_value.locator.return_value
        def sample(position,duration=100,ended=False):
            return [ended,0,False,position,duration,2,False,1,"playing",2,False]
        media.evaluate.side_effect=[None,None,sample(7),sample(7)]
        with patch.object(batch.time,"monotonic",side_effect=[0,1,61]),self.assertRaisesRegex(batch.DiscoveryError,"stalled at 7.0s for 60s"):
            batch.display(page,page,item,Mock(),100)
        media.evaluate.side_effect=[None,None,sample(0,11000),sample(7400,11000),sample(11000,11000,True)]
        with patch.object(batch.time,"monotonic",side_effect=[0,1,7400,11000]):
            batch.display(page,page,item,Mock(),11000)
    def test_timing(self):
        self.assertEqual(batch.catalog_seconds("600"),600)
        self.assertIsNone(batch.catalog_seconds(None))
        self.assertEqual(batch.catalog_seconds("7201"),7201)

    def test_edge_advances_slide_plays_to_end_and_detects_denied_play(self):
        stream = BytesIO()
        with wave.open(stream,"wb") as out:
            out.setparams((1,1,8000,0,"NONE","not compressed"))
            out.writeframes(bytes([128])*6000)
        source = "data:audio/wav;base64,"+b64encode(stream.getvalue()).decode()
        url="https://lms.binus.ac.id/lms/course/c/session/s"
        with sync_playwright() as pw:
            browser=pw.chromium.launch(channel="msedge",headless=True,chromium_sandbox=True)
            try:
                page=browser.new_context().new_page()
                article="https://lms.binus.ac.id/lms/view-article/c/s/slide"
                embed="https://view.officeapps.live.com/op/embed.aspx"
                office="https://fixture-powerpoint.officeapps.live.com/p/PowerPointFrame.aspx"
                pdf_article="https://lms.binus.ac.id/lms/view-article/c/s/pdf"
                pdf="https://lms.binus.ac.id/public/pdf-viewer"
                bodies={article:f'<iframe src="{embed}"></iframe>',embed:f'<iframe src="{office}"></iframe>',
                        office:'<canvas id="scc" width="300" height="200"></canvas>',
                        pdf_article:f'<iframe id="fred" src="{pdf}"></iframe>',
                        pdf:"""<div class="react-pdf__Page"><canvas width="300" height="200"></canvas></div>
                            <script>document.querySelector('canvas').getContext('2d').fillRect(0,0,300,200)</script>"""}
                page.route("**/*",lambda route:route.fulfill(body=bodies.get(route.request.url,"<main>Fixture</main>"),
                                                              content_type="text/html"))
                page.goto(url)
                page.set_content(f'<div class="cd-material-container"><iframe title="Article Viewer" src="{article}"></iframe></div>')
                batch.display(page,page,dict(kind="Slide",url=url,class_id="c",session_id="s",resource_id="slide"),Mock(),0)
                page.set_content(f'<div class="cd-material-container"><iframe title="Article Viewer" src="{pdf_article}"></iframe></div>')
                batch.display(page,page,dict(kind="Lecture Notes",url=url,class_id="c",session_id="s",resource_id="pdf"),
                              Mock(),0,format=".pdf")
                page.set_content('<div class="cd-material-container"><iframe title="Video Viewer"></iframe></div>')
                page.frames[1].set_content(f'<video muted controls src="{source}"></video>')
                item=dict(kind="Video",url=url,class_id="c",session_id="s",resource_id="v")
                batch.display(page,page,item,Mock(),0)
                self.assertTrue(page.frames[1].locator("video").evaluate("v => v.ended && v.playbackRate===1"))
                separate=page.context.new_page()
                separate.route("**/*",lambda route:route.fulfill(body="",content_type="text/html"))
                separate.goto("https://lms.binus.ac.id/lms/video-viewer/c/s/v")
                separate.set_content(f'<video controls src="{source}"></video>')
                separate.locator("video").evaluate("v=>v.play=()=>Promise.reject(new Error())")
                with self.assertRaisesRegex(batch.DiscoveryError,"blocked"):
                    batch.display(page,separate,item,Mock(),0)
            finally:
                browser.close()


class SeekToEndTests(unittest.TestCase):
    """Real Edge with a local fixture video: only the last second is played, and restricted seeking is refused."""

    @staticmethod
    def source(seconds):
        stream = BytesIO()
        with wave.open(stream,"wb") as out:
            out.setparams((1,1,8000,0,"NONE","not compressed"))
            out.writeframes(bytes([128])*(8000*seconds))
        return "data:audio/wav;base64,"+b64encode(stream.getvalue()).decode()

    def viewer(self,pw,seconds,script=""):
        browser = pw.chromium.launch(channel="msedge",headless=True,chromium_sandbox=True)
        page = browser.new_context().new_page()
        url = "https://lms.binus.ac.id/lms/course/c/session/s"
        page.route("**/*",lambda route:route.fulfill(body="<main>Fixture</main>",content_type="text/html"))
        page.goto(url)
        page.set_content('<div class="cd-material-container"><iframe title="Video Viewer"></iframe></div>')
        page.frames[1].set_content(f'<video muted controls preload="metadata" src="{self.source(seconds)}"></video><script>{script}</script>')
        item = dict(kind="Video",url=url,class_id="c",session_id="s",resource_id="v")
        return browser,page,item

    def test_only_the_last_second_is_played(self):
        with sync_playwright() as pw:
            browser,page,item = self.viewer(pw,90)
            try:
                started = time.monotonic()
                batch.display(page,page,item,Mock(),90,1.0,tail=True)
                elapsed = time.monotonic()-started
                video = page.frames[1].locator("video")
                state = video.evaluate("v => [v.ended, v.playbackRate, v.duration, v.currentTime]")
                self.assertTrue(state[0] and state[1]==1)
                self.assertGreater(state[2],89)
                self.assertLess(elapsed,12)  # a full-length playback would take 90 s
            finally:
                browser.close()

    def test_an_unexpected_pause_near_the_end_is_resumed_until_the_native_ended_state(self):
        pause = ("let n=0;const v=document.querySelector('video');"
                 "v.addEventListener('timeupdate',()=>{if(n<2&&v.currentTime>=v.duration-1.5&&!v.ended){n++;v.pause();}});")
        with sync_playwright() as pw:
            browser,page,item = self.viewer(pw,5,pause)
            try:
                batch.display(page,page,item,Mock(),5,1.0)
                self.assertTrue(page.frames[1].locator("video").evaluate("v => v.ended"))
            finally:
                browser.close()

    def test_a_pause_that_cannot_be_recovered_fails_with_diagnostics(self):
        pause = "const v=document.querySelector('video');v.addEventListener('play',()=>setTimeout(()=>v.pause(),300));"
        with sync_playwright() as pw:
            browser,page,item = self.viewer(pw,30,pause)
            try:
                with patch.object(batch,"MAX_RESUMES",1),self.assertRaisesRegex(batch.Transient,"stayed paused after 1 resume.*readyState"):
                    batch.display(page,page,item,Mock(),30,1.0)
            finally:
                browser.close()

    def test_a_player_that_moves_the_position_back_is_refused_without_playing(self):
        reset = "document.querySelector('video').addEventListener('seeked',e=>{e.target.currentTime=0});"
        with sync_playwright() as pw:
            browser,page,item = self.viewer(pw,30,reset)
            try:
                with self.assertRaisesRegex(batch.SeekRestricted,"moved the playback position back"):
                    batch.display(page,page,item,Mock(),30,1.0,tail=True)
                self.assertFalse(page.frames[1].locator("video").evaluate("v => v.ended"))
            finally:
                browser.close()

    def test_a_player_without_a_seekable_range_is_refused(self):
        lock = "Object.defineProperty(document.querySelector('video'),'seekable',{get:()=>({length:0})});"
        with sync_playwright() as pw:
            browser,page,item = self.viewer(pw,30,lock)
            try:
                with self.assertRaisesRegex(batch.SeekRestricted,"does not allow seeking"):
                    batch.display(page,page,item,Mock(),30,1.0,tail=True)
            finally:
                browser.close()
