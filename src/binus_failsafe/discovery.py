"""Read the running-period assessment index through the student's normal LMS views."""

from collections import Counter
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import json
import re
import time
from urllib.parse import urlsplit
from playwright.sync_api import Error as BrowserError

from .authentication import Session, check_page, edge
from .navigation_telemetry import reload
from .settings import ROOT, secure_host
from .state import Landmark, write_private_json


WIB = timezone(timedelta(hours=7), "WIB")
COURSE = "apim-bm7-prod-web.azure-api.net"
ASSESS = "apim-bm7-assessment-prod.azure-api.net"
LMS = "lms.binus.ac.id"


class DiscoveryError(Exception):
    """Message contains only local diagnostic categories."""


def detail_identity(url):
    if secure_host(url) != LMS:
        return None
    parts = urlsplit(url)
    match = re.fullmatch(r"/lms/course/[\w-]+/classId/([\w-]+)/resourceId/([\w-]+)/sessionId/([\w-]+)/0/?", parts.path)
    return match.groups() if match and not parts.query and not parts.fragment else None


def assignment_link(url, assignment):
    """Keep only the address actually shown for the identity-checked detail response."""
    if detail_identity(url) == (assignment["class_id"], assignment["content_id"], assignment["session_id"]):
        return url
    return None


def require(ok, message):
    if not ok:
        raise DiscoveryError(message)


def date_value(raw):
    if not isinstance(raw, str) or not raw or raw.startswith("0001-"):
        return None
    try:
        value = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=WIB)
    return value.astimezone(WIB)


SESSION_MONTHS = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "mei": 5, "jun": 6,
    "jul": 7, "aug": 8, "agu": 8, "sep": 9, "oct": 10, "okt": 10,
    "nov": 11, "dec": 12, "des": 12,
}


def rendered_session_date(value):
    match = re.fullmatch(
        r"(\d{1,2})\s+([A-Za-z]{3})\s+(\d{4}),\s*(\d{2}):(\d{2})\s+UTC\+7",
        value.strip() if isinstance(value, str) else "",
    )
    if not match:
        return None
    day, month, year, hour, minute = match.groups()
    month_number = SESSION_MONTHS.get(month.casefold())
    if not month_number:
        return None
    try:
        return datetime(int(year), month_number, int(day), int(hour), int(minute), tzinfo=WIB)
    except ValueError:
        return None


def rendered_session_schedule(text):
    if not isinstance(text, str):
        return None
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    values = {}
    for label in ("Start", "End", "Delivery Mode"):
        hits = []
        for index, line in enumerate(lines):
            match = re.fullmatch(re.escape(label) + r"(?:\s*:\s*|\s+)?(.*)", line, re.I)
            if match:
                value = match[1].strip()
                if not value and index + 1 < len(lines):
                    value = lines[index + 1]
                # Ignore unrelated lines such as a "START LEARNING" button.
                if label == "Delivery Mode" or rendered_session_date(value):
                    hits.append(value)
        if len(hits) != 1:
            return None
        values[label] = hits[0]
    start, end = rendered_session_date(values["Start"]), rendered_session_date(values["End"])
    delivery = values["Delivery Mode"]
    if (not start or not end or end < start or len(delivery) > 80
            or not re.fullmatch(r"[A-Za-z][A-Za-z0-9 /()_-]{0,50}\s+-\s+[A-Z]{2}(?:_[0-9]{1,2})?", delivery)):
        return None
    return {
        "start_raw": values["Start"],
        "start_at": start.isoformat(timespec="seconds"),
        "end_raw": values["End"],
        "end_at": end.isoformat(timespec="seconds"),
        "delivery_mode": delivery,
    }


def session_time_status(schedule_status, start_at, end_at, now=None):
    if schedule_status != "Verified":
        return "Unknown"
    start, end = date_value(start_at), date_value(end_at)
    if not start:
        return "Unknown"
    now = (now or datetime.now(WIB)).astimezone(WIB)
    if start > now:
        return "Future"
    if end and end < now:
        return "Ended"
    return "Active"


def session_record(row):
    raw_end = row.get("dateEnd")
    end = date_value(raw_end)
    return dict(id=row["id"], number=row["classSessionNumber"], end_raw=raw_end,
                end_at=end.isoformat() if end else None)


