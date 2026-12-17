"""A single interactive login or read-only dashboard check per process."""

from contextlib import contextmanager
from enum import Enum
from hashlib import sha256
import msvcrt
import re
import time

from playwright.sync_api import Error as BrowserError, sync_playwright

from .settings import PORTALS, secure_host
from .state import Landmark, safe_dir
from .navigation_telemetry import goto


class Session(str, Enum):
    REQUIRED = "login_required"
    OBSERVED = "dashboard_marker_verified"
    DENIED = "access_denied"
    UNKNOWN = "unverified"
    UNAVAILABLE = "connection_or_service_error"
    CANCELLED = "login_cancelled_or_timed_out"


def digest(line: str) -> str:
    return sha256(" ".join(line.split()).encode("utf-8")).hexdigest()


def dashboard_landmark(entry, url, title, lines):
    """Recognize the enrolled-course chart seen on the signed-in student dashboard."""
    host = secure_host(url)
    if (host != "lms.binus.ac.id" or title != "Binusmaya - LMS Dashboard"
            or not {"Student", "My Progress", "All Sessions", "Class Progress"}.issubset(lines)):
        return None
    chart = lines[lines.index("All Sessions") + 1:lines.index("Class Progress")]
    for line in chart:
        if re.search(r"[A-Z]{4}[0-9]{7}\s*-\s*(CL|LEC|LAB)$", line.strip()):
            return Landmark(entry, host, digest(line))
    return None


def classify(url, status, lines, marker):
    host = secure_host(url)
    if status is None or status >= 500 or status in (408, 429):
        return Session.UNAVAILABLE
    if host not in PORTALS and host != "login.microsoftonline.com":
        return Session.UNKNOWN
    if status == 403:
        return Session.DENIED
    if status == 401:
        return Session.REQUIRED
    if not 200 <= status < 300:
        return Session.UNKNOWN
    if host == "login.microsoftonline.com":
        return Session.REQUIRED
    if marker and host == marker.host and any(digest(line) == marker.digest for line in lines):
        return Session.OBSERVED
    return Session.UNKNOWN


@contextmanager
def edge(directory, settings, *, visible):
    with sync_playwright() as pw:
        context = pw.chromium.launch_persistent_context(
            str(safe_dir(directory / "edge-profile")),
            channel="msedge", headless=not visible, chromium_sandbox=True,
            args=[] if visible else ["--js-flags=--optimize-for-size", "--blink-settings=imagesEnabled=false",
                                     "--disable-gpu", "--disable-software-rasterizer"],
            accept_downloads=False, ignore_https_errors=False,
            ignore_default_args=["--password-store=basic", "--use-mock-keychain"],
            timeout=settings.navigation_seconds * 1000,
        )
        try:
            context.set_default_timeout(settings.navigation_seconds * 1000)
            yield context
        finally:
            context.close()


def check(directory, settings, marker):
    if marker is None or marker.entry != settings.entry_url:
        return Session.UNKNOWN
    with edge(directory, settings, visible=False) as context:
        page = context.new_page()
        return check_page(page, settings, marker)


def check_page(page, settings, marker):
    """Verify the session; retry once when the first look is inconclusive (transient sign-in interstitial)."""
    result = _check_once(page, settings, marker)
    if result not in (Session.UNKNOWN, Session.UNAVAILABLE):
        return result
    try:
        print(f"Session check inconclusive ({result.value}); final host {secure_host(page.url)!r}, "
              f"title {page.title()!r}. Retrying once.")
    except BrowserError:
        print(f"Session check inconclusive ({result.value}). Retrying once.")
    return _check_once(page, settings, marker)


def _check_once(page, settings, marker):
    if marker is None or marker.entry != settings.entry_url:
        return Session.UNKNOWN
    # Track main-document HTTP status across client-side sign-in redirects.
    # Ignore frames, resources and background telemetry.
    document_host, document_status = "", None

    def observe(response):
        nonlocal document_host, document_status
        request = response.request
        if request.is_navigation_request() and request.frame == page.main_frame:
            document_host = secure_host(response.url)
            document_status = response.status

    page.on("response", observe)
    goto(page, settings.entry_url, "verify LMS entry", wait_until="domcontentloaded")
    deadline = time.monotonic() + settings.navigation_seconds
    while not page.is_closed():
        url = page.url
        host = secure_host(url)
        status = document_status if host == document_host else None
        lines = []
        if host == marker.host:
            try:
                lines = page.locator("body").inner_text(timeout=1000).splitlines()
            except BrowserError:
                pass
        if page.url != url:
            if time.monotonic() >= deadline:
                break
            continue
        result = classify(url, status, lines, marker)
        # Microsoft may silently redirect an existing session back to BINUS.
        if result in {Session.OBSERVED, Session.DENIED} or time.monotonic() >= deadline:
            return result
        page.wait_for_timeout(400)
    return Session.UNKNOWN


def enroll(directory, settings):
    print("Complete Microsoft sign-in and MFA in Edge. The app recognizes the enrolled-course dashboard.")
    print("If it stays open, select one full course title line and press Enter in THIS console.")
    print("Press Esc in the console to cancel.", flush=True)
    with edge(directory, settings, visible=True) as context:
        page = context.pages[0] if context.pages else context.new_page()
        goto(page, settings.entry_url, "open LMS for sign-in", wait_until="domcontentloaded")
        deadline = time.monotonic() + settings.login_minutes * 60
        next_dashboard_check = 0
        marker = None
        while context.pages and time.monotonic() < deadline:
            if time.monotonic() >= next_dashboard_check:
                next_dashboard_check = time.monotonic() + 2
                for tab in reversed(context.pages):
                    if secure_host(tab.url) != "lms.binus.ac.id":
                        continue
                    try:
                        title = tab.title()
                        if title == "Binusmaya - LMS Dashboard":
                            marker = dashboard_landmark(settings.entry_url, tab.url, title,
                                tab.locator("body").inner_text(timeout=1000).splitlines())
                    except BrowserError:
                        continue
                    if marker:
                        break
                if marker:
                    break
            if msvcrt.kbhit():
                key = msvcrt.getwch()
                if key == "\x1b":
                    break
                if key == "\r":
                    for tab in reversed(context.pages):
                        host = secure_host(tab.url)
                        if host not in PORTALS:
                            continue
                        selection, lines = tab.evaluate(
                            "() => [String(window.getSelection()).trim(), document.body.innerText.split(/\\r?\\n/)]"
                        )
                        if (4 <= len(selection) <= 200 and "\n" not in selection
                                and digest(selection) in {digest(line) for line in lines}):
                            marker = Landmark(settings.entry_url, host, digest(selection))
                            break
                    if marker:
                        break
                    print("Select one complete dashboard line on a configured BINUS portal and press Enter.", flush=True)
            context.pages[0].wait_for_timeout(200)
    if marker is None:
        return Session.CANCELLED
    print("Reopening the dedicated profile to verify that the dashboard is accessible.", flush=True)
    result = check(directory, settings, marker)
    if result == Session.OBSERVED:
        marker.save(directory)
    return result
