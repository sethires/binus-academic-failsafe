"""Interactive Telegram dashboard, notification buttons, listener and poll coexistence (synthetic Bot)."""
from datetime import datetime, timedelta
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from binus_failsafe import telegram, telegram_listener, telegram_ui as ui
from binus_failsafe.database import database, store_snapshot
from binus_failsafe.discovery import WIB
from binus_failsafe.settings import load_settings
from binus_failsafe.telegram_api import Rejected, TelegramError

NOW = datetime(2026, 12, 8, 12, tzinfo=WIB)
OWNER = 123


def callback(uid, data, owner=OWNER, chat_type="private", message_id=50, text="notice"):
    return {"update_id": uid, "callback_query": {"id": f"cb{uid}", "from": {"id": owner}, "data": data,
            "message": {"message_id": message_id, "chat": {"id": owner, "type": chat_type}, "text": text}}}


def message(uid, text, owner=OWNER, chat_type="private"):
    return {"update_id": uid, "message": {"from": {"id": owner}, "chat": {"id": owner, "type": chat_type}, "text": text}}


class UiTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.dbpath = root / "db" / "academic.sqlite3"
        self.db = self.enterContext(database(self.dbpath))
        self.config = load_settings()
        sessions = [dict(id="s1", number="1", end_raw="x", end_at=None)]
        self.course = dict(class_id="c", period_id="p", period_code="P", title="Course", course_id="course",
                           course_code="C", component="LEC", section="A", url="https://lms.binus.ac.id/", sessions=sessions)
        self.tasks = [dict(id=f"t{n}", class_id="c", session_id=None, title=f"Task {n}", category="Personal Assignment",
                           mode="individual", start=None, due=(NOW + timedelta(hours=h)).isoformat(),
                           raw_status="Not Started", status="not_started", restricted=False,
                           assessment_list_url="https://lms.binus.ac.id/") for n, h in ((1, 2), (2, 30), (3, 80), (4, -5))]
        store_snapshot(self.db, dict(period="Odd", observed_at=NOW.isoformat(), issues=[], classes=[self.course],
                                     obligations=self.tasks))
        with self.db:
            self.db.execute("INSERT INTO telegram_account(id,owner,bot,history_seq) VALUES(1,?,456,99)", (OWNER,))
            self.db.execute("UPDATE scheduler_state SET enabled=1,needs_sync=0,last_result='complete'")
            self.db.execute("UPDATE sync_runs SET material_status='complete'")
            self.db.execute("""UPDATE session_schedule SET start_at=?,end_at=?,delivery_mode='Virtual Class - VC',
                status='Verified',observed_at=?""", ((NOW + timedelta(hours=5)).isoformat(),
                                                    (NOW + timedelta(hours=6)).isoformat(), NOW.isoformat()))
        self.bot = Mock(id=456)
        self.bot.updates.return_value = []
        self.backend = Mock()
        ui._requested["sync"] = -1000.0
        self.current = telegram.account(self.db)

    def handle(self, update, now=NOW):
        return ui.handle_update(self.db, self.bot, update, telegram.account(self.db), self.config, now, self.backend)

    def edits(self):
        return [c for c in self.bot.call.call_args_list if c.args and c.args[0] == "editMessageText"]

    def sends(self):
        return [c for c in self.bot.call.call_args_list if c.args and c.args[0] == "sendMessage"]

    def keyboards(self):
        for c in self.bot.call.call_args_list:
            for row in c.kwargs.get("reply_markup", {}).get("inline_keyboard", []):
                yield from row

    # ---- navigation -------------------------------------------------------------------------------------

    def test_every_screen_renders_and_stays_within_callback_limits(self):
        for code in "htuockys":
            text, rows = ui.screen(self.db, NOW, self.config, code)
            self.assertTrue(text)
            for button in (b for row in rows for b in row if "callback_data" in b):
                self.assertLessEqual(len(button["callback_data"].encode()), 64)
        text, rows = ui.course_detail(self.db, "C", NOW, self.config)
        self.assertIn("Course", text)
        pk = self.db.execute("SELECT pk FROM assignments LIMIT 1").fetchone()[0]
        self.assertIn("Task", ui.assignment_detail(self.db, pk, NOW, self.config)[0])

    def test_today_lists_due_and_classes_in_separate_sections(self):
        text, rows = ui.screen(self.db, NOW, self.config, "t")
        self.assertIn("Due today (1)", text)
        self.assertIn("Classes today (1)", text)
        self.assertIn("17:00–18:00", text)
        self.assertIn("Session 1", text)
        self.assertIn("Virtual class", text)
        self.assertNotIn("Nothing due and no classes", text)
        data = [b["callback_data"] for row in rows for b in row if "callback_data" in b]
        self.assertTrue(any(d.startswith("e:") for d in data))
        self.assertTrue(any(d.endswith(":t") and d.startswith("d:") for d in data))

    def test_today_with_only_a_class_is_not_reported_empty(self):
        with self.db:
            self.db.execute("UPDATE assignments SET due=NULL")
        text, _ = ui.screen(self.db, NOW, self.config, "t")
        self.assertIn("Due today (0)", text)
        self.assertIn("Classes today (1)", text)
        self.assertIn("Nothing due today.", text)
        self.assertNotIn("Nothing due and no classes", text)

    def test_today_is_empty_only_without_deadlines_and_classes(self):
        with self.db:
            self.db.execute("UPDATE assignments SET due=NULL")
            self.db.execute("DELETE FROM session_schedule")
        text, _ = ui.screen(self.db, NOW, self.config, "t")
        self.assertIn("Nothing due and no classes today.", text)

    def test_status_report_separates_what_is_current_from_what_failed(self):
        from binus_failsafe.status_report import counter_text, human_size, report
        self.assertEqual(report(self.db, NOW)["level"], "ok")
        with self.db:
            self.db.execute("UPDATE sync_runs SET material_status='partial',material_errors=1")
            self.db.execute("INSERT INTO material_errors(run_id,scope,reason) SELECT id,'C LEC','x' FROM sync_runs")
            self.db.execute("UPDATE scheduler_state SET last_result='partial',failures=10,retry_at=?", ((NOW + timedelta(hours=1)).isoformat(),))
        info = report(self.db, NOW)
        text = " ".join(info["lines"])
        self.assertEqual(info["level"], "partial")
        self.assertIn("Deadlines are current.", text)
        self.assertIn("Course", text)  # the readable course name, not its code
        self.assertIn("Retrying automatically around 13:00", text)
        self.assertIn("10 updates", counter_text(info))
        stale = report(self.db, NOW + timedelta(days=2))
        self.assertEqual(stale["level"], "stale")
        self.assertIn("not being detected", " ".join(stale["lines"]))
        with self.db:
            self.db.execute("UPDATE scheduler_state SET last_result='failed'")
        self.assertEqual(report(self.db, NOW)["level"], "failed")
        self.assertEqual((human_size(512), human_size(1536), human_size(5 * 1024 ** 2), human_size(3 * 1024 ** 3)),
                         ("512 bytes", "1.5 KB", "5.0 MB", "3.0 GB"))

    def test_a_partial_read_is_only_called_current_while_it_is_recent(self):
        from binus_failsafe.status_report import report
        with self.db:
            self.db.execute("UPDATE sync_runs SET material_status='partial',observed_at=?", ((NOW - timedelta(hours=20)).isoformat(),))
            self.db.execute("UPDATE scheduler_state SET last_result='partial'")
        text = " ".join(report(self.db, NOW)["lines"])
        self.assertNotIn("Deadlines are current", text)
        self.assertIn("Changes since then are not shown", text)
        with self.db:
            self.db.execute("UPDATE scheduler_state SET last_result='failed'")
        text = " ".join(report(self.db, NOW)["lines"])
        self.assertIn("did not finish", text)
        self.assertNotIn("reach BINUS", text)

    def test_daily_summary_warns_when_todays_update_did_not_run_even_after_a_partial_read(self):
        with self.db:
            self.db.execute("UPDATE sync_runs SET material_status='partial',observed_at=?", ((NOW - timedelta(hours=20)).isoformat(),))
            self.db.execute("UPDATE scheduler_state SET last_result='partial'")
            telegram.academic_events(self.db, self.config, NOW)
        body = self.db.execute("SELECT body FROM telegram_outbox WHERE event LIKE 'daily:%'").fetchone()[0]
        self.assertIn("did not finish", body)
        self.assertNotIn("Deadlines are current", body)

    def test_system_screen_explains_partial_sync_without_hiding_it(self):
        with self.db:
            self.db.execute("UPDATE sync_runs SET material_status='partial'")
            self.db.execute("UPDATE scheduler_state SET last_result='partial',failures=4")
        text, rows = ui.screen(self.db, NOW, self.config, "y")
        for expected in ("Partly updated", "Deadlines are current.", "4 updates", "Telegram"):
            self.assertIn(expected, text)
        self.assertNotIn("heartbeat", text.lower())
        self.assertTrue(any(b.get("callback_data") == "m:z" for row in rows for b in row))
        self.assertIn("Update details", ui.screen(self.db, NOW, self.config, "z")[0])

    def test_custom_reminder_is_chosen_with_buttons_and_command_syntax_still_works(self):
        pk = self.db.execute("SELECT pk FROM assignments WHERE title='Task 2'").fetchone()[0]
        text, rows = ui.reminder_screen(self.db, "deadline", str(pk), "c", NOW, self.config)
        self.assertIn(f"/remind {pk} ", text)
        days = [b["callback_data"] for row in rows for b in row if b["callback_data"].startswith(f"r:d:{pk}:c")]
        self.assertIn(f"r:d:{pk}:c1", days)
        text, rows = ui.reminder_screen(self.db, "deadline", str(pk), "c1", NOW, self.config)
        times = [b["callback_data"] for row in rows for b in row if b["callback_data"].count(":") == 4]
        self.assertEqual(times, [f"r:d:{pk}:c1:1800", f"r:d:{pk}:c1:2000"])  # only times still ahead
        self.assertTrue(all(len(t.encode()) <= 64 for t in times))
        text, rows = ui.reminder_screen(self.db, "deadline", str(pk), "c1", NOW, self.config, "1800")
        link = [b for row in rows for b in row if b.get("url")][0]["url"]
        self.assertIn("calendar.google.com", link)
        self.assertIn("20261208T180000", link)
        self.handle(callback(7, f"r:d:{pk}:c1:2000"))
        self.assertIn("📆 Save reminder", [k["text"] for k in self.keyboards()])
        self.assertIn("passed", ui.reminder_screen(self.db, "deadline", str(pk), "c1", NOW, self.config, "0700")[0])
        self.handle(message(8, f"/remind {pk} 2026-12-08 18:30"))
        self.assertIn("Reminder for Tue 08 Dec 18:30", self.sends()[-1].kwargs["text"])

    def test_registered_commands_have_plain_descriptions(self):
        for command, description in telegram.COMMANDS.items():
            self.assertTrue(command.startswith("/") and 5 <= len(description) <= 80, command)
            for jargon in ("snapshot", "sync", "obligation", "paged", "read-only"):
                self.assertNotIn(jargon, description.lower().replace("update from", ""), command)

    def test_notifications_name_the_course_and_say_what_is_urgent(self):
        telegram.academic_events(self.db, self.config, NOW + timedelta(hours=1, minutes=30))
        body = " ".join(r[0] for r in self.db.execute("SELECT body FROM telegram_outbox WHERE event LIKE 'deadline:%'"))
        self.assertIn("Course", body)
        self.assertNotIn("#", body)
        self.assertIn("due in", body)
        partial = telegram.partial_notice(NOW.isoformat(), 2, 3, ["Platform Development", "Calculus"])
        self.assertIn("Platform Development, Calculus", partial)
        self.assertIn("No action needed", partial)

    def test_home_shows_health_deadlines_next_class_and_operations(self):
        text, rows = ui.home(self.db, NOW, self.config)
        for expected in ("Up to date", "Today:", "Upcoming:", "Overdue: 1", "Next class:", "Ready"):
            self.assertIn(expected, text)
        labels = {b["text"] for row in rows for b in row}
        self.assertTrue({"📅 Today", "⏳ Deadlines", "🎥 Classes", "📚 Courses", "📖 Study", "🩺 System", "🔄 Sync now"} <= labels)

    def test_browsing_never_requests_a_sync_and_edits_in_place(self):
        for n, data in enumerate(("m:h", "m:t", "m:u:0", "m:o:0", "m:c:0", "m:k:0", "m:s", "m:y", "k:C"), 1):
            self.handle(callback(n, data))
        self.backend.assert_not_called()
        self.assertEqual(self.db.execute("SELECT needs_sync FROM scheduler_state").fetchone()[0], 0)
        self.assertEqual(len(self.edits()), 9)
        self.assertEqual(len(self.sends()), 0)

    def test_pagination_moves_between_pages(self):
        with self.db:
            for n in range(12):
                self.db.execute("""INSERT INTO assignments(class_id,lms_id,session_id,title,category,mode,due,raw_status,status,
                    restricted,source_url,last_seen) VALUES('c',?,NULL,?,'x','individual',?,'Not Started','not_started',0,
                    'https://lms.binus.ac.id/',?)""", (f"p{n}", f"Extra {n}", (NOW + timedelta(days=2, hours=n)).isoformat(), NOW.isoformat()))
        _, first = ui.deadlines(self.db, NOW, self.config, 0)
        _, second = ui.deadlines(self.db, NOW, self.config, 1)
        self.assertNotEqual(first[:5], second[:5])
        self.assertTrue(any(b.get("callback_data") == "m:u:1" for row in first for b in row))

    def test_list_item_opens_detail_with_link_and_back(self):
        pk = self.db.execute("SELECT pk FROM assignments WHERE title='Task 1'").fetchone()[0]
        self.handle(callback(1, f"d:{pk}:u"))
        keys = list(self.keyboards())
        self.assertTrue(any(k.get("url") == "https://lms.binus.ac.id/" for k in keys))
        self.assertTrue(any(k.get("callback_data") == "m:u:0" for k in keys))

    def test_message_not_modified_is_not_an_error_and_unfixable_edit_falls_back_to_send(self):
        self.bot.call.side_effect = [{}, Rejected("x")]
        exc = Rejected("400"); exc.description = "Bad Request: message is not modified"
        self.bot.call.side_effect = [{}, exc]
        self.handle(callback(1, "m:h"))
        self.assertEqual(len(self.sends()), 0)
        gone = Rejected("400"); gone.description = "message to edit not found"
        self.bot.call.side_effect = [{}, gone, {}]
        self.handle(callback(2, "m:h"))
        self.assertEqual(len(self.sends()), 1)

    # ---- authorization and duplicates -------------------------------------------------------------------

    def test_only_the_owner_in_a_private_chat_is_served(self):
        self.handle(callback(1, "m:h", owner=999))
        self.handle(callback(2, "m:h", chat_type="group"))
        self.handle(message(3, "/menu", owner=999))
        group = message(4, "/menu"); group["message"]["chat"]["type"] = "group"
        self.handle(group)
        self.bot.call.assert_not_called()
        self.handle(callback(5, "m:h"))
        self.assertTrue(self.edits())

    def test_a_repeated_update_runs_once(self):
        update = callback(7, "a:s")
        self.handle(update)
        self.handle(update)
        self.assertEqual(self.backend.call_count, 1)
        self.assertEqual(telegram.account(self.db)["offset"], 8)

    # ---- sync and study controls ------------------------------------------------------------------------

    def test_sync_now_deduplicates_and_respects_running_and_disabled_states(self):
        self.handle(callback(1, "a:s"))
        self.handle(callback(2, "a:s"))
        self.assertEqual(self.backend.call_count, 1)
        self.backend.assert_called_with("RunAcademic")
        ui._requested["sync"] = -1000.0
        with self.db:
            self.db.execute("UPDATE scheduler_state SET last_result='running'")
        self.assertIn("already running", ui.request_sync(self.db, self.backend))
        with self.db:
            self.db.execute("UPDATE scheduler_state SET last_result='complete',enabled=0")
        self.assertIn("turned off", ui.request_sync(self.db, self.backend))
        self.assertEqual(self.backend.call_count, 1)

    def test_study_controls_reuse_the_existing_job_requests_and_cancel_needs_a_matching_confirmation(self):
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO study_worker_claim VALUES(1,'abcdef123456')")
            self.db.execute("UPDATE study_batch SET state='Running'")
        with patch("binus_failsafe.study_jobs.request") as request:
            self.handle(callback(1, "c:p"))
            request.assert_called_with(self.db, "Pause")
            self.handle(callback(2, "c:x:abcdef12"))  # asks first
            request.reset_mock()
            self.assertEqual(request.call_count, 0)
            self.handle(callback(3, "c:X:00000000"))  # stale confirmation
            request.assert_not_called()
            self.handle(callback(4, "c:X:abcdef12"))
            request.assert_called_once_with(self.db, "Cancel")
        with self.db:
            self.db.execute("UPDATE study_batch SET state='Finished'")
        with patch("binus_failsafe.study_jobs.request") as request:
            self.handle(callback(5, "c:p"))
            self.handle(callback(6, "c:r"))
            request.assert_not_called()  # nothing running or paused: no conflicting operation

    def test_study_menu_starts_each_supported_operation_only_after_confirmation_and_never_concurrently(self):
        from binus_failsafe.study_jobs import PROCESS_SCOPES
        labels = [b["callback_data"] for row in ui.study_screen(self.db)[1] for b in row]
        for scope in PROCESS_SCOPES.values():
            self.assertIn("c:a:" + scope, labels)
        self.assertEqual(ui.study_screen(self.db)[1][-1][-1]["callback_data"], "m:h")  # navigation row unchanged
        with patch("binus_failsafe.study_jobs.request") as request:
            self.handle(callback(1, "c:a:all"))  # asks first
            request.assert_not_called()
            self.handle(callback(2, "c:A:all"))
            request.assert_called_once_with(self.db, "Process All")
            request.reset_mock()
            self.handle(callback(3, "c:A:videos"))
            request.assert_called_once_with(self.db, "Process Videos")
            request.reset_mock()
            self.handle(callback(4, "c:A:bogus"))
            request.assert_not_called()
        with self.db:
            self.db.execute("UPDATE study_batch SET state='Running'")
        self.assertNotIn("c:a:all", [b["callback_data"] for row in ui.study_screen(self.db)[1] for b in row])
        with patch("binus_failsafe.study_jobs.request") as request:
            self.handle(callback(5, "c:A:all"))
            self.handle(callback(6, "c:a:slides"))
            request.assert_not_called()

    # ---- notification buttons ---------------------------------------------------------------------------

    def queue_deadline_note(self):
        pk = self.db.execute("SELECT pk FROM assignments WHERE title='Task 2'").fetchone()[0]
        with self.db:
            telegram.queue(self.db, f"deadline:{pk}:x:high", "High deadline", "deadline", str(pk))
        return pk, self.db.execute("SELECT id FROM telegram_notes").fetchone()[0]

    def test_deadline_notification_carries_details_open_acknowledge_and_later_buttons(self):
        self.queue_deadline_note()
        telegram.flush(self.db, self.bot, OWNER, self.backend)
        labels = [k["text"] for k in self.keyboards()]
        for expected in ("📄 Details", "🔗 Open assignment", "✓ Acknowledge", "⏰ Remind me later"):
            self.assertIn(expected, labels)

    def test_acknowledgement_changes_nothing_academic_and_never_suppresses_later_reminders(self):
        pk, nid = self.queue_deadline_note()
        before = [tuple(r) for r in self.db.execute("SELECT * FROM assignments ORDER BY pk")]
        self.handle(callback(1, f"n:{nid}:a"))
        self.assertEqual(before, [tuple(r) for r in self.db.execute("SELECT * FROM assignments ORDER BY pk")])
        self.assertEqual(self.db.execute("SELECT acked FROM telegram_notes").fetchone()[0], 1)
        # The next tier is a different event and is still queued and delivered by the five-minute evaluation.
        later = NOW + timedelta(hours=29, minutes=5)
        with self.db:
            telegram.academic_events(self.db, self.config, later)
        events = [r[0] for r in self.db.execute("SELECT event FROM telegram_outbox WHERE sent=0")]
        self.assertTrue(any(e.startswith(f"deadline:{pk}:") for e in events), events)

    def test_remind_me_later_upserts_one_snooze_and_the_poll_task_delivers_it(self):
        pk, nid = self.queue_deadline_note()
        self.handle(callback(1, f"n:{nid}:l30"))
        self.handle(callback(2, f"n:{nid}:l30"))
        self.assertEqual(self.db.execute("SELECT count(*) FROM telegram_notes").fetchone()[0], 1)
        with self.db:
            telegram.academic_events(self.db, self.config, NOW + timedelta(minutes=10))
        self.assertFalse(self.db.execute("SELECT 1 FROM telegram_outbox WHERE event LIKE 'snooze:%'").fetchone())
        with self.db:
            telegram.academic_events(self.db, self.config, NOW + timedelta(minutes=31))
        self.assertEqual(self.db.execute("SELECT count(*) FROM telegram_outbox WHERE event LIKE 'snooze:%'").fetchone()[0], 1)
        with self.db:
            telegram.academic_events(self.db, self.config, NOW + timedelta(minutes=36))
        self.assertEqual(self.db.execute("SELECT count(*) FROM telegram_outbox WHERE event LIKE 'snooze:%'").fetchone()[0], 1)

    def test_an_acknowledged_note_is_not_reminded(self):
        _, nid = self.queue_deadline_note()
        self.handle(callback(1, f"n:{nid}:l30"))
        self.handle(callback(2, f"n:{nid}:a"))
        with self.db:
            telegram.academic_events(self.db, self.config, NOW + timedelta(minutes=40))
        self.assertFalse(self.db.execute("SELECT 1 FROM telegram_outbox WHERE event LIKE 'snooze:%'").fetchone())

    def test_class_and_failure_notifications_offer_their_buttons(self):
        telegram.academic_events(self.db, self.config, NOW + timedelta(hours=4, minutes=55))
        with self.db:
            telegram.queue(self.db, "failure:2026-12-08:network:1", "BINUS could not be reached.", "failure")
        telegram.flush(self.db, self.bot, OWNER, self.backend, NOW + timedelta(hours=4, minutes=55))
        labels = [k["text"] for k in self.keyboards()]
        for expected in ("🔗 Open classroom", "🗓 Schedule", "📄 Details", "🩺 System", "🔄 Try again now"):
            self.assertIn(expected, labels)
        nid = self.db.execute("SELECT id FROM telegram_notes WHERE kind='failure'").fetchone()[0]
        self.handle(callback(1, f"n:{nid}:r"))
        self.assertEqual(self.backend.call_count, 1)
        self.handle(callback(2, f"n:{nid}:v"))
        self.assertIn("Update details", self.edits()[-1].kwargs["text"])

    def test_notification_callback_data_fits_for_long_class_keys(self):
        with self.db:
            telegram.queue(self.db, "class:long:ten", "soon", "class", "11111111-2222-3333-4444-555555555555:" * 3 + "2026-12-08T17:00:00+07:00")
        note = self.db.execute("SELECT * FROM telegram_notes WHERE kind='class'").fetchone()
        self.assertGreater(len(note["ref"]), 64)
        for mode in ("summary", "details"):
            for row in ui.note_markup(self.db, note, NOW, mode):
                for b in row:
                    self.assertLessEqual(len(b.get("callback_data", "").encode()), 64)

    # ---- delivery safety --------------------------------------------------------------------------------

    def test_two_flushers_cannot_send_the_same_event(self):
        with self.db:
            telegram.queue(self.db, "deadline:1:x:critical", "due soon")
        other = self.enterContext(database(self.dbpath))
        sent = []
        def call(method, **fields):
            sent.append(method)
            if len(sent) == 1:
                telegram.flush(other, self.bot, OWNER, self.backend)  # concurrent flusher during the send
            return {}
        self.bot.call.side_effect = call
        telegram.flush(self.db, self.bot, OWNER, self.backend)
        self.assertEqual(sent.count("sendMessage"), 1)

    def test_poll_skips_get_updates_while_the_listener_is_alive_and_resumes_when_it_is_not(self):
        import psutil
        proc = psutil.Process()
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO telegram_listener VALUES(1,?,?,?)",
                            (proc.pid, proc.create_time(), NOW.timestamp()))
        telegram.poll(self.db, self.config, bot=self.bot, backend=self.backend, now=NOW + timedelta(seconds=60))
        self.bot.updates.assert_not_called()
        telegram.poll(self.db, self.config, bot=self.bot, backend=self.backend, now=NOW + timedelta(seconds=400))
        self.bot.updates.assert_called_once()  # heartbeat went stale: the poll task takes over

    def test_poll_still_delivers_reminders_when_an_interactive_reply_fails(self):
        self.bot.updates.return_value = [callback(3, "m:u:0")]
        def call(method, **fields):
            if method in ("editMessageText", "answerCallbackQuery"):
                raise TelegramError("network")
            return {}
        self.bot.call.side_effect = call
        telegram.poll(self.db, self.config, bot=self.bot, backend=self.backend, now=NOW)
        self.assertTrue(self.db.execute("SELECT 1 FROM telegram_outbox WHERE sent=1 AND event LIKE 'deadline:%'").fetchone())

    def test_failed_outbox_does_not_block_updates_and_recovers_after_database_reopen(self):
        self.bot.updates.return_value = [callback(3, "m:u:0")]

        def fail_send(method, **fields):
            if method == "sendMessage":
                raise Rejected("offline before delivery")
            return {}

        self.bot.call.side_effect = fail_send
        with patch.object(telegram, "calendar_fallback") as fallback, self.assertRaises(Rejected):
            telegram.poll(self.db, self.config, bot=self.bot, backend=self.backend, now=NOW)
        fallback.assert_called_once()
        self.assertIsNotNone(self.db.execute("SELECT 1 FROM telegram_updates WHERE update_id=3").fetchone())
        self.assertIsNotNone(self.db.execute("SELECT 1 FROM telegram_outbox WHERE sent=0").fetchone())
        self.assertEqual(telegram.transport_health(self.db, NOW)[1], "Messages not delivered")
        self.bot.call.side_effect = None
        with database(self.dbpath) as reopened, patch.object(telegram, "calendar_fallback"):
            when = NOW + timedelta(seconds=30)
            telegram.poll(reopened, self.config, bot=self.bot, backend=self.backend, now=when)
            self.assertEqual(telegram.transport_health(reopened, when)[1], "Connected")
            self.assertEqual(reopened.execute("SELECT count(*) FROM telegram_outbox WHERE sent=0").fetchone()[0], 0)

    def test_numbering_restart_after_a_quiet_week_resets_the_offset_and_ledger(self):
        with self.db:
            self.db.execute("UPDATE telegram_account SET offset=900")
            self.db.execute("INSERT INTO telegram_updates VALUES(899,?)", (int(NOW.timestamp()),))
        self.assertEqual(telegram.update_offset(self.db, telegram.account(self.db), NOW + timedelta(days=1)), 900)
        self.assertEqual(telegram.update_offset(self.db, telegram.account(self.db), NOW + timedelta(days=7)), 0)
        self.assertEqual(telegram.account(self.db)["offset"], 0)
        self.assertEqual(self.db.execute("SELECT count(*) FROM telegram_updates").fetchone()[0], 0)

    def test_calendar_links_use_jakarta_time_and_offer_reminder_offsets(self):
        from urllib.parse import parse_qs, urlsplit
        pk = self.db.execute("SELECT pk FROM assignments WHERE title='Task 2'").fetchone()[0]
        text, rows = ui.assignment_detail(self.db, pk, NOW, self.config)
        link = next(b["url"] for row in rows for b in row if b.get("url", "").startswith("https://calendar.google.com/"))
        query = parse_qs(urlsplit(link).query)
        due = NOW + timedelta(hours=30)
        self.assertEqual(query["ctz"], ["Asia/Jakarta"])
        self.assertEqual(query["dates"], [f"{due - timedelta(minutes=30):%Y%m%dT%H%M%S}/{due:%Y%m%dT%H%M%S}"])
        self.assertIn("Task 2", query["text"][0])
        menu, keys = ui.reminder_screen(self.db, "deadline", str(pk), None, NOW, self.config)
        self.assertEqual(sum(1 for row in keys for b in row if b["callback_data"].startswith(f"r:d:{pk}:")), 5)
        shown, keys = ui.reminder_screen(self.db, "deadline", str(pk), "180", NOW, self.config)
        url = next(b["url"] for row in keys for b in row if "url" in b)
        when = due - timedelta(hours=3)
        self.assertIn(f"dates={when:%Y%m%dT%H%M%S}/{when + timedelta(minutes=15):%Y%m%dT%H%M%S}", url)

    def test_reminder_in_the_past_and_custom_command_are_checked(self):
        pk = self.db.execute("SELECT pk FROM assignments WHERE title='Task 1'").fetchone()[0]
        past, _ = ui.reminder_screen(self.db, "deadline", str(pk), "180", NOW, self.config)
        self.assertIn("already passed", past)
        self.handle(message(1, f"/remind {pk} 2026-12-08 13:00"))
        self.assertTrue(any("url" in b for b in self.keyboards()))
        self.bot.call.reset_mock()
        self.handle(message(2, f"/remind {pk} 2026-12-08 09:00"))
        self.assertIn("already passed", self.sends()[-1].kwargs["text"])
        self.handle(message(3, "/remind nonsense"))
        self.assertIn("To set a reminder", self.sends()[-1].kwargs["text"])

    def test_class_calendar_and_status_screen(self):
        event = ui.class_events(self.db, NOW)[0]
        text, rows = ui.class_detail(self.db, event, NOW)
        self.assertTrue(any(b.get("callback_data", "").startswith("r:e:") for row in rows for b in row))
        self.assertTrue(all(len(b.get("callback_data", "").encode()) <= 64 for row in rows for b in row))
        self.handle(callback(9, "m:g"))
        self.assertIn("Add to Calendar links", self.edits()[-1].kwargs["text"])

    def test_schema_upgrade_adds_listener_and_note_tables_to_an_existing_database(self):
        with self.db:
            self.db.execute("DROP TABLE telegram_notes")
            self.db.execute("DROP TABLE telegram_listener")
        with database(self.dbpath) as reopened:
            self.assertEqual(reopened.execute("SELECT count(*) FROM telegram_notes").fetchone()[0], 0)
            self.assertEqual(reopened.execute("SELECT count(*) FROM telegram_listener").fetchone()[0], 0)


class ListenerTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = root / "database" / "academic.sqlite3"
        with database(self.path) as db:
            with db:
                db.execute("INSERT INTO telegram_account(id,owner,bot,offset) VALUES(1,123,456,5)")
        self.config = load_settings()
        patcher = patch.object(telegram_listener, "DATA", root)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_listener_advances_the_stored_offset_survives_errors_and_stops_cleanly(self):
        stop = threading.Event()
        bot = Mock(id=456)
        waits = []
        batches = iter([TelegramError("network"), [message(9, "/menu")], TelegramError("again")])
        def updates(offset, wait=0):
            item = next(batches)
            if isinstance(item, Exception):
                raise item
            return item
        bot.updates.side_effect = updates
        def sleep(seconds):
            waits.append(seconds)
            if len(waits) == 2:
                stop.set()
        telegram_listener.serve(self.config, bot=bot, stop=stop, backend=Mock(), sleep=sleep, clock=lambda: NOW)
        self.assertEqual(waits, [5, 5])  # backoff restarts after a successful poll
        with database(self.path) as db:
            self.assertEqual(telegram.account(db)["offset"], 10)
            row = db.execute("SELECT * FROM telegram_listener").fetchone()
            self.assertIsNone(row["pid"])  # retired on stop
            self.assertTrue(telegram_ui_sent(bot))

    def test_health_tracks_first_poll_long_wait_failure_authorization_and_recovery(self):
        from binus_failsafe.telegram_api import TelegramAuthError

        stop = threading.Event()
        bot = Mock(id=456)
        current = NOW
        stages = iter([
            ("Starting up", []), ("Connected", TelegramError("network")),
            ("Connection problem", TelegramAuthError("HTTP 401")), ("Bot sign-in failed", []),
            ("Connected", []),
        ])

        def updates(offset, wait=0):
            nonlocal current
            expected, outcome = next(stages)
            current += timedelta(seconds=wait)
            with database(self.path) as db:
                self.assertEqual(telegram.transport_health(db, current)[1], expected)
            if isinstance(outcome, Exception):
                raise outcome
            if expected == "Connected" and current == NOW + timedelta(seconds=250):
                stop.set()
            return outcome

        bot.updates.side_effect = updates
        telegram_listener.serve(self.config, bot=bot, stop=stop, backend=Mock(), sleep=lambda _: None,
                                clock=lambda: current)
        with database(self.path) as db:
            self.assertEqual(telegram.transport_health(db, current)[1], "Reconnecting")
            bot.updates.side_effect = None
            bot.updates.return_value = []
            with patch.object(telegram, "calendar_fallback"):
                telegram.poll(db, self.config, bot=bot, backend=Mock(), now=current + timedelta(seconds=1))
            self.assertEqual(telegram.transport_health(db, current + timedelta(seconds=1))[1], "Connected")
            self.assertEqual(telegram.transport_health(db, current + timedelta(seconds=400))[1], "No recent contact")

    def test_recent_api_success_cannot_mask_a_stale_heartbeat_or_replaced_listener(self):
        with database(self.path) as db:
            birth = telegram_listener.beat(db, lambda: NOW)
            telegram.record_transport(db, "listener", 456, NOW + timedelta(seconds=140), birth=birth)
            self.assertEqual(telegram.transport_health(db, NOW + timedelta(seconds=151))[1], "Reconnecting")
            with db:
                db.execute("UPDATE telegram_listener SET birth=birth+1")
            self.assertFalse(telegram.listener_alive(db, NOW))

    def test_a_failing_update_does_not_stop_the_listener(self):
        stop = threading.Event()
        bot = Mock(id=456)
        calls = []
        def updates(offset, wait=0):
            calls.append(offset)
            if len(calls) == 2:
                stop.set()
            return [callback(11, "m:h")]
        bot.updates.side_effect = updates
        with patch.object(telegram_listener, "process", side_effect=RuntimeError("boom")):
            telegram_listener.serve(self.config, bot=bot, stop=stop, backend=Mock(), clock=lambda: NOW)
        self.assertEqual(len(calls), 2)

    def test_retry_delay_honours_telegram_and_conflicts(self):
        limited = Rejected("429"); limited.retry_after = 17
        conflict = Rejected("409"); conflict.description = "Conflict: terminated by other getUpdates request"
        self.assertEqual(telegram_listener.delay_for(limited, 0), 17)
        self.assertEqual(telegram_listener.delay_for(conflict, 0), 30)
        self.assertEqual([telegram_listener.delay_for(TelegramError("x"), n) for n in (0, 1, 9)], [5, 10, 60])


