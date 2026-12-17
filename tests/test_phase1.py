from contextlib import contextmanager
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
from unittest.mock import patch

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))

from binus_failsafe import authentication as auth
from binus_failsafe.settings import Settings, load_settings, secure_host
from binus_failsafe.state import BusyError, Landmark, execution_lock, safe_dir


ENTRY = "https://lms.binus.ac.id/"
MICROSOFT = "https://login.microsoftonline.com/"
SETTINGS = Settings(ENTRY, 2, 1)
# Real headless Edge on a cold CI runner can need more than 2 s to launch; no assertion depends on the timeout.
EDGE_SETTINGS = Settings(ENTRY, 30, 1)
TITLE = "Example enrolled course"
MARKER = Landmark(ENTRY, "lms.binus.ac.id", auth.digest(TITLE))


class RetryTests(unittest.TestCase):
    def page(self):
        page = unittest.mock.Mock()
        page.url = ENTRY + "lms/dashboard"
        page.title.return_value = "Sign in | Binusmaya"
        return page

    def test_inconclusive_check_retries_once_then_succeeds(self):
        with patch.object(auth, "_check_once", side_effect=[auth.Session.UNKNOWN, auth.Session.OBSERVED]) as once:
            self.assertEqual(auth.check_page(self.page(), SETTINGS, MARKER), auth.Session.OBSERVED)
        self.assertEqual(once.call_count, 2)

    def test_required_session_is_not_retried(self):
        with patch.object(auth, "_check_once", return_value=auth.Session.REQUIRED) as once:
            self.assertEqual(auth.check_page(self.page(), SETTINGS, MARKER), auth.Session.REQUIRED)
        once.assert_called_once()

    def test_persistent_failure_stays_unverified_after_one_retry(self):
        with patch.object(auth, "_check_once", return_value=auth.Session.UNKNOWN) as once:
            self.assertEqual(auth.check_page(self.page(), SETTINGS, MARKER), auth.Session.UNKNOWN)
        self.assertEqual(once.call_count, 2)


