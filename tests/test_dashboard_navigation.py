from pathlib import Path
import sys
import tkinter as tk
from tkinter import ttk
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"src"))
from binus_failsafe.dashboard_data import COLUMNS, Entry
from binus_failsafe.dashboard_ui import Workspace


class DashboardNavigationTests(unittest.TestCase):
    def setUp(self):
        root = tk.Tk()
        root.withdraw()
        self.addCleanup(root.destroy)
        self.ui = Workspace(root,ttk.Label(root))
        self.addCleanup(self.ui.actions.shutdown)
        self.groups = {name:[] for name in COLUMNS}

    def test_task_activation_and_study_filter(self):
        entry = Entry("task",("Tomorrow","Example","TEST","Not started"),"",
                      url="https://lms.binus.ac.id/",destination="Open assignment")
        self.groups["Upcoming"] = [entry]
        self.groups["Study Materials"] = [
            Entry("a",("Lecture","Video","TEST","1","Not started"),""),
            Entry("b",("Deck","Slide","TEST","2","Completed"),"",study_complete=True)]
        self.ui.update(self.groups)
        self.ui.table.selection_set("task")
        with patch("binus_failsafe.dashboard_ui.webbrowser.open") as opened:
            self.ui.activate()
            opened.assert_called_once_with(entry.url)
        self.ui.show("Study Materials")
        self.assertEqual(self.ui.table.get_children(),("a",))
        self.ui.include_completed.set(True)
        self.ui.draw()
        self.assertEqual(self.ui.table.get_children(),("a","b"))
        self.ui.search.set("Deck")
        self.ui.show("Courses")
        self.ui.show("Study Materials")
        self.assertEqual(self.ui.table.get_children(),("b",))

    def test_study_summary_separates_unfinished_unavailable_optional_and_unverified(self):
        self.groups["Study Materials"] = [
            Entry("open",("Open","Slide","TEST","1 (Unverified)","Not started","Available"),"",
                  study_unverified=True),
            Entry("locked",("Locked","Slide","TEST","2 (Future)","Not started","Not yet available"),"",
                  study_available=False,study_unavailable=True,study_unverified=True),
            Entry("optional",("Optional","Lecture Notes","TEST","3 (Active)","Optional","Available"),"",
                  study_optional=True),
        ]
        self.ui.update(self.groups)
        self.ui.show("Study Materials")
        summary = self.ui.study_totals.cget("text")
        self.assertIn("1 ready to process",summary)
        self.assertIn("1 not open yet",summary)
        self.assertIn("1 optional",summary)
        self.assertIn("2 unverified",summary)

    def test_progress_check_shares_sync_availability_across_navigation(self):
        root = self.ui.parent
        sync = Mock()
        ui = Workspace(root,ttk.Label(root),sync)
        self.addCleanup(ui.actions.shutdown)
        ui.show("Study Materials")
        ui.study_button.invoke()
        sync.assert_not_called()
        ui.set_sync_available(True)
        ui.study_button.invoke()
        sync.assert_called_once_with()
        ui.set_sync_available(False)
        ui.show("Courses")
        ui.show("Study Materials")
        self.assertTrue(ui.study_button.instate(["disabled"]))

    def test_start_study_session_control_is_gone(self):
        self.ui.show("Study Materials")
        self.assertFalse(hasattr(self.ui,"start_button"))
        labels = {w.cget("text") for w in self.ui.content.winfo_children()[0].winfo_children() if isinstance(w,ttk.Button)}
        self.assertNotIn("Start study session",labels)

    def test_keyboard_shortcuts_switch_groups_and_arrows_move_between_tabs(self):
        top = self.ui.parent.winfo_toplevel()
        for number in range(1,6):
            self.assertTrue(top.bind(f"<Control-Key-{number}>"))
        self.assertTrue(top.bind("<Control-f>"))
        self.ui.go("Study")
        self.assertEqual(self.ui.section,"Study Materials")
        self.ui.go("Deadlines")
        self.assertEqual(self.ui.section,"Upcoming")
        self.ui.move_tab(1)
        self.assertEqual(self.ui.section,"Study Materials")
        self.ui.move_tab(-1)
        self.assertEqual(self.ui.section,"Upcoming")

    def test_urgency_chips_filter_the_to_do_list_and_count_each_band(self):
        rows = [Entry("o",("a","Late","Assignment","C","Not Started","Classroom (no direct link)"),"",tier="overdue"),
                Entry("u",("b","Soon","Forum","C","Not Started","Assignment page"),"",tier="urgent"),
                Entry("l",("c","Far","Quiz","C","Not Started","Classroom (no direct link)"),"")]
        self.groups["Upcoming"] = rows
        self.ui.update(self.groups)
        self.assertEqual(self.ui.counts(),dict(overdue=1,urgent=1,soon=0,later=3))
        self.assertEqual(self.ui.table.get_children(),("o","u","l"))
        self.assertEqual(self.ui.table.item("o","tags"),("overdue",))
        self.ui.chips["urgent"][0].invoke()
        self.assertEqual(self.ui.table.get_children(),("u",))
        self.ui.chips["later"][0].invoke()
        self.assertEqual(self.ui.table.get_children(),("o","u","l"))

    def test_direct_and_fallback_links_are_labelled_and_labels_follow_the_destination(self):
        direct = Entry("d",("x","Task","Assignment","C","Not Started","Assignment page"),"",
                       url="https://lms.binus.ac.id/a",destination="Open assignment",link="direct")
        fallback = Entry("f",("y","Task","Assignment","C","Not Started","Classroom (no direct link)"),"",
                         url="https://lms.binus.ac.id/b",destination="Open classroom",link="fallback")
        self.groups["Upcoming"] = [direct,fallback]
        self.ui.update(self.groups)
        self.ui.table.selection_set("d")
        self.ui.update_actions()
        self.assertEqual(self.ui.primary_button.cget("text"),"Open assignment")
        self.ui.table.selection_set("f")
        self.ui.update_actions()
        self.assertEqual(self.ui.primary_button.cget("text"),"Open classroom")

    def test_search_matches_course_code_hidden_from_the_visible_course_title(self):
        self.groups["Upcoming"] = [Entry("a",("d","Task","Assignment","Algebra","Not Started","x"),"",course="MATH6001")]
        self.ui.update(self.groups)
        self.ui.search.set("math6001")
        self.assertEqual(self.ui.table.get_children(),("a",))

    def test_scaling_follows_the_display_setting(self):
        root = self.ui.parent
        root.tk.call("tk","scaling",2.0)
        scaled = Workspace(root,ttk.Label(root))
        self.addCleanup(scaled.actions.shutdown)
        self.assertGreater(scaled.px(100),self.ui.px(100))
