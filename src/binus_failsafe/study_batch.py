"""Sequential playback through the verified BINUS classroom and its native viewers."""
from collections import Counter
import ctypes
from datetime import datetime
from itertools import groupby
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import time
import traceback
from urllib.parse import urlsplit
import psutil

from playwright.sync_api import Error as BrowserError

from . import study_session as study
from .discovery import DiscoveryError, WIB, configure_read_page, require, verified_page
from .material_sync import BLOB_HOST, study_availability, study_extension, study_progress
from .materials import EXTENSIONS
from .settings import ROOT, secure_host
from .scheduler import arm, fullscreen, high_load, schedule, state
from .state import BusyError, execution_lock
from .study_jobs import CONFIRM_SECONDS, KEY, control, defer, in_scope, key
from .study_inventory import seconds as catalog_seconds
from .navigation_telemetry import NavigationTelemetry, URL_IN_TEXT, action as telemetry_action, redact_url, safe_error


class Interrupted(Exception):
    pass


class Transient(DiscoveryError):
    """A loading, rendering, navigation or playback problem that another attempt may clear."""


class SeekRestricted(DiscoveryError):
    """The native player does not allow moving to the end, so the video needs the owner's review."""


SEEK_TO_LAST_SECOND = """async v => {
    if (v.readyState < 1) await new Promise(done => {
        const timer = setTimeout(done, 15000);
        v.addEventListener('loadedmetadata', () => { clearTimeout(timer); done(); }, {once: true});
    });
    const end = v.duration;
    if (!Number.isFinite(end) || end < 3) return {ok: false, why: 'BINUS did not report a usable video length.'};
    const reach = v.seekable.length ? v.seekable.end(v.seekable.length - 1) : 0;
    if (reach < end - 1) return {ok: false, why: 'The player does not allow seeking to the end.'};
    const target = end - 1;
    v.currentTime = target;
    await new Promise(done => {
        const timer = setTimeout(done, 5000);
        v.addEventListener('seeked', () => { clearTimeout(timer); done(); }, {once: true});
    });
    await new Promise(done => setTimeout(done, 500));
    return {ok: v.currentTime >= target - 0.75, why: 'BINUS moved the playback position back after seeking.'};
}"""


def page_counter(context):
    """Counts browser pages opened in this context, including the ones that already exist."""
    count = [len(context.pages)]
    context.on("page",lambda _:count.__setitem__(0,count[0]+1))
    return count


def gaming(config):
    return fullscreen() or high_load(config)


class Monitor:
    def __init__(self, db, config):
        self.db, self.config = db, config
        self.next_load_check = 0
        self.pause = time.sleep

    def check(self):
        if control(self.db)["state"]!="Running":
            raise Interrupted
        now = time.monotonic()
        if now >= self.next_load_check:
            self.next_load_check = now + 30
            kind = ""
            if gaming(self.config):
                # Hysteresis: a brief spike must still be present after a short pause before processing stops.
                self.pause(CONFIRM_SECONDS)
                if gaming(self.config):
                    kind = "fullscreen" if fullscreen() else "load"
            if not kind and state(self.db)["enabled"] and schedule(self.db,datetime.now(WIB),self.config)[0]:
                kind = "sync"
            if kind:
                defer(self.db,kind,"Giving the next academic sync priority." if kind=="sync" else None)
                raise Interrupted


def stage(db,item,label,duration=None):
    with db:
        db.execute("UPDATE study_batch SET current_title=?",(item["title"],))
        db.execute("UPDATE study_stage SET course=?,stage=?,started=?,duration=?",
                   (f"{item['course_title']} ({item['course_code']})",label,time.time(),duration))


def batch_stage(page,reason,item=None):
    if item is None:
        return telemetry_action(page,reason)
    fields = item.keys() if hasattr(item,"keys") else ()
    group = NavigationTelemetry.group(
        item["course_code"] if "course_code" in fields else None,
        item["component"] if "component" in fields else None,
        item["number"] if "number" in fields else None)
    return telemetry_action(page,reason,group=group)


def finite_length(value):
    return isinstance(value,(float,int)) and math.isfinite(value) and 0<value<=86400


