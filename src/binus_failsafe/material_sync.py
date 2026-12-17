"""Collect files the student's classroom and instruction views make available."""

from collections import Counter
from datetime import datetime
import json
from pathlib import PurePosixPath
import re
import time
from urllib.parse import urlsplit, unquote

from playwright.sync_api import Error as BrowserError

from .database import database, store_snapshot
from .priority import deadline_candidate
from .discovery import (ASSESS, COURSE, LMS, WIB, DiscoveryError, Reader, assignment_link, cache_check, configure_read_page,
                        date_value, require, save_report, verified_page)
from .materials import BLOB_HOST, EXTENSIONS, Material, MaterialError
from .navigation_telemetry import NavigationTelemetry, action, goto, reload
from .settings import secure_host


def study_kind(row, sid):
    kind = row.get("tabName")
    resource_type = row.get("resourceType")
    if not isinstance(kind,str) or not isinstance(resource_type,str) or not 0<len(kind.strip())<=80:
        return None
    if (row.get("classSessionId")!=sid or row.get("isAssessment") is True
            or any(row.get(field) for field in ("assessmentType","isReport","assessmentId","assignmentId"))):
        return None
    visible_attachment = (kind=="Additional Resource" and row.get("isAssessment") is None
                          and row.get("isOpen") is True and row.get("resourceStatus") in (None,"publish"))
    if not visible_attachment and row.get("isAssessment") is not False:
        return None
    if (kind,resource_type) in {("Slide","Document"),("Video","Video")}:
        return kind
    # Discover labels from the student catalog. Only standalone documents from
    # the verified material store can introduce a new category.
    if re.search(r"assessment|assign|forum|discussion|quiz|exam|form|survey|project|submission",kind,re.I):
        return None
    if optional_study_resource(row):
        return kind
    url = row.get("url")
    if (resource_type=="Pdf" and not url) or (
            resource_type=="Link" and study_extension(row)==".pdf" and secure_host(url)):
        return kind
    if resource_type not in ("Document","Pdf"):
        return None
    if not isinstance(url,str) or secure_host(url)!=BLOB_HOST:
        return None
    if study_extension(row) in {".ppt",".pptx",".pdf",".doc",".docx"}:
        return kind
    return None


def study_extension(row):
    url = row.get("url")
    return PurePosixPath(unquote(urlsplit(url).path)).suffix.lower() if isinstance(url,str) else ""


def study_progress(row):
    if optional_study_resource(row):
        return "Optional"
    code = row.get("progressStatus")
    return {0:"Not started",1:"In progress",2:"Completed"}.get(code,"Unverified") if type(code) is int else "Unverified"


def study_availability(row):
    if (row.get("isOpen") is True and row.get("resourceStatus")=="publish") or (
            row.get("tabName")=="Additional Resource" and row.get("isAssessment") is None
            and row.get("isOpen") is True and row.get("resourceStatus") is None):
        return "Available"
    if row.get("isOpen") is False and row.get("resourceStatus")=="publish":
        return "Not yet available"
    return "Unknown"


def optional_study_resource(row):
    kind = row.get("tabName")
    resource_type = row.get("resourceType")
    if kind not in ("Additional Resource","Supporting Material") or resource_type not in (
            "Document","Pdf","Link","Virtual Class"):
        return False
    if row.get("isRequired") is True or row.get("isOptional") is False:
        return False
    title = row.get("name")
    return (row.get("isOptional") is True or row.get("isRequired") is False or resource_type=="Virtual Class"
            or (isinstance(title,str) and re.fullmatch(
                r"(?:zoom ai summary|zoom recording)(?:\s*[-–:]\s*.+)?",title.strip(),re.I) is not None))


def save_recording_links(db,class_id,sid,rows):
    links = []
    for row in rows:
        kind = study_kind(row,sid)
        url = row.get("url")
        if not kind or not optional_study_resource(row) or row.get("resourceType") not in ("Link","Virtual Class"):
            continue
        host = secure_host(url) if isinstance(url,str) else ""
        if isinstance(row.get("id"),str) and (host=="zoom.us" or host.endswith(".zoom.us") or host=="binusianorg.sharepoint.com"):
            links.append((class_id,sid,row["id"],urlsplit(url)._replace(query="",fragment="").geturl()))
    db.execute("DELETE FROM study_recordings WHERE class_id=? AND session_id=?",(class_id,sid))
    db.executemany("INSERT OR REPLACE INTO study_recordings VALUES(?,?,?,?)",links)