def from_card(row, group, source, now):
    title, identifier, owner = (row.get(k) for k in ("assesmentTitle", "assessmentId", "classId"))
    require(all(isinstance(v, str) and v.strip() for v in (title, identifier, owner)),
            "Unexpected assessment identity fields.")
    due, start = date_value(row.get("dueDate")), date_value(row.get("dateStart"))
    raw = row.get("status")
    status = {"not started": "not_started", "in progress": "in_progress", "submitted": "submitted",
              "completed": "completed", "cancelled": "cancelled", "overdue": "overdue"}.get(str(raw).casefold(), "unknown")
    overdue = bool(due and due < now and status in {"not_started", "in_progress", "overdue"})
    instruction = row.get("instructions") or {}
    files = instruction.get("attachment") or []
    return dict(id=identifier, class_id=owner, session_id=row.get("classSessionId"),
                session_number=row.get("sessionNumber"), title=title, category=group["assessmentActivity"],
                mode=row.get("assessmentMode"), start=start.isoformat() if start else None,
                due=due.isoformat() if due else None, raw_status=raw, status=status, overdue=overdue,
                restricted=row.get("isRestricted"), assessment_list_url=source,
                content_id=row.get("classSessionContentId"), has_instruction_files=bool(files))


def records(payload, source, now):
    require(isinstance(payload, dict) and isinstance(payload.get("data"), list)
            and "continuationToken" in payload, "Unexpected class assessment response.")
    rows = []
    more = payload["continuationToken"] not in ("null", "", None)
    for group in payload["data"]:
        require(isinstance(group, dict) and isinstance(group.get("data"), list)
                and isinstance(group.get("assessmentActivity"), str) and "continuationToken" in group,
                "Unexpected assessment group.")
        more |= group["continuationToken"] not in ("null", "", None)
        for row in group["data"]:
            require(isinstance(row, dict), "Unexpected assessment row.")
            rows.append(from_card(row, group, source, now))
    return rows, more


def route_key(response):
    """Match only the university app's observed class-list reads. Never inspect auth headers."""
    host = secure_host(response.url)
    path = urlsplit(response.url).path
    if host == COURSE and response.request.method == "GET":
        match = re.fullmatch(r"/func-bm7-course-prod/Course/Period/([^/]+)/Component/([^/]+)/student", path)
        if match:
            return "roster", match[2], match[1]
        match = re.fullmatch(r"/func-bm7-course-prod/ClassSession/Class/([^/]+)/Student", path)
        if match:
            return "sessions", match[1], ""
    if host == ASSESS and response.request.method == "POST":
        match = re.fullmatch(r"/func-bm7-assessment-prod/Assessment/Class/([^/]+)/Cards", path)
        if match:
            return "cards", match[1], ""
    return None