def viewing_plan(page,item,row):
    """Only translate unambiguous learner instructions from this resource's card/catalog."""
    card = study.material_card(page,item)
    line = card.locator("tr").filter(has=page.get_by_text(item["title"],exact=True))
    text = (line if line.count()==1 else card).inner_text(timeout=5000)
    lines = [s.strip() for s in text.splitlines() if s.strip() and s.strip()!=item["title"]]
    instructions = []
    for field in ("warningWordings","wording"):
        value = row.get(field)
        if isinstance(value,str) and value.strip():
            instructions.extend(value.strip().splitlines())
        elif value:
            return None,"Material instructions need manual interpretation."
    directions = [s.lower().strip(" .") for s in lines if re.search(
        r"minimum|required|must|complete this|watch the|read the|view the|speed|skip|seek|wajib|harus|minimal",s,re.I)
        and s.lower().strip()!="completed"]
    directions.extend(s.lower().strip(" .") for s in instructions)
    directions = list(dict.fromkeys(directions))
    if item["kind"]!="Video":
        if not directions:
            return (0,1,False),""
        if len(directions)==1:
            found = re.fullmatch(r"(?:minimum viewing time\s*:\s*|(?:you must )?(?:read|view) (?:this|the) slide[s]? for at least )"
                                 r"(\d+)\s*(seconds?|minutes?)",directions[0])
            if found:
                amount = int(found[1])*(60 if found[2].startswith("minute") else 1)
                if finite_length(amount):
                    return (amount,1,False),""
            if directions[0] in {"open this slide to complete this material","open the slides to complete this material"}:
                return (0,1,False),""
        return None,"Slide has explicit instructions that need review."
    full = {"watch the entire video","you must watch the entire video","watch the full video to complete this material"}
    rate = 1.0
    other = []
    for line in directions:
        match = re.fullmatch(r"(?:permitted|allowed) playback speed:\s*(1(?:\.25|\.5|\.75)?|2)x",line)
        if match:
            rate = float(match[1])
        else:
            other.append(line)
    if len(other)==1 and other[0] in full:
        # BINUS requires the whole video: natural playback, no seeking.
        return (catalog_seconds(row.get("duration")) or 0,rate,False),""
    if other:
        return None,"Video instructions need manual interpretation: "+"; ".join(other)[:120]
    if not catalog_seconds(row.get("duration")):
        return None,"BINUS lists no length for this video."
    # No requirement is stated: seek to one second before the end, play that second, let BINUS confirm.
    return (catalog_seconds(row.get("duration")),1.0,True),""


def document_frame(article,format):
    for embed in article.child_frames:
        url = urlsplit(embed.url)
        if (format==".pdf" and secure_host(embed.url)=="lms.binus.ac.id"
                and url.path.rstrip("/")=="/public/pdf-viewer"):
            return embed
        if format==".pptx" and url.hostname=="view.officeapps.live.com":
            for frame in embed.child_frames:
                native = urlsplit(frame.url)
                if (native.hostname or "").endswith("-powerpoint.officeapps.live.com") and native.path=="/p/PowerPointFrame.aspx":
                    return frame
    return None


def wait_for_slide_render(page,viewer,target,item,monitor,format=".pptx"):
    deadline = time.monotonic()+35
    article = viewer.main_frame if viewer is not page else target.element_handle(timeout=2000).content_frame()
    temporary(article is not None,"BINUS article frame is unavailable.")
    while time.monotonic()<deadline:
        monitor.check()
        temporary(study.same_classroom(page.url,item) and not viewer.is_closed(),"Slide viewer closed or changed.")
        frame = document_frame(article,format) if study.viewer_matches(article.url,item) else None
        timeout = max(1,min(1500,(deadline-time.monotonic())*1000))
        try:
            if frame is None:
                viewer.wait_for_event("framenavigated",timeout=timeout)
                continue
            frame.wait_for_function("""format => {
                const selector = format === '.pdf' ? '.react-pdf__Page canvas' : 'canvas#scc';
                const canvas = [...document.querySelectorAll(selector)].find(c => c.getClientRects().length &&
                    c.getBoundingClientRect().width > 0 && c.width > 0 && c.height > 0);
                if (!canvas) return false;
                return format !== '.pdf' || canvas.getContext('2d')?.getImageData(0,0,1,1).data[3] === 255;
            }""",arg=format,polling=250,timeout=timeout)
            if study.viewer_matches(article.url,item) and document_frame(article,format)==frame:
                return
        except BrowserError:
            continue
    raise Transient("Native document rendering could not be verified within 35 seconds.")


MAX_RESUMES = 6      # consecutive resume attempts for an unexpected pause before the attempt is failed
RESUME_RESET = 30    # seconds of advancing playback after a resume that restore the budget
WAIT_READY = """(v,ms) => v.readyState>=2 ? true : new Promise(done => {
    const finish = () => { clearTimeout(timer); v.removeEventListener('loadeddata',finish); done(v.readyState>=2); };
    const timer = setTimeout(finish,ms);
    v.addEventListener('loadeddata',finish);
})"""
RESUME_PLAYBACK = """async v => {
    try { await v.play(); return ''; }
    catch (error) {
        if (error.name === 'NotAllowedError' && !v.muted) {
            v.muted = true;
            try { await v.play(); return ''; } catch (second) { return 'blocked'; }
        }
        return error.name === 'NotAllowedError' ? 'blocked' : String(error.name || error);
    }
}"""