def configure_catalog_page(page):
    # Catalog reads do not need streamed previews. Real viewers use an unrestricted tab.
    blocked = ["https://*.streaming.mediakind.com/*"]
    for extension in ("pdf", "pptx", "docx", "xlsx", "mp4", "webm"):
        url = f"https://{BLOB_HOST}/*.{extension}"
        blocked.extend((url,url+"?*"))
    configure_read_page(page).send("Network.setBlockedURLs", {"urls":blocked})


class Collector:
    def __init__(self, page, db, run, settings, telemetry=None):
        self.page = page
        self.db = db
        self.run = run
        self.seconds = settings.navigation_seconds
        self.results = {}
        self.skipped = Counter()
        self.errors = self.sessions = 0
        self.deadline = time.monotonic() + 15 * 60
        self.telemetry = telemetry
        self.session_states = {}
        self.resource_availability = Counter()
        self.resource_flags = Counter()
        self.resource_progress_codes = Counter()
        self.catalog_resource_rows = 0
        self.material_records = 0

    def attach(self, page):
        page.on("response", self.observe)
        if self.telemetry:
            self.telemetry.attach_page(page)
        # Filter previews in the browser's network service.
        configure_catalog_page(page)

    def recycle_page(self):
        previous = self.page
        self.page = previous.context.new_page()
        previous.close()
        self.results.clear()
        self.attach(self.page)

    def observe(self, response):
        if response.request.method != "GET" or secure_host(response.url) != COURSE:
            return
        match = re.fullmatch(r"/func-bm7-course-prod/ClassSession/Session/([^/]+)/(Resource/Student|AdditionalResources)",
                             urlsplit(response.url).path)
        if match:
            self.results[match.groups()] = response

    def response(self, session, kind, seconds=None):
        remaining = min(seconds or self.seconds,self.deadline-time.monotonic())
        if remaining<=0:
            raise MaterialError("Material sync time limit reached.")
        value = self.results.get((session,kind))
        if value is None:
            from .study_session import listing
            try:
                value = self.page.wait_for_event("response",predicate=lambda r:listing(r,session,kind),
                                                 timeout=remaining*1000)
            except BrowserError as exc:
                raise MaterialError(f"Timed out reading {kind} listing.") from exc
        if not value.ok or value.from_service_worker:
            raise MaterialError("Classroom listing unavailable.")
        return value.json()

    def error(self, scope, reason, error=None):
        if self.telemetry:
            self.telemetry.log_error(stage="material synchronization", scope=scope, reason=reason,
                                     error=error, context={"run_id": self.run})
        with self.db:
            self.db.execute("INSERT INTO material_errors VALUES(?,?,?)", (self.run, scope, reason))
        self.errors += 1
        print(f"  {scope}: {reason}", flush=True)

    def set_session_availability(self, session, state):
        self.session_states[(self.current_class_id, session["id"])] = state
        with self.db:
            self.db.execute("""UPDATE session_availability SET state=?,observed_at=?
                WHERE class_id=? AND session_id=?""",
                (state,datetime.now(WIB).isoformat(),self.current_class_id,session["id"]))
            if state!="Available":
                self.db.execute("DELETE FROM study_inbox WHERE class_id=? AND session_id=?",
                                (self.current_class_id,session["id"]))

    def record(self, item):
        """Store metadata for a material or attachment. Nothing is downloaded.

        The signed query string is dropped so no temporary credential is kept.
        """
        if secure_host(item.url) != BLOB_HOST:
            self.skipped["attachment from an unrecognized origin"] += 1
            return
        source = urlsplit(item.url)._replace(query="", fragment="").geturl()
        with self.db:
            self.db.execute("""INSERT INTO materials(class_id,session_id,lms_id,assignment_pk,title,
                category,source_url,last_seen) VALUES(?,?,?,?,?,?,?,strftime('%Y-%m-%dT%H:%M:%fZ','now'))
                ON CONFLICT(class_id,session_id,lms_id) DO UPDATE SET assignment_pk=excluded.assignment_pk,
                title=excluded.title,category=excluded.category,source_url=excluded.source_url,
                last_seen=excluded.last_seen""",
                (item.class_id, item.session_id, item.lms_id, item.assignment_pk, item.title,
                 item.category, source))
        self.material_records += 1

    def resources(self, rows, c, session):
        if not isinstance(rows, list):
            raise MaterialError("Unexpected resource list.")
        for row in rows:
            if not isinstance(row, dict) or "url" not in row or "resourceType" not in row:
                raise MaterialError("Unrecognized resource metadata.")
            if row.get("classSessionId") != session["id"]:
                raise MaterialError("Resource session mismatch.")
            availability = study_availability(row)
            self.catalog_resource_rows += 1
            self.resource_availability[availability] += 1
            progress = row.get("progressStatus")
            self.resource_progress_codes[str(progress) if type(progress) is int and progress in (0,1,2) else "other"] += 1
            open_state = "true" if row.get("isOpen") is True else "false" if row.get("isOpen") is False else "other"
            status = "publish" if row.get("resourceStatus") == "publish" else (
                "closed" if row.get("resourceStatus") == "closed" else "other")
            self.resource_flags[f"open={open_state},status={status}"] += 1
            if availability!="Available":
                self.skipped["not yet available" if availability=="Not yet available" else "unpublished or locked"] += 1
                continue
            url = row.get("url") or ""
            ext = PurePosixPath(unquote(urlsplit(url).path)).suffix.lower()
            if secure_host(url) != BLOB_HOST:
                self.skipped["activities, streams and external links"] += 1
                continue
            if ext not in EXTENSIONS:
                self.skipped["unsupported storage file " + (ext[:12] or "(no extension)")] += 1
                continue
            category = {"Lecture Notes": "lecture_notes", "Slide": "presentations"}.get(row.get("tabName"), "references")
            item = Material(c["class_id"], session["id"], row["id"], row["name"], category, url,
                            row.get("contentLength") or None, catalog_modified=row.get("contentLastModifiedUtc"))
            self.record(item)

    def classroom(self, c):
        self.current_class_id = c["class_id"]
        self.current_course_code, self.current_component = c["course_code"], c["component"]
        self.results.clear()
        group = self.telemetry.group(c["course_code"], c["component"]) if self.telemetry else {}
        goto(self.page, c["url"], "open assessment component for classroom", group=group,
             wait_until="domcontentloaded")
        self.page.locator("table tbody tr").first.or_(
            self.page.get_by_text("Assessment is Not Available", exact=True)).first.wait_for()
        with action(self.page, "open session tab", telemetry=self.telemetry, group=group):
            self.page.get_by_text("Session", exact=True).first.click()
            self.page.wait_for_url(re.compile(r"/lms/course/" + re.escape(c["class_id"]) + r"/session/"))
        offered = self.offered_sessions()
        current = urlsplit(self.page.url)
        require(secure_host(self.page.url) == LMS and re.fullmatch(
                "/lms/course/" + re.escape(c["class_id"]) + r"/session/[\w-]+/?", current.path),
                "Unexpected student classroom route.")
        prefix = current.path.rstrip("/").rsplit("/", 1)[0]
        sessions = sorted(c["sessions"],key=lambda row:row["id"]!=current.path.rstrip("/").rsplit("/",1)[-1])
        for session in sessions:
            if time.monotonic() >= self.deadline:
                raise MaterialError("Material sync time limit reached.")
            try:
                if str(session["number"]) not in offered:
                    self.set_session_availability(session,"Not yet available")
                    self.skipped["not yet available sessions"] += 1
                    continue
                self.set_session_availability(session,"Available")
                group = (self.telemetry.group(c["course_code"], c["component"], session["number"])
                         if self.telemetry else {})
                # The student roster supplies the ID, the visible tab confirms availability,
                # and the opened classroom supplies the verified path prefix.
                if not re.fullmatch(r"[0-9a-fA-F-]{36}", session["id"]):
                    raise MaterialError("Unrecognized session identity.")
                target = current._replace(path=prefix + "/" + session["id"], query="", fragment="").geturl()
                opened = urlsplit(self.page.url)._replace(query="",fragment="").geturl()==target
                if not opened:
                    self.results.clear()
                    goto(self.page, target, "open session catalog", group=group,
                         wait_until="domcontentloaded")
                require(secure_host(self.page.url)==LMS and urlsplit(self.page.url).path.rstrip("/")==urlsplit(target).path,
                        "Classroom session navigation changed.")
                with action(self.page, "read session resource catalogs", telemetry=self.telemetry, group=group):
                    self.session(c, session, allow_missing_reload=opened)
            except MaterialError as exc:
                self.set_session_availability(session,"Unavailable")
                self.error(f"{c['course_code']} session {session['number']}", str(exc), exc)
            except (BrowserError,DiscoveryError) as exc:
                self.set_session_availability(session,"Unavailable")
                self.error(f"{c['course_code']} session {session['number']}",
                           "Session control or listing unavailable.", exc)

    def offered_sessions(self):
        enabled = ':not(.disabled):not([aria-disabled="true"]):visible'
        tabs = self.page.locator('[id^="tab-link-"]' + enabled)
        tabs.first.wait_for()
        labels = tabs.all_inner_texts()
        more = self.page.get_by_text(re.compile(r"^\d+ more$", re.I))
        if more.count():
            more.click()
            overflow = self.page.locator(".tab-menu-link" + enabled)
            overflow.first.wait_for()
            labels.extend(overflow.all_inner_texts())
        return {label.split()[1] for label in labels if re.fullmatch(r"Session\s+\d+", label.strip())}

    def session(self, c, session, *, allow_missing_reload=False):
        sid, number = session["id"], session["number"]
        try:
            main = self.response(sid, "Resource/Student")
            extras = self.response(sid, "AdditionalResources")
            needs_reload = False
        except MaterialError:
            if not allow_missing_reload:
                raise
            needs_reload = True
        if needs_reload:
            # A cached classroom view may omit a network read. Reload the same view once.
            self.results.pop((sid, "Resource/Student"), None)
            self.results.pop((sid, "AdditionalResources"), None)
            group = (self.telemetry.group(self.current_course_code, self.current_component, number)
                     if self.telemetry else {})
            reload(self.page, "retry missing or expired session catalog", group=group,
                   wait_until="domcontentloaded")
            main = self.response(sid, "Resource/Student")
            extras = self.response(sid, "AdditionalResources")
        try:
            cache_check(self.page)
        except DiscoveryError as exc:
            raise MaterialError(str(exc)) from exc
        if (main["courseCode"] != c["course_code"] or str(main["sessionNumber"]) != str(number)
                or main["ssrComponent"] != c["component"]):
            raise MaterialError("Classroom session identity mismatch.")
        from .study_session import record_session_schedule
        record_session_schedule(self.db,c["class_id"],sid,self.page)
        self.resources(main["resources"], c, session)
        self.resources(extras, c, session)
        self.save_study_resources(c["class_id"], sid, main["resources"] + extras)
        self.sessions += 1

    def save_study_resources(self, class_id, sid, rows):
        page = urlsplit(self.page.url)
        if secure_host(self.page.url) != LMS or page.path.rstrip("/") != f"/lms/course/{class_id}/session/{sid}":
            raise MaterialError("Could not verify the classroom address.")
        url = page._replace(query="",fragment="").geturl()
        activities = {}
        availability = {}
        for row in rows:
            kind = study_kind(row,sid)
            if not kind:
                continue
            key, title = row.get("id"), row.get("name")
            if not isinstance(key,str) or not key or not isinstance(title,str) or not title.strip():
                continue
            progress = study_progress(row)
            due = date_value(row.get("dueDate"))
            activities[key] = (class_id,sid,key,kind,title,progress,due.isoformat() if due else None)
            availability[(class_id,sid,key)] = study_availability(row)
        # Replace only the session whose two catalog reads succeeded. Failed reads
        # retain their earlier evidence and are marked stale by the dashboard.
        with self.db:
            self.db.execute("""INSERT INTO classroom_views VALUES(?,?,?,?) ON CONFLICT(class_id,session_id)
                DO UPDATE SET run_id=excluded.run_id,url=excluded.url""",(class_id,sid,self.run,url))
            from .study_jobs import note_discoveries
            note_discoveries(self.db,activities.values(),availability)
            self.db.execute("DELETE FROM study_resources WHERE class_id=? AND session_id=?",(class_id,sid))
            self.db.executemany("INSERT INTO study_resources VALUES(?,?,?,?,?,?,?)",activities.values())
            observed_at = datetime.now(WIB).isoformat()
            self.db.executemany("INSERT INTO study_resource_availability VALUES(?,?,?,?,?)",
                [(*key,state,observed_at) for key,state in availability.items()])
            save_recording_links(self.db,class_id,sid,rows)
            from .study_inventory import seconds
            self.db.executemany("INSERT OR REPLACE INTO study_lengths VALUES(?,?,?,?)",
                [(class_id,sid,r["id"],seconds(r.get("duration"))) for r in rows if r.get("id") in activities])
            self.db.execute("""DELETE FROM study_inbox WHERE class_id=? AND session_id=? AND NOT EXISTS
                (SELECT 1 FROM study_resources r WHERE (r.class_id,r.session_id,r.resource_id)=
                 (study_inbox.class_id,study_inbox.session_id,study_inbox.resource_id) AND r.progress NOT IN ('Completed','Optional')
                 AND coalesce((SELECT a.state FROM study_resource_availability a WHERE
                 (a.class_id,a.session_id,a.resource_id)=(r.class_id,r.session_id,r.resource_id)),'Unknown')='Available')""",
                (class_id,sid))

    def attachments(self, a, c):
        is_coursework = any(word in a["category"].lower() for word in ("assignment", "project"))
        if a["restricted"] is not False or a["mode"] not in ("individual", "group") or not is_coursework:
            self.skipped["restricted or unsupported assessment"] += 1
            return
        group = (self.telemetry.group(c["course_code"], c["component"], a.get("session_number"))
                 if self.telemetry else {})
        goto(self.page, a["assessment_list_url"], "open coursework instruction list", group=group,
             wait_until="domcontentloaded")
        label = self.page.locator(f'[id="download-offline-assessment-{a["content_id"]}{a["class_id"]}"]')
        label.first.wait_for()
        if "pointer" not in (label.first.get_attribute("class") or "").split():
            self.skipped["instruction view unavailable"] += 1
            return
        def detail_response(r):
            return (r.request.method == "GET" and secure_host(r.url) == ASSESS and
                    urlsplit(r.url).path.startswith("/func-bm7-assessment-prod/Assessment/ClassId/" + a["class_id"] + "/"))
        with self.page.expect_response(detail_response) as observed:
            label.first.click()
        detail = observed.value
        require(detail.ok and not detail.from_service_worker, "Instruction view unavailable.")
        record = detail.json()
        require(record["assessmentId"] == a["id"] and record["classSessionId"] == a["session_id"],
                "Instruction view identity mismatch.")
        if record["isExam"]:
            self.skipped["exam"] += 1
            return
        button = self.page.get_by_text(re.compile(r"^view instruction$", re.I))
        self.page.get_by_text("Scoring Method", exact=True).first.wait_for()
        if not button.count() or not button.first.is_enabled():
            self.skipped["instruction view unavailable"] += 1
            return
        button.first.click()
        instruction = record["instructions"]
        pk = self.db.execute("SELECT pk FROM assignments WHERE class_id=? AND session_key=? AND lms_id=?",
                             (a["class_id"], a["session_id"] or "", a["id"])).fetchone()[0]
        attached = []
        for f in instruction["attachment"] or []:
            self.page.locator(".attachment .document").filter(has_text=f["name"]).first.wait_for()
            item = Material(a["class_id"], a["session_id"], "attachment:" + a["id"] + ":" + f["id"],
                            f["name"], "assignments", f["url"], assignment_pk=pk)
            self.record(item)
            saved = self.db.execute("SELECT pk FROM materials WHERE assignment_pk=? AND lms_id=?",
                                    (pk, item.lms_id)).fetchone()
            if saved:
                attached.append(saved["pk"])
        with self.db:
            self.db.execute("UPDATE assignments SET instructions=? WHERE pk=?", (instruction.get("instructionDescription"), pk))
            if record["isExam"] is False:
                self.db.execute("INSERT OR REPLACE INTO ai_briefs VALUES(?,?,?)", (pk,self.run,json.dumps(attached)))
                direct = assignment_link(self.page.url, a)
                if direct:
                    self.db.execute("INSERT OR REPLACE INTO assignment_views VALUES(?,?,?)", (pk, self.run, direct))

    def collect(self, report):
        classes = {c["class_id"]: c for c in report["classes"]}
        requested = set(tuple(r) for r in self.db.execute("""SELECT a.class_id,a.lms_id,a.session_key FROM assignments a
            JOIN telegram_reviews r ON r.assignment_pk=a.pk JOIN submission_files f ON f.review_id=r.id
            WHERE r.state IN ('pending','approved')"""))
        self.attach(self.page)
        for index,c in enumerate(classes.values()):
            self.current_course_code, self.current_component = c["course_code"], c["component"]
            print(f"Checking {c['course_code']} {c['component']} session materials", flush=True)
            try:
                if index and index%4==0:
                    self.recycle_page()
                self.classroom(c)
            except (MaterialError, DiscoveryError) as exc:
                self.error(c["course_code"] + " " + c["component"], str(exc), exc)
            except (BrowserError, KeyError, ValueError, TypeError) as exc:
                # A page-operation timeout is reported as such; the generic text hid the real cause.
                reason = ("The classroom page did not respond in time." if isinstance(exc, TimeoutError) or
                          type(exc).__name__ == "TimeoutError" else "Classroom navigation or schema mismatch.")
                self.error(c["course_code"] + " " + c["component"], reason, exc)
        self.recycle_page()
        for a in sorted(report["obligations"],key=lambda row:(row["class_id"],row["session_id"] or "")):
            if (not a.get("has_instruction_files") and not deadline_candidate(a, datetime.now(WIB))
                    and (a["class_id"], a["id"], a["session_id"] or "") not in requested):
                continue
            if time.monotonic() >= self.deadline:
                self.error("instructions", "Material sync time limit reached.")
                break
            c = classes[a["class_id"]]
            try:
                self.attachments(a, c)
            except (DiscoveryError, MaterialError) as exc:
                self.error(c["course_code"], str(exc), exc)
            except (BrowserError, KeyError, ValueError, TypeError) as exc:
                self.error(c["course_code"], "Instruction navigation or schema mismatch.", exc)
        with self.db:
            self.db.execute("UPDATE sync_runs SET material_status=?,checked_sessions=?,material_errors=? WHERE id=?",
                            ("partial" if self.errors else "complete", self.sessions, self.errors, self.run))
            if not self.errors and self.sessions:
                self.db.execute("INSERT OR REPLACE INTO study_inventory_check VALUES(1,?,?)",(self.run,time.time()))


