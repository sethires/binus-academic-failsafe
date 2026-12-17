import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from binus_failsafe.navigation_telemetry import NavigationTelemetry, goto, redact_url, reload
from binus_failsafe.settings import load_settings


class Frame:
    def __init__(self):
        self.url = "about:blank"


class Page:
    def __init__(self):
        self.main_frame = Frame()
        self.url = self.main_frame.url
        self.listeners = {}

    def is_closed(self):
        return False

    def on(self, name, callback):
        self.listeners[name] = callback

    def goto(self, url, **_):
        self.url = self.main_frame.url = url
        self.listeners["framenavigated"](self.main_frame)

    def reload(self, **_):
        self.listeners["framenavigated"](self.main_frame)


class NavigationTelemetryTests(unittest.TestCase):
    def test_redaction_drops_query_fragment_and_path_identifiers(self):
        raw = ("https://lms.binus.ac.id/lms/course/12345678-1234-1234-1234-123456789abc/"
               "session/abcdef?sig=private#fragment")
        self.assertEqual(redact_url(raw),
                         "https://lms.binus.ac.id/lms/course/{id}/session/{id}")
        self.assertNotIn("private", redact_url(raw))

    def test_counts_revisits_reloads_reasons_timing_and_structured_error(self):
        ticks = iter((0.0, 0.1, 0.2, 0.3, 0.4, 0.6, 0.7, 0.8))
        with tempfile.TemporaryDirectory() as directory:
            telemetry = NavigationTelemetry(detail=False, log_dir=Path(directory),
                                            clock=lambda: next(ticks))
            page = Page()
            telemetry.attach_page(page)
            grouping = telemetry.group("TEST1234567", "LEC", "2")
            url = "https://lms.binus.ac.id/lms/course/12345678-1234-1234-1234-123456789abc/session/s?token=x"
            goto(page, url, "open session catalog", group=grouping, wait_until="domcontentloaded")
            goto(page, url.replace("token=x", "token=y"), "open session catalog", group=grouping,
                 wait_until="domcontentloaded")
            reload(page, "retry catalog", group=grouping, wait_until="domcontentloaded")
            telemetry.log_error(stage="catalog discovery", scope="TEST1234567 session 2",
                                reason="Classroom catalog request failed.", error=ValueError("HTTP 503"),
                                group=grouping, context={"catalog": "Resource/Student"})
            telemetry.groups[(None,"LEC",None)] += 1
            report_path = telemetry.finish()
            report = json.loads(report_path.read_text(encoding="utf-8"))

        self.assertEqual(report["total_navigations"], 3)
        self.assertEqual(report["navigation_requests"], 2)
        self.assertEqual(report["unique_url_count"], 1)
        self.assertEqual(report["repeated_visits"][0]["repeat_count"], 2)
        self.assertEqual(report["reload_count"], 1)
        self.assertEqual(report["navigation_reasons"], {"open session catalog": 2, "retry catalog": 1})
        self.assertGreater(report["operation_elapsed_ms_by_reason"]["open session catalog"], 0)
        self.assertTrue(any(group["session_number"] == "2" for group in report["groups"]))
        self.assertNotIn("events", report)
        self.assertEqual(report["errors"][0]["operation_id"], report["operation_id"])
        self.assertEqual(report["errors"][0]["error_type"], "ValueError")
        self.assertIn("timestamp", report["errors"][0])
        self.assertEqual(report["errors"][0]["failure_reason"], "Classroom catalog request failed.")

    def test_verbose_navigation_events_are_opt_in(self):
        with tempfile.TemporaryDirectory() as directory:
            telemetry = NavigationTelemetry(detail=True, log_dir=Path(directory))
            page = Page()
            telemetry.attach_page(page)
            goto(page, "https://lms.binus.ac.id/lms/assessment", "open assessments")
            report = telemetry.summary()
        self.assertTrue(report["detail_enabled"])
        self.assertTrue(any(event["type"] == "navigation" for event in report["events"]))

    def test_redacted_route_tokens_preserve_distinct_session_visits(self):
        telemetry = NavigationTelemetry()
        page = Page()
        telemetry.attach_page(page)
        first = "https://lms.binus.ac.id/lms/course/11111111-1111-1111-1111-111111111111/session/aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
        second = first.replace("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
                               "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb")
        goto(page, first, "open session")
        goto(page, second, "open session")
        report = telemetry.summary()
        self.assertEqual(report["unique_url_count"], 2)
        self.assertEqual(report["repeated_visits"], [])
        self.assertNotIn("11111111", json.dumps(report))
        self.assertNotIn("aaaaaaaa", json.dumps(report))

    def test_nested_navigation_keeps_batch_group(self):
        telemetry = NavigationTelemetry()
        page = Page()
        telemetry.attach_page(page)
        group = telemetry.group("TEST1234567", "LEC", "2")
        with telemetry.action(page, "batch verify classroom progress", group=group):
            page.goto("https://lms.binus.ac.id/lms/course/12345678/session/22222222")
        report = telemetry.summary()
        self.assertEqual(report["navigation_reasons"], {"batch verify classroom progress": 1})
        self.assertEqual(report["groups"][0]["class_code"], "TEST1234567")
        self.assertEqual(report["groups"][0]["session_number"], "2")

    def test_popup_navigation_is_captured_with_parent_batch_reason(self):
        telemetry = NavigationTelemetry()
        opener, popup = Page(), Page()
        telemetry.attach_page(opener)
        group = telemetry.group("TEST1234567", "LEC", "2")
        url = "https://lms.binus.ac.id/lms/view-article/11111111/22222222/33333333"
        with telemetry.action(opener, "batch open material viewer", group=group):
            opener.listeners["popup"](popup)
            popup.goto(url)
        popup.goto(url)
        report = telemetry.summary()
        self.assertEqual(report["total_navigations"], 2)
        self.assertEqual(report["unique_url_count"], 1)
        self.assertEqual(report["repeated_visits"][0]["repeat_count"], 1)
        self.assertEqual(report["navigation_reasons"],
                         {"batch open material viewer": 1, "browser-driven": 1})
        self.assertNotIn("11111111", json.dumps(report))

    def test_navigation_detail_configuration_is_boolean_and_opt_in(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "default.toml"
            path.write_text('[browser]\nentry_url="https://lms.binus.ac.id/"\n'
                            'navigation_seconds=35\nlogin_minutes=15\n'
                            '[diagnostics]\nnavigation_detail=true\n', encoding="utf-8")
            self.assertTrue(load_settings(Path(directory)).navigation_detail)
            path.write_text('[browser]\nentry_url="https://lms.binus.ac.id/"\n'
                            'navigation_seconds=35\nlogin_minutes=15\n'
                            '[diagnostics]\nnavigation_detail="yes"\n', encoding="utf-8")
            with self.assertRaises(ValueError):
                load_settings(Path(directory))


if __name__ == "__main__":
    unittest.main()