def display(page,viewer,item,monitor,seconds,rate=1.0,*,format=".pptx",tail=False):
    separate = viewer is not page
    video = item["kind"]=="Video"
    if separate:
        temporary(study.viewer_matches(viewer.url,item),"Material viewer address changed.")
        target = viewer.locator("video" if video else ('iframe#fred' if format==".pdf" else 'iframe[title="a"]'))
    else:
        frame = 'iframe[title="Video Viewer"]' if video else 'iframe[title="Article Viewer"]'
        selector = ".cd-material-container " + frame
        target = page.locator(selector)
    load_ms = int(max(15000,min(60000,15000+seconds*20)))
    target.wait_for(state="visible",timeout=load_ms)
    temporary(target.count()==1 and study.same_classroom(page.url,item),"Study viewer changed.")
    target.scroll_into_view_if_needed()
    viewer.bring_to_front()
    if not video:
        wait_for_slide_render(page,viewer,target,item,monitor,format)
        if not seconds:
            return
    if video:
        media = target if separate else page.frame_locator(selector).locator("video")
        media.wait_for(state="visible",timeout=load_ms)
        # Conditional readiness: wait for the first decodable frame (bounded), not a fixed delay.
        media.evaluate(WAIT_READY,min(20000,load_ms),timeout=load_ms+5000)
        if rate!=1.0:
            media.evaluate("(v,rate) => { if (!v.controlsList.contains('noplaybackrate')) v.playbackRate=rate; }",rate)
        if tail:
            moved = media.evaluate(SEEK_TO_LAST_SECOND,timeout=30000)
            if not moved["ok"]:
                raise SeekRestricted("Seeking is restricted: "+moved["why"])
        media.evaluate("""v => {
            v.dataset.batchPlay = 'starting';
            v.play().catch(error => {
                if (error.name !== 'NotAllowedError' || v.muted) throw error;
                v.muted = true;
                return v.play();
            }).then(() => v.dataset.batchPlay='playing', () => v.dataset.batchPlay='blocked');
        }""")
    start = last_motion = time.monotonic()
    previous = None
    deadline = start+86400
    projection = None
    extended = False
    resumes,last_resume,next_resume,play_error = 0,0.0,0.0,""
    while True:
        monitor.check()
        now = time.monotonic()
        if (viewer.is_closed() or not study.same_classroom(page.url,item)
                or (separate and not study.viewer_matches(viewer.url,item)) or not target.is_visible()):
            raise Transient("Viewer closed or changed.")
        if video:
            ended,error,blocked,position,length,ready,paused,rate,flag,network,seeking = media.evaluate("""v => [v.ended,
                v.error?.code || 0,v.dataset.batchPlay==='blocked',v.currentTime,
                Number.isFinite(v.duration)?v.duration:null,v.readyState,v.paused,v.playbackRate,
                v.dataset.batchPlay||'',v.networkState,v.seeking]""",timeout=5000)
            if error:
                raise Transient(f"Native video returned media error {error}.")
            if blocked:
                raise DiscoveryError("Native player blocked playback, including muted playback.")
            if ended:
                return
            if position != previous:
                previous,last_motion = position,now
                if now-last_resume>RESUME_RESET:
                    resumes = 0  # sustained playback after a recovery restores the retry budget
            if paused and not ended and not seeking and flag!="starting" and now>=next_resume:
                # Unexpected pause (including a pause at the displayed end): resume, bounded and spaced.
                if resumes>=MAX_RESUMES:
                    raise Transient(f"Native video stayed paused after {resumes} resume attempts at {position:.1f}s of "
                                    f"{length} (readyState {ready}, networkState {network}, last play error "
                                    f"{play_error or 'none'}).")
                resumes += 1
                last_resume = now
                next_resume = now+2*resumes
                play_error = media.evaluate(RESUME_PLAYBACK,timeout=5000) or ""
                if play_error=="blocked":
                    raise DiscoveryError("Native player blocked playback, including muted playback.")
            duration = length if finite_length(length) else seconds
            stall = max(45,min(150,0.15*duration)) if duration else 60
            if duration and projection!=(duration,rate):
                projection = (duration,rate)
                deadline = min(start+86400,now+max(0,duration-position)/max(0.1,rate)+max(120,0.35*duration))
            if now-last_motion>stall:
                raise Transient(f"Playback stalled at {position:.1f}s for {int(now-last_motion)}s "
                                     f"(readyState {ready}, paused {paused}).")
            if now>deadline:
                if duration and not extended and now-last_motion<5 and now<start+86400:
                    deadline = min(start+86400,now+max(30,(duration-position)/max(0.1,rate)+stall))
                    extended = True
                else:
                    raise Transient(f"Video processing budget exceeded at {position:.1f}s of {duration}s.")
        elif now-start>=seconds:
            return
        viewer.wait_for_timeout(3000 if video else 1500)


def blocked(item,progress=None,availability=None):
    """(outcome, reason) when BINUS does not currently allow this resource to be processed, else None.

    progress and availability default to the saved values; the batch passes the live catalog values.
    """
    progress = progress or item["progress"]
    availability = availability or item["availability"]
    if progress in ("Completed","Optional"):
        return progress,""
    if not item["completion_time_eligible"]:
        if item["session_time_status"]=="Future":
            return "Not yet available",""
        return "Unverified","BINUS did not verify the session start time."
    if item["session_availability"]!="Available":
        if item["session_availability"]=="Not yet available":
            return "Not yet available",""
        return "Unverified","BINUS did not verify current session availability."
    if availability!="Available":
        if availability=="Not yet available":
            return "Not yet available",""
        return "Unverified","BINUS did not verify current resource availability."
    return None