class Reader:
    def __init__(self, page, seconds):
        self.page = page
        self.seconds = seconds
        self.responses = {}
        self.cards = {}
        self.deadline = time.monotonic() + 240
        page.on("response", self.observe)

    def observe(self, response):
        key = route_key(response)
        if key:
            self.responses[key] = response
            if key[0] == "cards" and response.ok and not response.from_service_worker:
                # The page re-requests the list several times, some filtered. Keep each distinct body.
                try:
                    payload = response.json()
                except (BrowserError, ValueError):
                    return
                seen = self.cards.setdefault(key[1], [])
                if payload not in seen:
                    seen.append(payload)
                    del seen[:-20]

    def body(self, kind, identity, component=None):
        until = min(self.deadline,time.monotonic()+self.seconds)
        for attempt in range(2):
            remaining = until-time.monotonic()
            require(remaining>0,"Timed out waiting for the LMS class data.")
            match = next(((key,response) for key,response in self.responses.items()
                          if key[:2]==(kind,identity)),None)
            if match:
                key,response = match
            else:
                def relevant(response):
                    key = route_key(response)
                    return key is not None and key[:2]==(kind,identity)
                try:
                    response = self.page.wait_for_event("response",predicate=relevant,timeout=remaining*1000)
                except BrowserError as exc:
                    raise DiscoveryError("Timed out waiting for the LMS class data.") from exc
                key = route_key(response)
            period = key[2]
            require(not response.from_service_worker,f"LMS {kind} response came from the offline worker.")
            unavailable = kind=="cards" and response.status==400 and response.text().strip()=="Sequence contains no elements"
            if unavailable and component=="CL":
                self.page.get_by_text(
                    "Assessment is not available for the CL course component. If this course has more than one component, please check the other course components.",
                    exact=True).wait_for()
                return None,period
            transient = response.status in (502,503,504) or unavailable
            if (kind=="cards" and attempt==0 and transient and secure_host(self.page.url)==LMS
                    and urlsplit(self.page.url).path.rstrip("/")==f"/lms/course/{identity}/assessment"):
                self.responses.pop(key,None)
                reload(self.page, "retry assessment response", wait_until="domcontentloaded")
                continue
            if kind=="cards" and not response.ok and self.cards.get(identity):
                # The page also issues failing requests for the same list. Use its own successful
                # response; checked() still verifies it against the displayed table.
                return self.cards[identity][-1],period
            require(response.ok,f"LMS {kind} response returned HTTP {response.status}.")
            return response.json(),period

    def overview(self, component=None):
        require(time.monotonic() < self.deadline, "Read-only discovery time limit reached.")
        require(secure_host(self.page.url) == LMS, "Session left the verified LMS.")
        if urlsplit(self.page.url).path.rstrip("/") != "/lms/assessment":
            with self._action("open assessment overview"):
                self.page.locator("a[href='/lms/assessment']:visible").click()
                self.page.locator(".assessment__card").first.wait_for()
        tabs = self.page.locator(".label-tab:visible")
        tabs.first.wait_for()
        if component and self.page.locator(".label-tab.active").inner_text() != component:
            with self._action("select assessment component", component=component):
                self.page.locator(".label-tab:visible").filter(
                    has_text=re.compile("^" + re.escape(component) + "$")).click()
        return tabs.all_inner_texts()

    def _action(self, reason, component=None, course_code=None):
        telemetry = getattr(self.page, "_binus_navigation_telemetry", None)
        if telemetry:
            return telemetry.action(self.page, reason,
                                    telemetry.group(course_code, component))
        from contextlib import nullcontext
        return nullcontext()

    def read(self):
        components = self.overview()
        period_label = self.page.locator(".dd__single-value:visible").first.inner_text()
        now = datetime.now(WIB)
        report = dict(observed_at=now.isoformat(), period=period_label, classes=[], obligations=[], issues=[])
        unique = {}
        for component in components:
            self.overview(component)
            roster, period = self.body("roster", component)
            require(isinstance(roster, list), "Unexpected course roster.")
            for index, course in enumerate(roster):
                if index:
                    self.overview(component)
                class_id, code, section = (course[k] for k in ("classId", "courseCode", "classCode"))
                require(course["ssrComponent"] == component, "Class component changed during discovery.")
                card = self.page.locator(".assessment__card").filter(
                    has=self.page.get_by_text(code, exact=True)).filter(has=self.page.get_by_text(section, exact=True))
                # Wait for the list for this component to finish rendering.
                with self._action("open course assessment", component=component, course_code=code):
                    card.click()
                    self.page.wait_for_url(re.compile(r"/lms/course/" + re.escape(class_id) + r"/assessment/?$"))
                source = self.page.url
                require(secure_host(source) == LMS, "Unexpected assessment origin.")
                payload, _ = self.body("cards", class_id, component)
                sessions, _ = self.body("sessions", class_id)
                require(sessions["courseCode"] == code and str(sessions["academicPeriod"]) == period
                        and sessions["ssrComponent"] == component, "Course identity mismatch.")
                report["classes"].append(dict(class_id=class_id, course_id=sessions["courseId"],
                    course_code=code, title=course["courseName"], component=component, section=section,
                    period_id=sessions["academicPeriodId"], period_code=period, url=source,
                    assessment_view="listed" if payload is not None else "unavailable_for_component",
                    sessions=[session_record(x) for x in sessions["sessions"]]))
                if payload is None:
                    continue
                items, more, issues = self.checked(class_id, payload, source, now, code, component)
                if more:
                    report["issues"].append(f"{code} {component}: additional page reported by LMS")
                report["issues"].extend(issues)
                self.remember(unique, items, code, component, report["issues"])
        try:
            cache_check(self.page)
        except DiscoveryError as exc:
            report["issues"].append(str(exc))
        report["obligations"] = list(unique.values())
        return report

    def checked(self, class_id, payload, source, now, code, component):
        """Rows from the observed list, verified against the page. One bounded retry if the page disagrees."""
        items, more = records(payload, source, now)
        if items:
            self.page.locator("table tbody tr").first.wait_for()
        issues = []
        self.verify_table(items, code, component, issues)
        if issues:
            recovered = self.retry_cards(class_id, source, now, code, component)
            if recovered:
                items, more = recovered
                issues = []
        return items, more, issues

    def retry_cards(self, class_id, source, now, code, component):
        """Accept only a distinct response whose rows the displayed table confirms exactly.

        First look at the other responses already captured for this class, then reload this
        course page once. Never chooses by row count. Returns None when nothing is confirmed.
        """
        for reloaded in (False, True):
            if reloaded:
                require(time.monotonic() < self.deadline, "Read-only discovery time limit reached.")
                self.cards.pop(class_id, None)
                self.responses.pop(("cards", class_id, ""), None)
                reload(self.page, "retry incomplete assessment list", wait_until="domcontentloaded")
                self.page.locator("table tbody tr").first.wait_for()
            end = min(self.deadline, time.monotonic() + (6 if reloaded else 3))
            while True:
                for candidate in reversed(self.cards.get(class_id, [])):
                    try:
                        items, more = records(candidate, source, now)
                    except DiscoveryError:
                        continue
                    issues = []
                    if items:
                        self.verify_table(items, code, component, issues)
                        if not issues:
                            return items, more
                if time.monotonic() >= end:
                    break
                self.page.wait_for_timeout(500)
        return None

    @staticmethod
    def remember(unique, items, code, component, issues):
        for item in items:
            key = item["class_id"], item["id"], item["session_id"]
            previous = unique.get(key)
            if previous:
                if any(previous[k] != item[k] for k in ("status", "due", "title")):
                    issues.append(f"{code} {component}: inconsistent repeated assessment")
            else:
                unique[key] = item

    def verify_table(self, items, code, component, issues):
        # The LMS presents Expired in the date cell independently of the status cell.
        tables = self.page.locator("table:visible").evaluate_all("""tables => tables.map(t => ({
            headers: [...t.tHead.rows[0].cells].map(c => c.innerText.trim()),
            rows: [...t.tBodies[0].rows].map(r => [...r.cells].map(c => c.innerText.trim()))
        }))""")
        visible = Counter()
        for table in tables:
            heads = table["headers"]
            require(all(x in heads for x in ("Title", "Due Date", "Status")), "Assessment table layout changed.")
            for row in table["rows"]:
                if len(row) != len(heads):
                    continue
                title = row[heads.index("Title")].splitlines()
                status = row[heads.index("Status")].splitlines()
                if title and status:
                    visible[(title[-1].strip(), status[0].strip(), " ".join(row[heads.index("Due Date")].split()))] += 1
        for item in items:
            due = date_value(item["due"])
            expected = due.strftime("%d %b %Y, %H:%M UTC+7") if due else ""
            key = next((k for k, count in visible.items() if count and k[:2] == (item["title"], item["raw_status"])
                        and expected and expected in k[2]), None)
            if key:
                visible[key] -= 1
            else:
                issues.append(f"{code} {component}: could not match displayed title, status and deadline")
                break
        if sum(visible.values()):
            issues.append(f"{code} {component}: unmatched visible assessment rows")


