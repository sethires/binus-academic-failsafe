from datetime import datetime
from pathlib import Path
import sys
import tempfile
import unittest
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from binus_failsafe.discovery import (
    DiscoveryError, WIB, records, rendered_session_schedule, route_key, save_report,
    session_record, session_time_status,
)
from binus_failsafe.authentication import dashboard_landmark, digest


class DiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 2, tzinfo=WIB)
        self.row = dict(assesmentTitle="Example exercise", assessmentId="a", classId="c",
                        status="Not Started", dueDate="2026-12-01T12:00:00")
        self.group = dict(assessmentActivity="Personal Assignment", continuationToken=None, data=[self.row])
        self.payload = dict(continuationToken="null", data=[self.group])

    def read(self):
        return records(self.payload, "https://lms.binus.ac.id/", self.now)

    def test_automatic_landmark_requires_real_student_dashboard_shape(self):
        entry = "https://lms.binus.ac.id/"
        title = "Binusmaya - LMS Dashboard"
        lines = ["Student", "My Progress", "All Sessions", "Example - CODE1234567 - CL", "Class Progress"]
        self.assertEqual(dashboard_landmark(entry, entry, title, lines).digest, digest(lines[3]))
        self.assertIsNone(dashboard_landmark(entry, entry, "Sign in", lines))
        self.assertIsNone(dashboard_landmark(entry, entry, title, lines[1:]))
        self.assertIsNone(dashboard_landmark(entry, "https://example.org", title, lines))

    def test_deadline_update_and_newly_published(self):
        items, more = self.read()
        self.assertFalse(more)
        self.assertTrue(items[0]["overdue"])
        self.row["dueDate"] = "2026-12-10T05:00:00Z"
        self.group["data"].append(dict(self.row, assessmentId="b"))
        items, _ = self.read()
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0]["due"], "2026-12-10T12:00:00+07:00")
        self.assertFalse(items[0]["overdue"])

    def test_past_deadline_preserves_completion_and_unknown(self):
        for raw, expected in (("Submitted", "submitted"), ("Completed", "completed"),
                              ("Cancelled", "cancelled"), ("Unrecognized state", "unknown")):
            self.row["status"] = raw
            item = self.read()[0][0]
            self.assertEqual(item["status"], expected)
            self.assertFalse(item["overdue"])

    def test_missing_or_invalid_dates(self):
        for date in (None, "", "0001-01-01T00:00:00", "invalid"):
            self.row["dueDate"] = date
            item = self.read()[0][0]
            self.assertIsNone(item["due"])
            self.assertFalse(item["overdue"])

    def test_session_end_is_normalized_to_jakarta_without_losing_source(self):
        raw = "2026-12-05T05:30:00Z"
        item = session_record(dict(id="session",classSessionNumber=3,dateEnd=raw))
        self.assertEqual(item["end_raw"],raw)
        self.assertEqual(item["end_at"],"2026-12-05T12:30:00+07:00")
        self.assertEqual(session_record(dict(id="session",classSessionNumber=3,
            dateEnd="2026-12-05T12:30:00"))["end_at"],"2026-12-05T12:30:00+07:00")
        self.assertIsNone(session_record(dict(id="session",classSessionNumber=3,dateEnd="invalid"))["end_at"])

    def test_virtual_class_delivery_mode_with_numbered_suffix_is_accepted(self):
        body = "VIDEO CONFERENCE\nStart\n19 Nov 2026, 17:20 UTC+7\nEnd\n19 Nov 2026, 19:00 UTC+7\nDelivery Mode\nVirtual Class - VC_1"
        self.assertEqual(rendered_session_schedule(body)["delivery_mode"], "Virtual Class - VC_1")
        self.assertIsNone(rendered_session_schedule(body.replace("VC_1", "VC_1; drop")))
        button = body.replace("VIDEO CONFERENCE", "START LEARNING")
        self.assertEqual(rendered_session_schedule(button)["start_at"], "2026-11-19T17:20:00+07:00")

    def test_rendered_session_schedule_extracts_jakarta_fields_and_time_state(self):
        body = """Session
        Start
        30 Nov 2026, 00:00 UTC+7
        End
        06 Des 2026, 23:59 UTC+7
        Delivery Mode
        Online - OL
        Lecture Notes
        Continue Learning"""
        schedule = rendered_session_schedule(body)
        self.assertEqual(schedule, {
            "start_raw":"30 Nov 2026, 00:00 UTC+7",
            "start_at":"2026-11-30T00:00:00+07:00",
            "end_raw":"06 Des 2026, 23:59 UTC+7",
            "end_at":"2026-12-06T23:59:00+07:00",
            "delivery_mode":"Online - OL",
        })
        self.assertEqual(rendered_session_schedule(body.replace("Des","Dec"))["end_at"],
                         "2026-12-06T23:59:00+07:00")
        inline = """Start: 30 Nov 2026, 00:00 UTC+7
        End: 06 Des 2026, 23:59 UTC+7
        Delivery Mode: Online - OL"""
        self.assertEqual(rendered_session_schedule(inline),schedule)
        self.assertEqual(session_time_status("Verified",schedule["start_at"],schedule["end_at"],
                         datetime(2026,11,29,tzinfo=WIB)),"Future")
        self.assertEqual(session_time_status("Verified",schedule["start_at"],schedule["end_at"],
                         datetime(2026,12,4,tzinfo=WIB)),"Active")
        self.assertEqual(session_time_status("Unverified",schedule["start_at"],schedule["end_at"],
                         datetime(2026,12,4,tzinfo=WIB)),"Unknown")
        self.assertIsNone(rendered_session_schedule(body.replace("Online - OL","")))
        self.assertIsNone(rendered_session_schedule(body.replace("UTC+7","UTC+8")))

    def test_pagination_schema_and_missing_id(self):
        self.group["continuationToken"] = "more"
        self.assertTrue(self.read()[1])
        del self.row["assessmentId"]
        with self.assertRaises(DiscoveryError):
            self.read()
        with self.assertRaises(DiscoveryError):
            records({}, "url", self.now)

    def test_partial_report_keeps_existing_verified_report(self):
        with tempfile.TemporaryDirectory() as d:
            dest = Path(d)
            verified = save_report({"issues": []}, dest)
            before = verified.read_bytes()
            partial = save_report({"issues": ["unavailable"]}, dest)
            self.assertNotEqual(partial, verified)
            self.assertEqual(verified.read_bytes(), before)

    def test_only_observed_list_route_and_method(self):
        response = SimpleNamespace(request=SimpleNamespace(method="POST"),
                                   url="https://apim-bm7-assessment-prod.azure-api.net/func-bm7-assessment-prod/Assessment/Class/abc/Cards")
        self.assertEqual(route_key(response), ("cards", "abc", ""))
        response.request.method = "GET"
        self.assertIsNone(route_key(response))
        response.request.method = "POST"
        response.url = response.url.replace(".net/", ".net.example.org/")
        self.assertIsNone(route_key(response))