class KeepAliveTests(unittest.TestCase):
    TOKEN = "123456:" + "A" * 30

    def fake(self, outcomes):
        made = []
        def factory(host, timeout=None):
            conn = Mock(sock=Mock(), timeout=timeout)
            script = list(outcomes.pop(0))
            def getresponse():
                item = script.pop(0)
                if isinstance(item, Exception):
                    raise item
                return Mock(status=item[0], read=lambda n=None: item[1])
            conn.getresponse.side_effect = getresponse
            conn.request.side_effect = lambda *a, **k: script and isinstance(script[0], OSError) and False
            made.append(conn)
            return conn
        return made, factory

    def test_one_connection_is_reused_and_a_stale_one_is_replaced_once(self):
        from binus_failsafe.telegram_api import Bot
        ok = (200, b'{"ok":true,"result":1}')
        made, factory = self.fake([[ok, ConnectionResetError()], [ok]])
        bot = Bot(self.TOKEN)
        bot.keepalive = True
        with patch("binus_failsafe.telegram_api.http.client.HTTPSConnection", side_effect=factory):
            self.assertEqual(bot.call("getMe"), 1)
            self.assertEqual(bot.call("getMe"), 1)  # first connection resets; one retry on a fresh one
        self.assertEqual(len(made), 2)

    def test_rejection_carries_description_and_retry_after(self):
        from binus_failsafe.telegram_api import Bot
        body = b'{"ok":false,"description":"Too Many Requests","parameters":{"retry_after":9}}'
        made, factory = self.fake([[(429, body)]])
        bot = Bot(self.TOKEN)
        bot.keepalive = True
        with patch("binus_failsafe.telegram_api.http.client.HTTPSConnection", side_effect=factory):
            with self.assertRaises(Rejected) as caught:
                bot.call("sendMessage", chat_id=1, text="x")
        self.assertEqual((caught.exception.retry_after, caught.exception.description), (9, "Too Many Requests"))

    def test_a_new_connection_that_fails_is_reported_unconfirmed(self):
        from binus_failsafe.telegram_api import Bot
        made, factory = self.fake([[ConnectionResetError()]])
        bot = Bot(self.TOKEN)
        bot.keepalive = True
        with patch("binus_failsafe.telegram_api.http.client.HTTPSConnection", side_effect=factory):
            with self.assertRaises(TelegramError):
                bot.call("getMe")


def telegram_ui_sent(bot):
    return any(c.args and c.args[0] == "sendMessage" for c in bot.call.call_args_list)


if __name__ == "__main__":
    unittest.main()