def configure_read_page(page):
    network = page.context.new_cdp_session(page)
    network.send("Network.enable")
    # The browser's HTTP cache stays on: the LMS scripts, styles and fonts (about 12 MB per page) are then reused
    # instead of downloaded and compiled for every classroom. Data is unaffected: every LMS API response is
    # `Cache-Control: private` without a freshness lifetime, so none is ever served from the cache.
    network.send("Network.setBypassServiceWorker", {"bypass": True})
    # Safety net for that assumption: an LMS API response served from the cache is recorded, never trusted.
    network.cached_api = []
    def watch(event):
        response = event.get("response", {})
        host = urlsplit(response.get("url", "")).hostname or ""
        if response.get("fromDiskCache") and host.endswith("azure-api.net"):
            network.cached_api.append(urlsplit(response["url"]).path)
    network.on("Network.responseReceived", watch)
    page._binus_network = network
    return network


def cache_check(page):
    """Refuse the data and switch the cache off for this page if any LMS API response came from the cache."""
    network = getattr(page, "_binus_network", None)
    cached = getattr(network, "cached_api", None)
    if isinstance(cached, list) and cached:
        cached.clear()
        network.send("Network.setCacheDisabled", {"cacheDisabled": True})
        raise DiscoveryError("An LMS response came from the browser cache, so it was not trusted. The page cache is now off.")


@contextmanager
def verified_page(directory, settings, *, visible=False, telemetry=None):
    with edge(directory, settings, visible=visible) as context:
        page = next((p for p in context.pages if p.url == "about:blank"), None) or context.new_page()
        if telemetry:
            telemetry.attach_page(page)
        configure_read_page(page)
        state = check_page(page, settings, Landmark.load(directory))
        require(state == Session.OBSERVED, f"Discovery stopped: {state.value}.")
        yield page


def save_report(report, destination=ROOT / "data" / "discovery"):
    return write_private_json(destination,"partial.json" if report["issues"] else "latest.json", report)