class EvidenceTests(unittest.TestCase):
    def test_dashboard_requires_exact_marker_and_successful_response(self):
        self.assertEqual(auth.classify(ENTRY, 200, [TITLE], MARKER), auth.Session.OBSERVED)
        for url, status, lines in [(ENTRY, 200, []), (ENTRY, 200, [TITLE + " II"]),
                                   ("https://ol.binus.ac.id/", 200, [TITLE]),
                                   (ENTRY, 504, [TITLE]), (ENTRY, None, [TITLE])]:
            with self.subTest(url=url, status=status, lines=lines):
                self.assertNotEqual(auth.classify(url, status, lines, MARKER), auth.Session.OBSERVED)

    def test_expiry_access_denial_and_network_error(self):
        cases = [(MICROSOFT, 200, auth.Session.REQUIRED), (ENTRY, 401, auth.Session.REQUIRED),
                 (ENTRY, 403, auth.Session.DENIED), (ENTRY, 429, auth.Session.UNAVAILABLE),
                 (ENTRY, None, auth.Session.UNAVAILABLE), (ENTRY, 503, auth.Session.UNAVAILABLE)]
        for url, status, expected in cases:
            self.assertEqual(auth.classify(url, status, [], MARKER), expected)

    def test_untrusted_urls(self):
        for url in ["http://lms.binus.ac.id/", "https://x@lms.binus.ac.id/",
                    "https://lms.binus.ac.id:456/", "https://lms.binus.ac.id.example.org/",
                    "https://login.microsoftonline.com.example.org/"]:
            self.assertEqual(auth.classify(url, 200, [TITLE], MARKER), auth.Session.UNKNOWN)
            with self.assertRaises(ValueError):
                Settings(url, 30, 5)
        self.assertEqual(secure_host("https://lms.binus.ac.id:xxx"), "")

    def test_config_overrides_and_invalid_types(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "default.toml").write_text(f'[browser]\nentry_url="{ENTRY}"\nnavigation_seconds=30\nlogin_minutes=15')
            local = root / "local.toml"
            local.write_text("[browser]\nlogin_minutes=8")
            self.assertEqual(load_settings(root).login_minutes, 8)
            for value in ("true", "0", "61"):
                local.write_text(f"[browser]\nlogin_minutes={value}")
                with self.assertRaises(ValueError):
                    load_settings(root)

    def test_marker_roundtrip_and_portal_change(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            self.assertIsNone(Landmark.load(root))
            self.assertEqual(auth.check(root, SETTINGS, None), auth.Session.UNKNOWN)
            MARKER.save(root)
            self.assertEqual(Landmark.load(root), MARKER)
            self.assertNotIn(TITLE, (root / "landmark.json").read_text())
            other = Settings("https://ol.binus.ac.id/", 2, 1)
            self.assertEqual(auth.check(root, other, MARKER), auth.Session.UNKNOWN)

    def test_lock_exclusion_and_restart_after_abrupt_exit(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            code = ("import os,sys; from pathlib import Path; from binus_failsafe.state import execution_lock; "
                    "lock=execution_lock(Path(sys.argv[1])); lock.__enter__(); os._exit(0)")
            with execution_lock(root):
                contender = subprocess.run([sys.executable, "-c", code, d], cwd=SRC, capture_output=True)
                self.assertNotEqual(contender.returncode, 0)
                self.assertIn(b"BusyError", contender.stderr)
            subprocess.run([sys.executable, "-c", code, d], cwd=SRC, check=True)
            with execution_lock(root):
                self.assertTrue((root / "session.lock").is_file())

    def test_junction_refused(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            target = root / "target"
            target.mkdir()
            link = root / "alias"
            subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], check=True, capture_output=True)
            with self.assertRaises(ValueError):
                safe_dir(link)
            link.rmdir()


class EdgeFixtureTests(unittest.TestCase):
    """Real Edge and persistent profile. Documents and redirects come from local fixtures."""

    def test_interactive_enrollment_requires_successful_reopen(self):
        actual_edge = auth.edge
        allow_reopen = False

        @contextmanager
        def fixture(directory, settings, *, visible):
            with actual_edge(directory, settings, visible=False) as context:
                def respond(route):
                    if not visible and not allow_reopen:
                        route.fulfill(status=403, body="Forbidden")
                    else:
                        route.fulfill(content_type="text/html", body="<h1>Example enrolled course</h1>"
                                      "<script>let r=document.createRange();r.selectNodeContents("
                                      "document.querySelector('h1'));getSelection().addRange(r)</script>")
                context.route("**/*", respond)
                yield context

        with tempfile.TemporaryDirectory() as d, patch.object(auth, "edge", fixture), \
                patch("msvcrt.kbhit", return_value=True), patch("msvcrt.getwch", return_value="\r"):
            root = Path(d)
            self.assertEqual(auth.enroll(root, EDGE_SETTINGS), auth.Session.DENIED)
            self.assertIsNone(Landmark.load(root))
            allow_reopen = True
            self.assertEqual(auth.enroll(root, EDGE_SETTINGS), auth.Session.OBSERVED)
            self.assertEqual(Landmark.load(root), MARKER)

    def test_profile_reopen_expiry_and_interruption(self):
        actual_edge = auth.edge
        mode = "enroll"

        @contextmanager
        def fixture(directory, settings, *, visible):
            with actual_edge(directory, settings, visible=False) as context:
                def respond(route):
                    if mode == "offline":
                        route.abort("internetdisconnected")
                    elif route.request.url == MICROSOFT:
                        route.fulfill(content_type="text/html", body="<p>Fixture sign-in</p>")
                    elif route.request.url != ENTRY:
                        route.abort()
                    elif mode == "expired":
                        # A fulfilled HTTP redirect can leave the routed request. Use a new,
                        # client-side navigation so the Microsoft response also comes from this fixture.
                        route.fulfill(content_type="text/html", body=f"<script>location.replace('{MICROSOFT}')</script>")
                    else:
                        route.fulfill(content_type="text/html", body=(
                            "<body><script>document.body.innerText=localStorage.enrolled || 'Sign in'</script></body>"
                        ))
                context.route("**/*", respond)
                yield context

        with tempfile.TemporaryDirectory() as d, patch.object(auth, "edge", fixture):
            root = Path(d)
            with fixture(root, EDGE_SETTINGS, visible=False) as context:
                page = context.new_page()
                page.goto(ENTRY)
                page.evaluate("(text) => localStorage.setItem('enrolled', text)", TITLE)
            self.assertEqual(auth.check(root, EDGE_SETTINGS, MARKER), auth.Session.OBSERVED)
            mode = "expired"
            self.assertEqual(auth.check(root, EDGE_SETTINGS, MARKER), auth.Session.REQUIRED)
            mode = "offline"
            with self.assertRaises(auth.BrowserError):
                auth.check(root, EDGE_SETTINGS, MARKER)


if __name__ == "__main__":
    unittest.main()