def record(db,item,status,failure="",*,interrupted=False):
    outcome = "pending" if interrupted and status!="Completed" else status
    with db:
        db.execute(f"UPDATE study_batch_items SET outcome=?,failure=? WHERE {KEY}=(?,?,?)",
                   (outcome,failure,*key(item)))


def reason(exc):
    if isinstance(exc,DiscoveryError):
        return str(exc)
    if isinstance(exc,BrowserError):
        # Playwright call logs may contain private URLs. Keep the operation and timeout only.
        first = (str(exc).splitlines() or [""])[0]
        timeout = re.search(r"Timeout (\d+)ms exceeded",first)
        operation = re.match(r"[A-Za-z]+\.[A-Za-z_]+",first)
        return (operation[0] if operation else "Browser operation") + (
            f" timed out after {timeout[1]} ms." if timeout else " failed ("+type(exc).__name__+").")
    return type(exc).__name__


def catalog(page,item,db):
    try:
        return study.classroom(page,item,db),""
    except (BrowserError,DiscoveryError,ValueError) as exc:
        return [],reason(exc)


def document_format(row,item):
    if row.get("resourceType")=="Link":
        return None,"External reading link. No verified native BINUS document viewer."
    if row.get("isAssessment") is not False:
        return None,"BINUS did not verify this attachment as a standalone non-assessment activity."
    ext = study_extension(row)
    if item["kind"]=="Slide" and (not ext or ext==".pptx"):
        return ".pptx",""
    if ext==".pdf" and item["kind"] in ("Lecture Notes","Supporting Material") and secure_host(row.get("url") or "")==BLOB_HOST:
        return ext,""
    return None,"No verified BINUS viewer for this document type." if ext else "BINUS did not supply a document URL."


def classify_material(item,row):
    item = dict(item)
    session_visibility = item["session_availability"]
    session_time = item.get("session_time_status","Unknown")
    resource_access = study_availability(row) if row else "Unknown"
    progress = study_progress(row) if row else "Unverified"
    url = row.get("url") if row else None
    direct_file = (isinstance(url,str) and secure_host(url)==BLOB_HOST
                   and study_extension(row) in EXTENSIONS)
    if not direct_file:
        download_capability = "not a supported direct file"
        download_eligibility = "not a supported direct file"
    elif resource_access=="Available":
        download_capability = "supported direct file"
        download_eligibility = "candidate"
    elif resource_access=="Not yet available":
        download_capability = "supported direct file"
        download_eligibility = "resource not open"
    else:
        download_capability = "supported direct file"
        download_eligibility = "resource access unverified"

    if progress in ("Completed","Optional"):
        completion = "not eligible: completed or optional"
    elif session_time=="Future" and (session_visibility!="Available" or resource_access!="Available"):
        completion = "blocked: future resource unavailable"
    elif not item.get("completion_time_eligible"):
        completion = "blocked: session start unverified"
    elif session_visibility!="Available":
        completion = "blocked: session not visible"
    elif resource_access!="Available":
        completion = "blocked: resource access"
    elif progress not in ("Not started","In progress"):
        completion = "blocked: LMS progress unverified"
    elif not row or row.get("isAssessment") is not False:
        completion = "excluded: non-assessment not verified"
    elif item["kind"]=="Video":
        completion = "candidate pending viewer and instruction checks"
    elif document_format(row,item)[0] is not None:
        completion = "candidate pending viewer verification"
    else:
        completion = "unsupported viewer"
    return {
        "session_visibility": session_visibility,
        "session_time_status": session_time,
        "resource_access": resource_access,
        "download_capability": download_capability,
        "download_eligibility": download_eligibility,
        "lms_progress": progress,
        "completion_eligibility": completion,
    }


def session_visibility_counts(db):
    latest = db.execute("SELECT observed_at FROM sync_runs ORDER BY id DESC LIMIT 1").fetchone()
    if not latest:
        return Counter()
    return Counter({row["state"]:row["count"] for row in db.execute("""SELECT
        coalesce(a.state,'Unknown') AS state,count(*) AS count FROM sessions s
        JOIN classes k ON k.id=s.class_id
        LEFT JOIN session_availability a ON (a.class_id,a.session_id)=(s.class_id,s.id)
        WHERE k.last_seen=? AND s.last_seen=? GROUP BY coalesce(a.state,'Unknown')""",
        (latest["observed_at"],latest["observed_at"]))})


MAX_ATTEMPTS = 3
RETRY_DELAYS = (3,8)  # seconds before the second and the third attempt
TRACKED_KINDS = ("Slide","Video")  # BINUS records viewing for these; notes and supporting files need the owner's review


def temporary(ok,message):
    if not ok:
        raise Transient(message)


def is_transient(exc):
    return isinstance(exc,(BrowserError,Transient))


def settle(monitor,seconds):
    """Wait between attempts; Pause, Cancel, load deferral and the academic sync stay in charge."""
    end = time.monotonic()+seconds
    while True:
        monitor.check()
        left = end-time.monotonic()
        if left<=0:
            return
        time.sleep(min(0.5,left))


