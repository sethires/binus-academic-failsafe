from datetime import datetime
from itertools import count
from pathlib import Path
import sys
import unittest
import unittest.mock
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from binus_failsafe import discovery
from binus_failsafe.discovery import Reader, WIB

URL = "https://lms.binus.ac.id/lms/course/c/assessment"


def payload(*ids, split=None):
    rows = [dict(assesmentTitle="Task " + i, assessmentId=i, classId="c", status="Not Started",
                 dueDate="2026-12-20T12:00:00") for i in ids]
    groups = [dict(assessmentActivity="Assignment", continuationToken=None, data=rows)]
    return dict(continuationToken="null", data=groups)


class CardsRetryTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 2, tzinfo=WIB)
        clock = patch.object(discovery.time, "monotonic", side_effect=count(0, 0.5))
        clock.start()
        self.addCleanup(clock.stop)
        self.page = Mock()
        self.reader = Reader(self.page, 35)
        self.visible = 3

        def verify(reader, items, code, component, issues):
            # The displayed table is the authority: row count must match exactly.
            if len(items) != self.visible:
                issues.append(f"{code} {component}: unmatched visible assessment rows")
        patcher = patch.object(Reader, "verify_table", autospec=True, side_effect=verify)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.reloaded = patch.object(discovery, "reload")
        self.reload = self.reloaded.start()
        self.addCleanup(self.reloaded.stop)

    def checked(self, first):
        return self.reader.checked("c", first, URL, self.now, "COSC", "LEC")

    def seen(self, *payloads):
        self.reader.cards["c"] = list(payloads)

    def test_complete_first_response_needs_no_retry(self):
        items, more, issues = self.checked(payload("a", "b", "c"))
        self.assertEqual((len(items), more, issues), (3, False, []))
        self.reload.assert_not_called()

    def test_incomplete_response_recovers_from_later_complete_one_without_reload(self):
        partial, full = payload("a"), payload("a", "b", "c")
        self.seen(partial, full)
        items, _, issues = self.checked(partial)
        self.assertEqual(([i["id"] for i in items], issues), (["a", "b", "c"], []))
        self.reload.assert_not_called()

    def test_larger_response_is_not_trusted_when_the_page_disagrees(self):
        self.seen(payload("a"), payload("a", "b", "c", "d"))
        items, _, issues = self.checked(payload("a"))
        self.assertEqual(len(items), 1)  # the larger body (4 rows) was not adopted
        self.assertTrue(issues)  # nothing matched the displayed rows, so the run stays partial

    def test_reload_supplies_the_confirmed_response(self):
        partial = payload("a")
        self.seen(partial)
        self.reload.side_effect = lambda *a, **k: self.seen(partial, payload("a", "b", "c"))
        items, _, issues = self.checked(partial)
        self.assertEqual((len(items), issues), (3, []))
        self.reload.assert_called_once()

    def test_persistent_failure_is_bounded_and_reported(self):
        partial = payload("a")
        self.seen(partial)
        self.reload.side_effect = lambda *a, **k: self.seen(partial)
        items, _, issues = self.checked(partial)
        self.assertEqual(len(items), 1)
        self.assertEqual(issues, ["COSC LEC: unmatched visible assessment rows"])
        self.reload.assert_called_once()  # one targeted retry only

    def test_repeated_responses_are_stored_once(self):
        response = Mock(ok=True, from_service_worker=False)
        response.json.return_value = payload("a", "b")
        with patch.object(discovery, "route_key", return_value=("cards", "c", "")):
            for _ in range(5):
                self.reader.observe(response)
            response.json.return_value = payload("a")
            self.reader.observe(response)
        self.assertEqual(len(self.reader.cards["c"]), 2)

    def test_failing_latest_response_falls_back_to_the_pages_successful_one(self):
        failing = Mock(status=400, ok=False, from_service_worker=False)
        failing.text.return_value = "bad request"
        self.reader.responses[("cards", "c", "")] = failing
        self.assertIsNone(self.reader.cards.get("c"))
        with self.assertRaises(discovery.DiscoveryError):
            self.reader.body("cards", "c", "LEC")
        self.seen(payload("a", "b", "c"))
        self.assertEqual(self.reader.body("cards", "c", "LEC")[0], payload("a", "b", "c"))

    def test_cache_is_trusted_for_assets_but_any_cached_api_response_is_refused(self):
        page = Mock()
        network = page.context.new_cdp_session.return_value
        discovery.configure_read_page(page)
        self.assertNotIn(unittest.mock.call("Network.setCacheDisabled", {"cacheDisabled": True}), network.send.call_args_list)
        handler = network.on.call_args.args[1]
        asset = {"response": {"url": "https://lms.binus.ac.id/static/app.js", "fromDiskCache": True}}
        fresh = {"response": {"url": "https://apim-bm7-prod-web.azure-api.net/func/x", "fromDiskCache": False}}
        handler(asset)
        handler(fresh)
        discovery.cache_check(page)  # nothing wrong: cached scripts and network API responses pass
        handler({"response": {"url": "https://apim-bm7-prod-web.azure-api.net/func/x", "fromDiskCache": True}})
        with self.assertRaisesRegex(discovery.DiscoveryError, "browser cache"):
            discovery.cache_check(page)
        network.send.assert_called_with("Network.setCacheDisabled", {"cacheDisabled": True})  # self-healing
        discovery.cache_check(page)  # cleared after the refusal

    def test_failed_responses_are_not_candidates(self):
        response = Mock(ok=False, from_service_worker=False)
        with patch.object(discovery, "route_key", return_value=("cards", "c", "")):
            self.reader.observe(response)
        self.assertNotIn("c", self.reader.cards)

    def test_duplicate_rows_collapse_by_stable_identifier(self):
        unique, issues = {}, []
        rows = records_for("a", "a", "b")
        Reader.remember(unique, rows, "COSC", "LEC", issues)
        self.assertEqual((sorted(k[1] for k in unique), issues), (["a", "b"], []))

    def test_conflicting_duplicate_is_flagged(self):
        unique, issues = {}, []
        Reader.remember(unique, records_for("a"), "COSC", "LEC", issues)
        changed = records_for("a")
        changed[0]["due"] = "2026-12-21T12:00:00+07:00"
        Reader.remember(unique, changed, "COSC", "LEC", issues)
        self.assertEqual(issues, ["COSC LEC: inconsistent repeated assessment"])
        self.assertEqual(len(unique), 1)


def records_for(*ids):
    return discovery.records(payload(*ids), URL, datetime(2026, 12, 2, tzinfo=WIB))[0]


if __name__ == "__main__":
    unittest.main()
