"""Refresh study materials from the two verified resource catalogs for each saved classroom."""
from datetime import datetime
import re
import time

from playwright.sync_api import Error as BrowserError

from . import study_session as study
from .discovery import DiscoveryError, WIB, date_value
from .material_sync import save_recording_links, study_availability, study_kind, study_progress
from .navigation_telemetry import action
from .study_jobs import note_discoveries


def seconds(value):
    if re.fullmatch(r"[0-9]{1,6}",str(value)) and 0<int(value)<=86400:
        return int(value)
    return None


def refresh_rooms(db,tab_for,check,on_room=None,telemetry=None):
    rooms = db.execute("""SELECT v.*,k.course_code,k.component,s.number FROM classroom_views v
        JOIN classes k ON k.id=v.class_id JOIN sessions s ON (s.class_id,s.id)=(v.class_id,v.session_id)
        JOIN session_availability sa ON (sa.class_id,sa.session_id)=(v.class_id,v.session_id)
        JOIN sync_runs b ON b.id=(SELECT max(id) FROM sync_runs)
        WHERE k.last_seen=b.observed_at AND s.last_seen=b.observed_at AND sa.state='Available'
        ORDER BY k.course_code,k.id,cast(s.number AS INTEGER),s.id""").fetchall()
    if not rooms:
        latest = db.execute("SELECT id,observed_at,material_status FROM sync_runs ORDER BY id DESC LIMIT 1").fetchone()
        if latest and latest["material_status"]=="complete":
            dates = db.execute("""SELECT count(*),sum(a.state='Not yet available') FROM sessions s
                JOIN classes k ON k.id=s.class_id JOIN session_availability a USING(class_id,session_id)
                WHERE k.last_seen=? AND s.last_seen=?""",(latest["observed_at"],latest["observed_at"])).fetchone()
            if not dates[0] or dates[0]==dates[1]:
                with db:
                    db.execute("INSERT OR REPLACE INTO study_inventory_check VALUES(1,?,?)",
                               (latest["id"],time.time()))
                return 0,[]
        raise DiscoveryError("No verified classroom addresses are available.")
    checked = 0
    started = time.time()
    failures = []
    for index,room in enumerate(rooms):
        check()
        page = tab_for(index)
        if telemetry:
            telemetry.attach_page(page)
        try:
            group = (telemetry.group(room["course_code"],room["component"],room["number"])
                     if telemetry else {})
            with action(page,"refresh classroom catalog",telemetry=telemetry,group=group):
                rows = study.classroom(page,room,db)
        except (BrowserError,DiscoveryError,ValueError) as exc:
            if telemetry:
                scope = f"{room['course_code']} session {room['number']}"
                diagnostic = f"{scope} catalog refresh failed ({type(exc).__name__}); diagnostic {telemetry.operation_id[:8]}"
                telemetry.log_error(stage="study inventory discovery",scope=scope,
                    reason="Classroom catalog refresh failed.",error=exc,group=group,
                    context={"catalogs":["Resource/Student","AdditionalResources"],
                             "initial_count":"unverified"})
            else:
                diagnostic = f"{room['course_code']} session {room['number']} catalog refresh failed ({type(exc).__name__})"
            failures.append(diagnostic + ". Its initial count is unverified.")
            continue
        activities, estimates, availability = [], [], {}
        for row in rows:
            kind = study_kind(row,room["session_id"])
            rid,title = row.get("id"),row.get("name")
            if not kind or not isinstance(rid,str) or not rid or not isinstance(title,str) or not title.strip():
                continue
            identity = (room["class_id"],room["session_id"],rid)
            due = date_value(row.get("dueDate"))
            activities.append((*identity,kind,title,study_progress(row),due.isoformat() if due else None))
            availability[identity] = study_availability(row)
            estimates.append((*identity,seconds(row.get("duration"))))
        now = datetime.now(WIB).isoformat()
        with db:
            note_discoveries(db,activities,availability)
            db.execute("DELETE FROM study_resources WHERE class_id=? AND session_id=?",(room["class_id"],room["session_id"]))
            db.executemany("INSERT INTO study_resources VALUES(?,?,?,?,?,?,?)",activities)
            db.executemany("INSERT INTO study_resource_availability VALUES(?,?,?,?,?)",
                [(*identity,state,now) for identity,state in availability.items()])
            ids = {a[2] for a in activities}
            save_recording_links(db,room["class_id"],room["session_id"],[r for r in rows if r.get("id") in ids])
            db.executemany("INSERT OR REPLACE INTO study_checks VALUES(?,?,?,?)",[(*a[:3],now) for a in activities])
            db.executemany("INSERT OR REPLACE INTO study_lengths VALUES(?,?,?,?)",estimates)
            db.execute("""DELETE FROM study_inbox WHERE class_id=? AND session_id=? AND NOT EXISTS
                (SELECT 1 FROM study_resources r WHERE (r.class_id,r.session_id,r.resource_id)=
                 (study_inbox.class_id,study_inbox.session_id,study_inbox.resource_id) AND r.progress NOT IN ('Completed','Optional')
                 AND coalesce((SELECT a.state FROM study_resource_availability a WHERE
                 (a.class_id,a.session_id,a.resource_id)=(r.class_id,r.session_id,r.resource_id)),'Unknown')='Available')""",
                (room["class_id"],room["session_id"]))
            db.execute("UPDATE classroom_views SET run_id=(SELECT max(id) FROM sync_runs) WHERE class_id=? AND session_id=?",
                       (room["class_id"],room["session_id"]))
        checked+=1
        if on_room:
            on_room(page,room,rows)
    with db:
        if failures:
            db.execute("DELETE FROM study_inventory_check")
        else:
            db.execute("INSERT OR REPLACE INTO study_inventory_check SELECT 1,max(id),? FROM sync_runs",(started,))
    return checked,failures
