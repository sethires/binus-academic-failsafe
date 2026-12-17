"""Read-only views for the laptop dashboard. Evidence times use the academic timezone."""
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from html.parser import HTMLParser
from pathlib import Path

from .discovery import date_value, detail_identity, session_time_status, WIB
from .priority import INCOMPLETE, RESOLVED, class_events, covered_attendance, is_covered_attendance, priority
from .settings import PORTALS, Schedule, load_settings, secure_host

COLUMNS = {
    "Upcoming": ("Due (Jakarta)", "Item", "Type", "Course", "BINUS status", "Opens"),
    "Study Materials": ("Resource", "Type", "Course", "Session", "BINUS status", "Processing"),
    "Overdue & missed": ("Deadline", "Item", "Type", "Course", "Evidence", "Opens"),
    "All assignments": ("Deadline", "Item", "Type", "Course", "BINUS status", "Opens"),
    "Courses": ("Course", "Title", "Component", "Assignments"),
    "Sync history": ("Started", "Result", "Materials", "Sessions", "Problems"),
}



class PlainText(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []

    def handle_data(self, data):
        self.parts.append(data)


def plain(html):
    parser = PlainText()
    parser.feed(html or "")
    return " ".join(" ".join(parser.parts).split())


OPENS = {"Open assignment": "Assignment page", "Open classroom": "Classroom (no direct link)",
         "Open class list": "Class list (no direct link)"}


def item_type(category, title=""):
    """Plain label for what the LMS item asks of the student."""
    words = f"{category} {title}".casefold()
    for needle, label in (("forum", "Forum"), ("quiz", "Quiz"), ("exam", "Exam"), ("attendance", "Attendance"),
                          ("project", "Project"), ("assignment", "Assignment")):
        if needle in words:
            return label
    return "Task"


def when_label(due, now):
    """Deadline in Jakarta time with a relative hint, e.g. '13 Dec, 23:59 · in 5 d'."""
    stamp = date_value(due)
    if not stamp:
        return "No deadline"
    local = stamp.astimezone(WIB)
    seconds = int((local - now.astimezone(WIB)).total_seconds())
    span = abs(seconds)
    if span < 3600:
        rel = f"{max(1, span // 60)} min"
    elif span < 48 * 3600:
        rel = f"{span // 3600} h"
    elif span < 7 * 86400:
        rel = f"{span // 86400} d {span % 86400 // 3600} h"
    else:
        rel = f"{span // 86400} d"
    hint = f"{rel} overdue" if seconds < 0 else f"in {rel}"
    return f"{local:%d %b, %H:%M} · {hint}"


def class_when(event, now):
    """'11 Dec, 17:20–19:00 · in 3 d', or 'Now, until 19:00' while it runs."""
    if event["start"] <= now:
        return f"Now · until {event['end']:%H:%M}"
    base = when_label(event["start"].isoformat(), now)
    stamp, _, hint = base.partition(" · ")
    return f"{stamp}–{event['end']:%H:%M} · {hint}"


def urgency(row, now, schedule):
    """overdue / urgent (within 24 h) / soon (within 72 h) / '' for the dashboard colour bands."""
    tier = priority(row, now, schedule)
    return ("overdue" if tier == "expired" else "urgent" if tier in ("critical", "emergency", "high")
            else "soon" if tier == "approaching" else "")


def timestamp(value):
    stamp = date_value(value)
    return stamp.strftime("%d %b %Y, %H:%M WIB") if stamp else "Unavailable"


@dataclass(frozen=True)
class Entry:
    key: str
    values: tuple
    detail: str
    url: str = ""
    assignment: int | None = None
    title: str = ""
    course: str = ""
    destination: str = ""
    study_complete: bool = False
    list_url: str = ""
    study_optional: bool = False
    recording_url: str = ""
    study_available: bool = True
    study_session_available: bool = True
    study_unavailable: bool = False
    study_unverified: bool = False
    study_time_eligible: bool = True
    tier: str = ""
    link: str = ""
    course_label: str = ""
    at: str = ""


def portal_url(*choices):
    return next((url for url in choices if url and secure_host(url) in PORTALS), "")


CALENDAR_SHORT = {"none": "Not on Calendar", "scheduled": "Calendar reminder", "alarm_pending": "Alarm trigger, phone check pending",
                  "alarm_trigger": "Alarm trigger, phone check pending", "failed": "Scheduling failed", "needs_update": "Needs update"}


def calendar_ready(db):
    return bool(db.execute("SELECT 1 FROM sqlite_master WHERE name='calendar_items'").fetchone())


def calendar_states(db, events, now):
    """{class item key: indicator state}; empty when the Calendar tables do not exist yet."""
    if not calendar_ready(db):
        return {}
    from . import calendar_sync
    return calendar_sync.indicators(db, events, now)


def calendar_cell(db, now):
    """Status card for Google Calendar scheduling: (title, level, headline, detail)."""
    if not calendar_ready(db):
        return ("Calendar", "warn", "Not set up", "Add to Calendar links still work. Setting it up is optional.")
    from . import calendar_sync
    line, detail = calendar_sync.status_text(db, now.timestamp())
    status = calendar_sync.account(db)["status"]
    level = "ok" if status == "ok" and "expires soon" not in line else "warn" if status in ("not_configured", "needs_authorization", "transient") or "expires soon" in line else "bad"
    failed = db.execute("SELECT count(*) FROM calendar_items WHERE state IN ('failed','missing')").fetchone()[0]
    busy = db.execute("SELECT count(*) FROM calendar_jobs WHERE state IN ('pending','running')").fetchone()[0]
    headline = line.replace("Google Calendar ", "", 1)
    headline = headline[:1].upper() + headline[1:]
    if status == "ok" and busy:
        headline = "Scheduling…"
    elif status == "ok" and failed:
        level, headline = "warn", f"{failed} class{'es' if failed != 1 else ''} need attention"
    return ("Calendar", level, headline, detail)


def calendar_token(db):
    """Cheap fingerprint of everything the desktop shows about Calendar scheduling."""
    if not calendar_ready(db):
        return None
    return (db.execute("SELECT status,detail,last_ok FROM calendar_account WHERE id=1").fetchone()[:],
            db.execute("SELECT count(*),coalesce(max(updated),0),coalesce(sum(length(state)+length(alarm_state)),0) FROM calendar_items").fetchone()[:],
            db.execute("SELECT count(*),coalesce(max(id),0) FROM calendar_jobs WHERE state IN ('pending','running')").fetchone()[:],
            db.execute("SELECT group_concat(value) FROM calendar_prefs").fetchone()[0])


def records(db, now=None, bands=None):
    now = now or datetime.now(WIB)
    if bands is None:
        try:
            bands = load_settings().schedule
        except (OSError, ValueError):
            bands = Schedule()
    courses = {r[0]: r[1] for r in db.execute("SELECT code,title FROM courses")}
    events = class_events(db, now)
    covered = covered_attendance(events)
    marks = calendar_states(db, events, now)
    groups = {name: [] for name in COLUMNS}
    latest = db.execute("SELECT id,observed_at FROM sync_runs ORDER BY id DESC LIMIT 1").fetchone()
    stamp = latest["observed_at"] if latest else ""
    classrooms = {}
    study_checks = {}
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='study_checks'").fetchone():
        study_checks = {(r[0],r[1],r[2]):r[3] for r in db.execute(
            "SELECT class_id,session_id,resource_id,checked_at FROM study_checks")}
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='study_resources'").fetchone():
        recordings = {}
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='study_recordings'").fetchone():
            recordings = {tuple(r[:3]):r[3] for r in db.execute("SELECT * FROM study_recordings")}
        study_results = {}
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='study_batch_items'").fetchone():
            study_results = {tuple(r[:3]):r[3] for r in db.execute(
                "SELECT class_id,session_id,resource_id,failure FROM study_batch_items WHERE failure!=''")}
        for v in db.execute("SELECT class_id,session_id,url FROM classroom_views WHERE run_id=?",(latest["id"] if latest else 0,)):
            classrooms[v["class_id"],v["session_id"]] = portal_url(v["url"])
        for s in db.execute("""SELECT r.*,v.url,v.run_id,k.course_code,s.number,b.observed_at,
                coalesce(a.state,'Unknown') AS availability,
                coalesce(sa.state,'Unknown') AS session_visibility,
                coalesce(sc.status,'Unverified') AS schedule_status,
                sc.start_at AS session_start_at,sc.end_at AS session_end_at,
                sc.delivery_mode AS session_delivery_mode
                FROM study_resources r JOIN classroom_views v USING(class_id,session_id)
                JOIN sync_runs b ON b.id=v.run_id JOIN classes k ON k.id=r.class_id
                JOIN sessions s ON (s.class_id,s.id)=(r.class_id,r.session_id)
                LEFT JOIN study_resource_availability a USING(class_id,session_id,resource_id)
                LEFT JOIN session_availability sa ON (sa.class_id,sa.session_id)=(r.class_id,r.session_id)
                LEFT JOIN session_schedule sc ON (sc.class_id,sc.session_id)=(r.class_id,r.session_id)
                WHERE k.last_seen=? AND s.last_seen=? ORDER BY k.course_code,cast(s.number AS INTEGER),r.title""",(stamp,stamp)):
            current = s["run_id"] == latest["id"]
            status = s["progress"] if current else "Needs recheck"
            availability = s["availability"]
            session_visibility = s["session_visibility"]
            if not current:
                availability = "Needs recheck"
                session_visibility = "Needs recheck"
            schedule_status = s["schedule_status"] if current else "Unverified"
            time_status = session_time_status(
                schedule_status,s["session_start_at"],s["session_end_at"],now)
            session_access = session_visibility=="Available"
            time_eligible = not (time_status=="Future" and (
                availability!="Available" or not session_access))
            time_label = "Unverified" if time_status=="Unknown" else time_status
            availability_label = "Unverified" if availability=="Unknown" else availability
            session = f"{s['number']} ({time_label})"
            processing = ("Needs recheck" if not current else
                          "Done" if status=="Completed" else "Optional" if s["progress"]=="Optional"
                          else "Ready" if availability=="Available" and session_access and time_eligible
                          else "Not open yet" if availability in ("Not yet available","Unavailable")
                          or session_visibility in ("Not yet available","Unavailable") else "Unverified")
            values = (s["title"],s["kind"],courses.get(s['course_code'],s['course_code']),
                      session,status,processing)
            checked = study_checks.get((s["class_id"],s["session_id"],s["resource_id"]),s["observed_at"])
            reason = study_results.get((s["class_id"],s["session_id"],s["resource_id"]))
            note = f"\nLast batch result   {reason}" if reason else ""
            schedule = (f"\nSession timing   {time_status}\nStart   {timestamp(s['session_start_at'])}"
                        f"\nEnd   {timestamp(s['session_end_at'])}\nDelivery mode   {s['session_delivery_mode'] or 'Unverified'}"
                        if schedule_status=="Verified" else "\nSession timing   Unverified")
            groups["Study Materials"].append(Entry(f"{s['class_id']}/{s['session_id']}/{s['resource_id']}",values,
                f"{s['title']}\n{s['course_code']}   ·   Session {s['number']}{schedule}\nLast checked   {timestamp(checked)}"
                f"\nSession visibility   {session_visibility}\nResource availability   {availability_label}"
                f"\nLMS progress at that check   {s['progress']}{note}\n\n"
                "Open the classroom and select this " + f"{s['kind'].lower()}. "
                "Sync Now refreshes your study list after BINUS records your progress.",
                portal_url(s["url"]),destination="Open in BINUS",
                study_complete=current and status=="Completed",study_optional=s["progress"]=="Optional",
                recording_url=recordings.get((s["class_id"],s["session_id"],s["resource_id"]),""),
                study_available=availability=="Available",study_session_available=session_access,
                study_unavailable=availability in ("Not yet available","Unavailable")
                or session_visibility in ("Not yet available","Unavailable"),
                study_unverified=availability in ("Unknown","Needs recheck")
                or session_visibility in ("Unknown","Needs recheck") or time_status=="Unknown"
                or status=="Unverified",study_time_eligible=time_eligible,
                course=s["course_code"],course_label=courses.get(s["course_code"],s["course_code"])))
    history = defaultdict(list)
    evidence = {}
    for r in db.execute("SELECT * FROM assignment_history ORDER BY seq"):
        history[r["assignment_pk"]].append(f"{timestamp(r['observed_at'])}   {r['raw_status'] or r['status']}   |   Due {timestamp(r['due'])}")
        due = date_value(r["due"])
        seen = date_value(r["observed_at"])
        if due and seen and seen >= due and r["status"] in INCOMPLETE:
            evidence.setdefault((r["assignment_pk"], r["due"]), r["observed_at"])
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='overdue_observations'").fetchone():
        for pk, due, seen in db.execute("SELECT * FROM overdue_observations"):
            evidence.setdefault((pk, due), seen)
    assignments = db.execute("""SELECT a.*,c.course_code,v.direct_url FROM assignments a
        JOIN classes c ON c.id=a.class_id LEFT JOIN assignment_views v ON v.assignment_pk=a.pk
        AND v.run_id=(SELECT max(id) FROM sync_runs) ORDER BY a.due,a.title""")
    by_pk = {}
    for r in assignments:
        pk, title, code, raw = r["pk"], r["title"], r["course_code"], r["raw_status"] or "Unverified"
        due, seen = date_value(r["due"]), date_value(r["last_seen"])
        current = r["last_seen"] == stamp
        detail = (f"{title}\n{courses.get(code, code)}   ·   {r['category']}   ·   {r['mode']}\n\nDeadline   {timestamp(r['due'])}"
                  f"\nBINUS status   {raw}\nLast checked   {timestamp(r['last_seen'])}\n\n"
                  + (plain(r["instructions"]) or "No instructions saved for this assignment.")
                  + "\n\nStatus and deadline changes\n" + "\n".join(history[pk]))
        identity = detail_identity(r["direct_url"] or "")
        direct = r["direct_url"] if identity and (identity[0],identity[2])==(r["class_id"],r["session_id"]) else ""
        session = classrooms.get((r["class_id"],r["session_id"])) if current else ""
        list_url = portal_url(r["source_url"])
        destination = "Open assignment" if direct else "Open classroom" if session else "Open class list"
        opens = OPENS[destination]
        course = courses.get(code, code)
        kind = item_type(r["category"], title)
        tier = urgency(r, now, bands) if current else ""
        if not direct:
            detail += "\n\nBINUS has no verified individual page for this item. Choose its title in the classroom or class list."
        fields = dict(detail=detail, url=direct or session or list_url, destination=destination, list_url=list_url,
                      assignment=pk,title=title,link="direct" if direct else "fallback",course=code,course_label=course)
        by_pk[pk] = (r, fields)
        if current:
            groups["All assignments"].append(Entry(str(pk),(timestamp(r["due"]),title,kind,course,raw,opens),tier=tier,**fields))
            if due and r["status"] not in RESOLVED and not is_covered_attendance(r, covered):
                # Unfinished work that is already past due stays at the top of the to-do list.
                groups["Upcoming"].append(Entry(str(pk),(when_label(r["due"],now),title,kind,course,raw,opens),tier=tier,at=r["due"] or "",**fields))
        if due and seen and seen >= due and r["status"] in INCOMPLETE:
            evidence.setdefault((pk, r["due"]),r["last_seen"])
        if current and due and due <= now and r["status"] not in RESOLVED and (pk,r["due"]) not in evidence:
            groups["Overdue & missed"].append(Entry(str(pk),(when_label(r["due"],now),title,kind,course,
                "Past due · status needs checking",opens),tier="overdue",**fields))
    for (pk, due), seen in evidence.items():
        r, fields = by_pk[pk]
        label = ("Previous deadline" if due != r["due"] else "Historical snapshot" if r["last_seen"] != stamp
                 else "Since resolved" if r["status"] in RESOLVED else "Observed overdue" if r["status"] in INCOMPLETE
                 else "Current status unverified")
        fields = dict(fields, detail=f"Observed incomplete after the deadline on {timestamp(seen)}.\n\n"+fields["detail"])
        groups["Overdue & missed"].append(Entry(f"{pk}/{due}",(timestamp(due),r["title"],item_type(r["category"],r["title"]),
            courses.get(r['course_code'],r['course_code']),label,OPENS[fields["destination"]]),
            tier="overdue" if label in ("Observed overdue","Current status unverified") else "",**fields))
    # Scheduled attendance: virtual or on-site classes come from the verified session schedules.
    class_urls = {(r[0],r[1]): portal_url(r[2]) for r in db.execute("SELECT class_id,session_id,url FROM classroom_views")}
    for e in events:
        url = class_urls.get((e["class_id"],e["session_id"]),"")
        destination = "Open classroom" if url else "Open class list"
        started = e["start"] <= now
        tier = "urgent" if started else urgency(dict(status="not_started",due=e["start"].isoformat()),now,bands)
        verified = date_value(e["verified_at"])
        detail = (f"Virtual class \u00b7 {e['label']}\n{e['course']} ({e['component']})\n\n"
                  f"Starts   {timestamp(e['start'].isoformat())}\nEnds   {timestamp(e['end'].isoformat())}\n"
                  f"Delivery mode   {e['mode']}\n\nA class to attend, not something to submit. "
                  f"Times confirmed with BINUS {timestamp(e['verified_at'])}.")
        mark = marks.get(f"class:{e['class_id']}:{e['session_id']}", "none")
        groups["Upcoming"].append(Entry(f"class/{e['key']}",(class_when(e,now),f"{e['label']} \u00b7 virtual class",
            "Virtual class",courses.get(e["course_code"],e["course_code"]),
            CALENDAR_SHORT.get(mark, "Scheduled") if marks else "Scheduled",
            "Classroom" if url else "Class list"),detail + (f"\n\nGoogle Calendar: {CALENDAR_SHORT[mark]}" if marks else ""),
            url=url or portal_url(e["source_url"]),destination=destination,list_url=portal_url(e["source_url"]),
            tier=tier,at=e["start"].isoformat(),link="fallback",course=e["course_code"],
            course_label=courses.get(e["course_code"],e["course_code"])))
    groups["Upcoming"].sort(key=lambda entry: (date_value(entry.at) or now).timestamp() if entry.at else float("inf"))
    for r in db.execute("""SELECT k.*,c.title,(SELECT count(*) FROM assignments a WHERE
        a.class_id=k.id AND a.last_seen=k.last_seen) n FROM classes k JOIN courses c
        ON (k.period_id,k.course_code)=(c.period_id,c.code) WHERE k.last_seen=? ORDER BY c.title,k.component""",(stamp,)):
        groups["Courses"].append(Entry(r["id"],(r["course_code"],r["title"],r["component"],r["n"]),
            f"{r['title']}\n{r['course_code']}   ·   {r['component']}   ·   {r['section']}",portal_url(r["source_url"]),course=r["course_code"],course_label=r["title"]))
    errors = defaultdict(list)
    for run, scope, reason in db.execute("SELECT run_id,scope,reason FROM material_errors"):
        errors[run].append(f"{scope}   {reason}")
    attempts = []
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='sync_attempt_log'").fetchone():
        attempts = db.execute("""SELECT *,coalesce(run_id,CASE WHEN outcome='running' THEN
            (SELECT min(s.id) FROM sync_runs s WHERE s.id>previous_run) END) snapshot_id
            FROM sync_attempt_log ORDER BY id DESC LIMIT 100""").fetchall()
    logged = {a["snapshot_id"]:a for a in attempts if a["snapshot_id"] is not None}
    timeline = []
    def attempt_detail(a):
        return (f"{a['origin']} sync   ·   {a['outcome']}\nStarted   {timestamp(a['started'])}"
                f"\nFinished   {timestamp(a['finished'])}\n\n")
    for r in db.execute("SELECT * FROM sync_runs ORDER BY id DESC LIMIT 100"):
        a = logged.get(r["id"])
        start = a["started"] if a else r["observed_at"]
        timeline.append((start,Entry(str(r["id"]),(timestamp(start),a["outcome"] if a else "Snapshot",r["material_status"],r["checked_sessions"],
            r["material_errors"]),(attempt_detail(a) if a else "")+f"Academic snapshot {timestamp(r['observed_at'])}"
            f"\nMaterials   {r['material_status']}\nSessions checked   {r['checked_sessions']}"
            +"\n\n"+"\n".join(errors[r["id"]]))))
    for a in attempts:
        if a["snapshot_id"] is None:
            timeline.append((a["started"],Entry(f"attempt-{a['id']}",(timestamp(a["started"]),a["outcome"],
                "No snapshot","—","—"),attempt_detail(a)+"No verified academic snapshot was saved for this attempt.")))
    groups["Sync history"] = [entry for _,entry in sorted(timeline,key=lambda item:item[0],reverse=True)[:100]]
    return groups
