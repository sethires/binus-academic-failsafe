"""The dashboard's idle cadence and visibility lifecycle on Windows."""
from pathlib import Path
import runpy
from types import SimpleNamespace
import tkinter as tk
import unittest
from unittest.mock import Mock

APP = runpy.run_path(str(Path(__file__).resolve().parents[1]/"Dashboard.pyw"))
Dashboard = APP["Dashboard"]


class IdleRefreshTests(unittest.TestCase):
    def test_minimize_cancels_timer_and_restore_reloads_once(self):
        view = Dashboard.__new__(Dashboard)
        view.root = Mock()
        view.visible = True
        view.refresh = Mock()
        view.timer = "pending"
        event = SimpleNamespace(widget=view.root,type=tk.EventType.Unmap)
        view.on_visibility(event)
        view.root.after_cancel.assert_called_once_with("pending")
        self.assertIsNone(view.timer)
        view.refresh.assert_not_called()
        event.type = tk.EventType.Map
        view.on_visibility(event)
        view.on_visibility(event)
        view.refresh.assert_called_once_with()
        self.assertEqual(APP["VISIBLE_REFRESH_MS"],300_000)

    def test_hidden_and_overlapping_refresh_do_not_start_workers(self):
        view = Dashboard.__new__(Dashboard)
        view.pool = Mock()
        view.closed = Mock()
        view.closed.is_set.return_value = False
        view.timer = None
        view.visible = False
        view.refresh()
        view.pool.submit.assert_not_called()
        view.visible = True
        view.reading = True
        view.refresh()
        self.assertTrue(view.refresh_needed)
        view.pool.submit.assert_not_called()