def usable_page(page,replace=False):
    """The same page, or a freshly opened one when it was closed (or must be replaced after a failed read)."""
    if not replace and not page.is_closed():
        return page
    fresh = page.context.new_page()
    configure_read_page(fresh)
    if replace and not page.is_closed():
        try:
            page.close()
        except BrowserError:
            pass
    return fresh


def tagged(message,attempts):
    return f"{message} ({attempts} of {MAX_ATTEMPTS} attempts)"


def classroom_batch(db,page,items,monitor,*,initial_rows=None):
    """Process one classroom's resources with up to MAX_ATTEMPTS attempts each. Returns the page in use."""
    page = usable_page(page)
    if initial_rows is None:
        with batch_stage(page,"batch load classroom catalog",items[0]):
            rows,problem = catalog(page,items[0],db)
    else:
        rows,problem = initial_rows,""
    todo = list(items)
    for attempt in range(1,MAX_ATTEMPTS+1):
        pending,again = [],[]
        try:
            for item in todo:
                monitor.check()
                page = usable_page(page)
                started = time.monotonic()
                with batch_stage(page,"batch process material",item):
                    prepare_item(db,page,item,rows,problem,monitor,pending,attempt)
                with db:
                    db.execute("INSERT OR REPLACE INTO study_item_times VALUES(?,?,?,?)",(*key(item),time.monotonic()-started))
        finally:
            verified,problem = conclude(db,page,todo,pending,attempt,again)
        if not again:
            break
        settle(monitor,RETRY_DELAYS[attempt-1])
        # The status is read again from BINUS before every retry; a failed read gets a fresh page.
        page = usable_page(page)
        stage(db,again[0],f"Rechecking BINUS status before attempt {attempt+1} of {MAX_ATTEMPTS}")
        with batch_stage(page,"batch recheck before retry",again[0]):
            rows,problem = catalog(page,again[0],db)
        if problem:
            page = usable_page(page,replace=True)
            with batch_stage(page,"batch recheck before retry",again[0]):
                rows,problem = catalog(page,again[0],db)
        todo = again
    return page


def conclude(db,page,todo,pending,attempt,again):
    """Verify the attempted items with BINUS, record final outcomes and list the items to retry in `again`."""
    verified,problem = [],""
    if any(entry[5] for entry in pending):
        last = next(entry[0] for entry in reversed(pending) if entry[5])
        stage(db,last,"Verifying session with BINUS")
        with batch_stage(page,"batch verify classroom progress",last):
            verified,problem = catalog(page,todo[0],db)
    for item,failure,interrupted,review,transient,attempted,seen in pending:
        status = study.progress_of(verified,item) if attempted else seen
        if attempted and status!="Unverified":
            study.save_result(db,item,status)
        message = " | ".join(filter(None,(failure,problem)))
        if status in ("Completed","Optional"):
            record(db,item,status,failure if status=="Completed" else "")
            continue
        if interrupted:
            record(db,item,status,message,interrupted=True)
            continue
        if review:
            record(db,item,"Review",tagged(message,attempt))
            continue
        # Which unsuccessful attempts can another attempt change?
        if failure:
            retry = transient
        elif not attempted:
            retry = False
        elif status=="Unverified":
            retry = bool(problem)
        else:
            retry = item["kind"] in TRACKED_KINDS
        if retry and attempt<MAX_ATTEMPTS:
            again.append(item)
            continue
        if status=="Unverified" and not failure:
            record(db,item,status,tagged(message or "BINUS did not confirm this exact resource.",attempt))
        elif failure:
            record(db,item,status,tagged(message,attempt))
        elif item["kind"]=="Video":
            record(db,item,"Review",tagged(message or f"BINUS still reports {status} after the last second was played. "
                                           "Review required.",attempt))
        else:
            record(db,item,"Review",tagged(message or f"Document rendered. BINUS still reports {status}"
                                           + ("" if item["kind"] in TRACKED_KINDS else
                                              "; completion needs your review (Review & complete)")+".",attempt))
    return verified,problem