def sync(directory, settings, *, read_only=False):
    telemetry = NavigationTelemetry(detail=settings.navigation_detail, task="academic-sync")
    try:
        with verified_page(directory, settings, telemetry=telemetry) as page:
            reader = Reader(page, settings.navigation_seconds)
            try:
                with action(page, "read-only assessment discovery", telemetry=telemetry):
                    report = reader.read()
            finally:
                page.remove_listener("response",reader.observe)
                reader.responses.clear()
            path = save_report(report)
            print(f"{len(report['classes'])} class components | {len(report['obligations'])} assessment records | {path}", flush=True)
            if report["issues"]:
                for issue in dict.fromkeys(report["issues"]):
                    print(issue)
                return 3
            with database() as db:
                run = store_snapshot(db, report)
                telemetry.set_run_id(run)
                collector = Collector(page, db, run, settings, telemetry)
                with action(page, "classroom and material synchronization", telemetry=telemetry):
                    collector.collect(report)
                print(f"SQLite run {run}: {collector.sessions} sessions checked, "
                      f"{collector.material_records} material records, {collector.errors} material errors.")
                print("Excluded by type or availability:", dict(collector.skipped))
                telemetry.set_diagnostics({
                    "session_availability": dict(Counter(collector.session_states.values())),
                    "resource_availability": dict(collector.resource_availability),
                    "resource_open_status": dict(collector.resource_flags),
                    "resource_progress_codes": dict(collector.resource_progress_codes),
                    "catalog_resource_rows": collector.catalog_resource_rows,
                    "material_records": collector.material_records,
                    "sessions_checked": collector.sessions,
                })
                return 3 if collector.errors else 0
    except Exception as exc:
        telemetry.log_error(stage="academic sync", scope="sync operation", reason="Synchronization failed.",
                            error=exc)
        raise
    finally:
        telemetry.finish()
