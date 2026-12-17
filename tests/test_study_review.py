from contextlib import contextmanager
from unittest.mock import Mock, patch
import unittest

from playwright.sync_api import sync_playwright

import test_study_session as fixtures
from binus_failsafe import study_review as review, study_session as study
from binus_failsafe.discovery import DiscoveryError


class ReviewedMaterialTests(unittest.TestCase):
    setUp = fixtures.StudySessionTests.setUp

    def test_manual_review_remains_available_when_schedule_is_unverified(self):
        rows=[]
        for resource in ("a","b","other"):
            row = dict(self.rows[0],id=resource,name=resource,tabName="Supporting Material",
                       resourceType="Link",url="https://example.org/paper.pdf")
            rows.append(row)
        with self.db:
            self.db.execute("UPDATE session_schedule SET status='Unverified',start_at=NULL")
            self.db.executemany("INSERT INTO study_resources VALUES('c','s',?,'Supporting Material',?,'Not started',NULL)",
                                [(row["id"],row["name"]) for row in rows])
            self.db.executemany("""INSERT INTO study_resource_availability
                VALUES('c','s',?,'Available','2026-12-04')""",[(row["id"],) for row in rows])
        page = Mock()
        page.context.pages = []
        @contextmanager
        def browser(*_,**__):
            yield page
        live = [dict(rows[0],progressStatus=2),dict(rows[1],progressStatus=1),rows[2]]
        with patch.object(review,"verified_page",side_effect=browser), \
             patch.object(study,"classroom",side_effect=[rows,live]) as read, \
             patch.object(review,"mark",return_value="") as mark:
            self.assertEqual(review.run(self.db,None,None,["c/s/a","c/s/b"]),1)
        self.assertEqual([call.args[1]["resource_id"] for call in mark.call_args_list],["a","b"])
        self.assertEqual(read.call_count,2)
        self.assertEqual(dict(self.db.execute("SELECT resource_id,progress FROM study_resources WHERE kind='Supporting Material'")),
                         {"a":"Completed","b":"In progress","other":"Not started"})

    def test_no_write_when_selection_contains_other_resource_type(self):
        with patch.object(review,"verified_page") as browser,self.assertRaises(DiscoveryError):
            review.run(self.db,None,None,["c/s/s1"])
        browser.assert_not_called()


class NativeConfirmationTests(unittest.TestCase):
    def test_both_observed_modals_scope_ok_away_from_unrelated_buttons(self):
        with sync_playwright() as pw:
            browser=pw.chromium.launch(channel="msedge",headless=True,chromium_sandbox=True)
            try:
                page=browser.new_page()
                for wording in ("clicking this button","selecting this option"):
                    page.set_content(f"""<button onclick="window.other=true">OK</button>
                      <div class="sweet-alert"><h2>Confirmation</h2>
                      <p>By {wording}, you acknowledge that you have completed reviewing the material.</p>
                      <button>Cancel</button><button onclick="window.didConfirm=true;this.parentElement.remove()">OK</button></div>""")
                    review.confirm(page)
                    self.assertTrue(page.evaluate("window.didConfirm"))
                    self.assertIsNone(page.evaluate("window.other"))
                page.set_content("<button onclick='window.other=true'>OK</button>")
                with self.assertRaisesRegex(DiscoveryError,"did not appear"):
                    review.confirm(page)
                self.assertIsNone(page.evaluate("window.other"))
            finally:
                browser.close()