def prepare_item(db,page,item,rows,problem,monitor,pending,attempt=1):
    prefix = "" if attempt==1 else f"Attempt {attempt} of {MAX_ATTEMPTS}: "
    stage(db,item,prefix+"Checking current BINUS status")
    with batch_stage(page,"batch check current material status",item):
        row = study.match_item(rows,item)
        status = study_progress(row) if row else "Unverified"
    def cannot_read(message):
        # A failed catalog read is temporary: it is retried after a fresh read, then recorded.
        if problem:
            pending.append((item,message,False,False,True,False,status))
        else:
            record(db,item,status,tagged(message,attempt))
    if row is None:
        cannot_read(problem or "No matching verified progress in the classroom.")
        return
    with batch_stage(page,"batch check resource availability",item):
        availability = study_availability(row)
        study.save_availability(db,item,availability)
    stop = blocked(item,status,availability)
    if stop:
        if stop[0] in ("Optional","Completed"):
            study.save_result(db,item,stop[0])
        record(db,item,*stop)
        return
    format = ".pptx"
    if row and item["kind"]!="Video":
        format,unsupported = document_format(row,item)
        if not format:
            study.save_result(db,item,status)
            record(db,item,"Unsupported",unsupported)
            return
    if status=="Unverified":
        cannot_read(problem or "BINUS did not verify current progress.")
        return
    version = row.get("contentLastModifiedUtc") if item["kind"]!="Video" else None
    if attempt==1 and isinstance(version,str) and version and db.execute(
        f"SELECT 1 FROM study_render_receipts WHERE {KEY}=(?,?,?) AND version=?",(*key(item),version)).fetchone():
        study.save_result(db,item,status)
        record(db,item,"Review",f"Previously rendered this version. BINUS still reports {status}.")
        return
    failure = ""
    interrupted = review = False
    transient = True
    before = set(page.context.pages)
    label = "Reading material instructions"
    attempted = False
    try:
        temporary(study.same_classroom(page.url,item),"Classroom changed before opening material.")
        with batch_stage(page,"batch read material instructions",item):
            plan,restriction = viewing_plan(page,item,row)
        if plan is None:
            study.save_result(db,item,status)
            record(db,item,"Review",restriction)
            return
        label = "Opening the material"
        stage(db,item,prefix+label)
        attempted = True
        with batch_stage(page,"batch open material viewer",item):
            viewer = study.launch_item(page,item,rows)
        require(bool(viewer),"No unique, eligible viewer.")
        seconds,rate,tail = plan
        label = ("Waiting for document render" if item["kind"]!="Video" else
                 "Seeking to the end of the video" if tail else "Playing video · full viewing required")
        stage(db,item,prefix+label,10 if tail else seconds/rate)
        with batch_stage(viewer,"batch render or play material",item):
            display(page,viewer,item,monitor,seconds,rate,format=format,tail=tail)
        if isinstance(version,str) and version:
            with db:
                db.execute("INSERT OR REPLACE INTO study_render_receipts VALUES(?,?,?,?)",(*key(item),version))
    except Interrupted:
        interrupted = True
        raise
    except (BrowserError,DiscoveryError,ValueError,KeyError,TypeError,AttributeError,IndexError) as exc:
        # One resource's failure is recorded and the batch moves on to the next one.
        failure = label+" — "+reason(exc)
        review = isinstance(exc,SeekRestricted)
        transient = is_transient(exc)
    finally:
        if attempted or failure:
            pending.append((item,failure,interrupted,review,transient,attempted,status))
        for child in page.context.pages:
            if child not in before and not child.is_closed():
                try:
                    child.close()
                except BrowserError:
                    pass


def process_room(db,page,room,rows,scope,monitor,*,dry_run=False,summary=None):
    room_key = (room["class_id"],room["session_id"])
    resources = study.queue(db,include_completed=True,include_optional=True,include_unavailable=True,room=room_key)
    if dry_run:
        if summary is None:
            raise ValueError("A Process All dry-run requires an aggregate summary.")
        summary["classrooms"] += 1
        for item in resources:
            monitor.check()
            classification = classify_material(item,study.match_item(rows,item))
            summary["resources"] += 1
            for name in ("session_time_status","resource_access","download_capability","download_eligibility",
                         "lms_progress","completion_eligibility"):
                summary[name][classification[name]] += 1
            if classification["download_eligibility"]=="candidate":
                summary["download_candidates"] += 1
            if classification["completion_eligibility"].startswith("candidate"):
                summary["completion_candidates"] += 1
        return page
    with db:
        db.executemany("""INSERT OR IGNORE INTO study_batch_items(class_id,session_id,resource_id,title,kind)
            VALUES(?,?,?,?,?)""", [(*key(r),r["title"],r["kind"]) for r in resources
                                  if in_scope(r["kind"],scope) and r["progress"] not in ("Completed","Optional")
                                  and r["completion_time_eligible"]
                                  and r["session_availability"]=="Available" and r["availability"]=="Available"])
    saved = {key(r):r for r in db.execute("""SELECT * FROM study_batch_items
        WHERE class_id=? AND session_id=? AND outcome='pending'""",room_key)}
    items = []
    for current in resources:
        existing = saved.pop(key(current),None)
        if existing is None:
            continue
        if (current["kind"],current["title"])!=(existing["kind"],existing["title"]):
            record(db,existing,"Unverified","Resource title or category changed in BINUS.")
        elif blocked(current):
            record(db,existing,*blocked(current))
        else:
            items.append(current)
            with db:
                db.execute(f"DELETE FROM study_inbox WHERE {KEY}=(?,?,?)",key(current))
    for missing in saved.values():
        record(db,missing,"Unverified","Resource is absent from the refreshed classroom.")
    if items:
        return classroom_batch(db,page,items,monitor,initial_rows=rows)
    return page


def dry_run(db,directory,settings):
    """Read fresh classroom catalogs against an in-memory copy; never open a material viewer."""
    from .study_inventory import refresh_rooms

    snapshot = sqlite3.connect(":memory:")
    snapshot.row_factory = sqlite3.Row
    try:
        db.backup(snapshot)
        snapshot.execute("PRAGMA foreign_keys=ON")
        latest = snapshot.execute("SELECT id,material_status FROM sync_runs ORDER BY id DESC LIMIT 1").fetchone()
        require(latest is not None and latest["material_status"]=="complete",
                "A complete read-only sync is required before a Process All dry-run.")
        summary = {
            "classrooms": 0,
            "resources": 0,
            "session_visibility": session_visibility_counts(snapshot),
            "session_time_status": Counter(),
            "resource_access": Counter(),
            "download_capability": Counter(),
            "download_eligibility": Counter(),
            "lms_progress": Counter(),
            "completion_eligibility": Counter(),
            "download_candidates": 0,
            "completion_candidates": 0,
        }
        with snapshot:
            snapshot.execute("UPDATE study_batch SET state='Running' WHERE id=1")
        telemetry = NavigationTelemetry(
            detail=getattr(settings,"navigation_detail",False),task="study-batch-dry-run")
        telemetry.set_run_id(latest["id"])
        monitor = Monitor(snapshot,settings.schedule)
        checked,errors = 0,[]
        pages = [0]
        try:
            monitor.check()
            with verified_page(directory,settings,visible=False,telemetry=telemetry) as page:
                pages = page_counter(page.context)
                def process_loaded(loaded,room,rows):
                    with batch_stage(loaded,"batch process classroom group",room):
                        process_room(snapshot,loaded,room,rows,"all",monitor,
                                     dry_run=True,summary=summary)
                deadline = time.monotonic()+15*60
                def check():
                    if time.monotonic()>=deadline:
                        raise DiscoveryError("Process All dry-run reached its time limit.")
                    monitor.check()
                checked,errors = refresh_rooms(snapshot,lambda _:page,check,process_loaded,telemetry)
        except Interrupted:
            print("Process All dry-run deferred by safety or load checks; no material actions were run.")
            return 2
        finally:
            telemetry.set_diagnostics({
                "dry_run": True,
                "classrooms_checked": checked,
                "catalog_failures": len(errors),
                "resources_classified": summary["resources"],
                "pages_opened": pages[0],
                "viewer_actions": 0,
                "completion_actions": 0,
                "production_database_writes": 0,
            })
            telemetry.finish()

        def counts(values):
            return ", ".join(f"{name}: {count}" for name,count in sorted(values.items())) or "none observed"
        print("Process All dry-run — read-only classroom catalogs")
        print(f"Classrooms: {checked} checked, {len(errors)} failed")
        print(f"Session visibility: {counts(summary['session_visibility'])}")
        print(f"Session timing: {counts(summary['session_time_status'])}")
        print(f"Resource access/release: {counts(summary['resource_access'])}")
        print(f"Download capability: {counts(summary['download_capability'])}")
        print(f"Download candidates (not transferred): {summary['download_candidates']}")
        print(f"LMS progress: {counts(summary['lms_progress'])}")
        print(f"Completion screening: {counts(summary['completion_eligibility'])}")
        print(f"Candidates pending viewer/instruction checks: {summary['completion_candidates']}")
        print("Viewer opens, rendering/playback, completion controls, submissions and production DB writes: 0")
        return 3 if errors else 0
    finally:
        snapshot.close()


def process(db,directory,settings):
    from .study_inventory import refresh_rooms
    monitor = Monitor(db,settings.schedule)
    monitor.check()
    telemetry = NavigationTelemetry(detail=getattr(settings,"navigation_detail",False),task="study-batch")
    latest_run = db.execute("SELECT id FROM sync_runs ORDER BY id DESC LIMIT 1").fetchone()
    if latest_run:
        telemetry.set_run_id(latest_run["id"])
    pages = [0]
    try:
        with verified_page(directory,settings,visible=True,telemetry=telemetry) as page:
            pages = page_counter(page.context)
            scope = db.execute("SELECT scope FROM study_stage").fetchone()[0]
            if scope.startswith("refresh"):
                current = db.execute("""SELECT 1 FROM study_inventory_check WHERE run_id=(SELECT max(id) FROM sync_runs)
                    AND finished BETWEEN ? AND ?""",(time.time()-120,time.time())).fetchone()
                if not current:
                    with db:
                        db.execute("UPDATE study_stage SET stage='Refreshing classroom catalogs',course='',started=NULL,duration=NULL")
                    selection = scope.removeprefix("refresh-") if scope!="refresh" else "all"
                    current = [page]
                    def process_loaded(loaded,room,rows):
                        with batch_stage(loaded,"batch process classroom group",room):
                            current[0] = process_room(db,loaded,room,rows,selection,monitor)
                    _,errors = refresh_rooms(db,lambda _:current[0],monitor.check,process_loaded,telemetry)
                    page = current[0]
                    with db:
                        db.executemany("INSERT INTO study_batch_errors VALUES(?)",[(error,) for error in errors])
                        db.execute("""UPDATE study_batch_items SET outcome='Not yet available',failure=''
                            WHERE outcome='pending' AND EXISTS (SELECT 1 FROM study_resource_availability a
                            WHERE (a.class_id,a.session_id,a.resource_id)=
                            (study_batch_items.class_id,study_batch_items.session_id,study_batch_items.resource_id)
                            AND a.state='Not yet available')""")
                        db.execute("""UPDATE study_batch_items SET outcome='Unverified',failure='Classroom unavailable during refresh.'
                            WHERE outcome='pending'""")
                        db.execute("UPDATE study_batch SET state='Finished',detail='' WHERE state='Running'")
                        db.execute("UPDATE study_stage SET scope='all',stage='',course='',started=NULL,duration=NULL")
                    return
            with batch_stage(page,"batch reconcile pending queue"):
                fresh = {key(r):r for r in study.queue(db,include_completed=True,include_optional=True,
                                                        include_unavailable=True)}
                items = []
                for saved in db.execute("SELECT * FROM study_batch_items WHERE outcome='pending' ORDER BY rowid"):
                    current = fresh.get(key(saved))
                    if current and (current["kind"],current["title"])==(saved["kind"],saved["title"]):
                        if blocked(current):
                            record(db,current,*blocked(current))
                        else:
                            items.append(current)
                    else:
                        record(db,saved,"Unverified","Missing or changed in the latest classroom snapshot.")
            for _,group in groupby(sorted(items,key=lambda r:(r["course_code"],r["class_id"],r["number"] or "",r["session_id"])),
                                   lambda r:key(r)[:2]):
                monitor.check()
                material_group = list(group)
                with batch_stage(page,"batch process classroom group",material_group[0]):
                    page = classroom_batch(db,page,material_group,monitor)
        with db:
            db.execute("UPDATE study_batch SET state='Finished',detail='' WHERE state='Running'")
            db.execute("UPDATE study_stage SET stage='',course='',started=NULL,duration=NULL")
    except Interrupted:
        raise  # A pause, cancel or workload deferral is control flow, not a failure to log.
    except Exception as exc:
        telemetry.log_error(stage="study batch",scope="batch operation",reason="Study batch failed.",error=exc)
        raise
    finally:
        telemetry.set_diagnostics({"pages_opened": pages[0]})
        telemetry.finish()


def worker_failure(db,exc,log_dir=None):
    """Record why the worker stopped: the full sanitized traceback goes to a private log and a short cause to the batch.

    The traceback is the only way to find the failing line because the worker's stdout and stderr are discarded.
    Returns the one-line reason shown on both dashboards."""
    stage = db.execute("SELECT stage,course FROM study_stage WHERE id=1").fetchone()
    control_row = db.execute("SELECT state,current_title FROM study_batch WHERE id=1").fetchone()
    counts = db.execute("SELECT outcome,count(*) FROM study_batch_items GROUP BY outcome").fetchall()
    trace = "".join(traceback.format_exception(type(exc),exc,exc.__traceback__))
    trace = URL_IN_TEXT.sub(lambda match:redact_url(match.group(0)),trace)[-6000:]
    label = (stage["stage"] if stage else "") or "an unknown step"
    try:
        directory = Path(log_dir) if log_dir else ROOT/"logs"
        directory.mkdir(parents=True,exist_ok=True)
        record_ = {"at":datetime.now(WIB).isoformat(),"type":type(exc).__name__,"message":safe_error(exc),
                   "batch_state":control_row["state"] if control_row else "","stage":label,
                   "course":stage["course"] if stage else "","material":control_row["current_title"] if control_row else "",
                   "outcomes":{outcome:number for outcome,number in counts},"traceback":trace}
        with (directory/f"study-worker-{datetime.now(WIB):%Y-%m-%d}.log").open("a",encoding="utf-8",newline="\n") as stream:
            stream.write(json.dumps(record_,ensure_ascii=True,separators=(",",":"))+"\n")
    except OSError:
        pass  # Diagnostics must never hide the original failure.
    return f"Worker stopped — {reason(exc)} while {label.lower()[:60]}"


def run(db,directory,settings,token):
    # Windows venv launchers can delegate to a child with a different PID.
    with db:
        db.execute("BEGIN IMMEDIATE")
        if not db.execute("DELETE FROM study_worker_claim WHERE token=?",(token,)).rowcount:
            return 0
        db.execute("UPDATE study_batch SET pid=?,birth=?",(os.getpid(),psutil.Process().create_time()))
    try:
        with execution_lock(directory):
            with db:
                changed = db.execute("UPDATE study_batch SET state='Running' WHERE state='Queued'").rowcount
            if changed:
                try:
                    process(db,directory,settings)
                finally:
                    if state(db)["enabled"]:
                        arm(db,datetime.now(WIB),settings.schedule)
    except BusyError:
        with db:
            db.execute("""UPDATE study_batch SET state='Deferred',detail='Waiting for the academic browser.'
                       WHERE state='Queued'""")
    except Interrupted:
        pass
    except Exception as exc:
        with db:
            summary = worker_failure(db,exc)
            db.execute("INSERT INTO study_batch_errors VALUES(?)",(summary,))
            # Confirmed items stay recorded; Resume rechecks only what is still pending.
            db.execute("""UPDATE study_batch SET state='Paused',detail='Worker stopped. Check sign-in, then Resume.'
                WHERE state IN ('Queued','Running')""")
        raise
    finally:
        with db:
            db.execute("UPDATE study_batch SET pid=NULL,birth=NULL,current_title='' WHERE pid=?",(os.getpid(),))
    return 0




