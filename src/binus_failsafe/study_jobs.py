"""Local queue, process ownership and dashboard controls for finite material batches."""
from contextlib import closing, contextmanager
import sqlite3
import subprocess
import time
from uuid import uuid4

import psutil

from .database import DATA, database
from .settings import ROOT

KEY = "(class_id,session_id,resource_id)"
ACTIVE = {"Queued", "Running", "Paused", "Deferred"}
PROCESS_SCOPES = {"Process All":"all","Process Documents":"documents","Process Slides":"slides",
                  "Process Lecture Notes":"notes","Process Videos":"videos"}


WORKLOAD = {"fullscreen":"Paused: a full-screen application is active. Progress is kept; resume manually when it closes.",
            "load":"Paused: heavy system load. Progress is kept; resume manually when the load eases."}
QUIET_SECONDS = 120
CONFIRM_SECONDS = 2.0  # a workload block must still hold after this pause before processing is deferred


def in_scope(kind,scope):
    if scope=="documents":
        return kind!="Video"
    return {"slides":"Slide","notes":"Lecture Notes","videos":"Video"}.get(scope,kind)==kind


@contextmanager
def connection():
    # Most panel reads need neither schema migrations nor a write lock.
    path = DATA / "database" / "academic.sqlite3"
    if not path.exists():
        with database(path):
            pass
    with closing(sqlite3.connect(path, timeout=0.4)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='study_events'").fetchone():
            with database(path):
                pass
        yield db


def key(item):
    return tuple(item[col] for col in ("class_id","session_id","resource_id"))


def control(db):
    return db.execute("SELECT * FROM study_batch WHERE id=1").fetchone()


def defer(db,kind,detail=None):
    """The only Running -> Deferred transition. A workload kind opens a new notification episode in study_events."""
    with db:
        changed = db.execute("UPDATE study_batch SET state='Deferred',detail=? WHERE state='Running'",
                             (detail or WORKLOAD.get(kind,""),)).rowcount
        if changed and kind in WORKLOAD:
            # quiet: paused again within two minutes of the previous pause, so no second pause notice.
            now = time.time()
            db.execute("""UPDATE study_events SET pause_seq=pause_seq+1,quiet=(?-pause_at<?),pause_kind=?,pause_at=?
                WHERE id=1""",(now,QUIET_SECONDS,kind,now))
        elif changed:
            db.execute("UPDATE study_events SET pause_kind=? WHERE id=1",(kind,))
    return bool(changed)


def workload_pause(db):
    """The current workload pause episode ('fullscreen' or 'load') while the batch waits for it, else ''."""
    row = db.execute("""SELECT e.pause_kind FROM study_batch b,study_events e
        WHERE b.id=1 AND e.id=1 AND b.state='Deferred' AND b.pid IS NULL""").fetchone()
    return row[0] if row and row[0] in WORKLOAD else ""


def mark_ready(db):
    """Raise 'ready to resume' once per workload pause. Returns True only for the process that raised it."""
    with db:
        return db.execute("""UPDATE study_events SET ready_seq=pause_seq,ready_at=? WHERE id=1 AND ready_seq<pause_seq
            AND pause_kind IN ('fullscreen','load') AND EXISTS(SELECT 1 FROM study_batch WHERE state='Deferred')""",
            (time.time(),)).rowcount==1


def change_token(db):
    """A cheap fingerprint of everything either dashboard shows. Equal tokens mean nothing needs redrawing."""
    recover(db)
    return tuple(db.execute("""SELECT b.state,b.detail,b.current_title,b.pid IS NOT NULL,b.automatic,
        (SELECT group_concat(outcome||':'||n||':'||f) FROM (SELECT outcome,count(*) n,count(nullif(failure,'')) f
            FROM study_batch_items GROUP BY outcome ORDER BY outcome)),
        (SELECT count(*) FROM study_batch_errors),(SELECT stage||'|'||course||'|'||scope FROM study_stage WHERE id=1),
        e.pause_seq,e.ready_seq FROM study_batch b,study_events e WHERE b.id=1 AND e.id=1""").fetchone())


def recover(db):
    row = control(db)
    if row["pid"] is None:
        return
    try:
        if psutil.Process(row["pid"]).create_time() == row["birth"]:
            return
    except psutil.NoSuchProcess:
        pass
    except psutil.AccessDenied:
        return
    with db:
        changed = db.execute("""UPDATE study_batch SET pid=NULL,birth=NULL,current_title='',
            state=CASE WHEN state IN ('Queued','Running') THEN 'Paused' ELSE state END,
            detail='Worker exited. Resume to recheck the unfinished item.'
            WHERE pid=? AND birth=?""",(row["pid"],row["birth"])).rowcount
        if changed and row["state"] in ("Queued","Running"):
            db.execute("INSERT INTO study_batch_errors VALUES('Worker exited unexpectedly.')")


def snapshot(db):
    recover(db)
    result = dict(control(db))
    counts = db.execute("""SELECT count(*),count(*) FILTER(WHERE outcome!='pending'),
        count(*) FILTER(WHERE outcome='Completed'),count(*) FILTER(WHERE failure!='' AND outcome NOT IN ('Review','Unsupported'))
        FROM study_batch_items""").fetchone()
    result.update(zip(("total","processed","confirmed","failed"),counts))
    result["failures"],result["review_reasons"] = [],[]
    for course,title,message,outcome in db.execute("""SELECT coalesce(k.course_code,'Unknown course'),
            i.title,i.failure,i.outcome FROM study_batch_items i LEFT JOIN classes k ON k.id=i.class_id
            WHERE i.failure!='' ORDER BY i.rowid"""):
        result["review_reasons" if outcome in ("Review","Unsupported") else "failures"].append(f"{course} · {title} — {message}")
    events = [r[0] for r in db.execute("SELECT reason FROM study_batch_errors")]
    result["review"] = len(result["review_reasons"])
    result["unsupported"] = db.execute("SELECT count(*) FROM study_batch_items WHERE outcome='Unsupported'").fetchone()[0]
    result["optional"] = db.execute("SELECT count(*) FROM study_batch_items WHERE outcome='Optional'").fetchone()[0]
    result["not_available"] = db.execute(
        "SELECT count(*) FROM study_batch_items WHERE outcome='Not yet available'").fetchone()[0]
    result["failed"] += len(events)
    result["failures"].extend(events)
    stage = db.execute("SELECT * FROM study_stage WHERE id=1").fetchone()
    result.update(course=stage["course"],stage=stage["stage"],eta=None)
    estimates = db.execute("""WITH observed AS (SELECT i.kind,avg(t.elapsed) seconds FROM study_item_times t
        JOIN study_batch_items i USING(class_id,session_id,resource_id) GROUP BY i.kind)
        SELECT count(*),count(o.seconds),coalesce(sum(o.seconds),0) FROM study_batch_items i
        LEFT JOIN observed o USING(kind) WHERE outcome='pending'""").fetchone()
    if estimates[0]==estimates[1]:
        result["eta"] = estimates[2]
        if stage["duration"] and stage["started"]:
            result["eta"] = max(result["eta"],stage["duration"]-max(0,time.time()-stage["started"]))
    result["retryable"] = db.execute("""SELECT count(*) FROM study_batch_items
        WHERE failure!='' AND outcome NOT IN ('Completed','pending','Review','Unsupported')""").fetchone()[0]
    return result


def set_automatic(db, enabled):
    with db:
        db.execute("UPDATE study_batch SET automatic=?",(int(enabled),))
        if not enabled:
            db.execute("DELETE FROM study_inbox")


def note_discoveries(db, activities, availability=None):
    # Called inside the classroom transaction, before the previous catalog is replaced.
    activities = tuple(activities)
    availability = availability or {}
    if control(db)["automatic"]:
        db.executemany(f"""INSERT OR IGNORE INTO study_inbox SELECT ?,?,? WHERE NOT EXISTS
            (SELECT 1 FROM study_resources r
             LEFT JOIN study_resource_availability a USING(class_id,session_id,resource_id)
             WHERE (r.class_id,r.session_id,r.resource_id)=(?,?,?)
             AND coalesce(a.state,'Unknown')='Available')
             AND EXISTS (SELECT 1 FROM session_availability s
                         WHERE (s.class_id,s.session_id)=(?,?) AND s.state='Available')""",
            [(*a[:3],*a[:3],*a[:2]) for a in activities
             if a[5] not in ("Completed","Optional")
             and availability.get(tuple(a[:3]),"Unknown")=="Available"])


def prepare(db, automatic, *, scope="all"):
    if automatic:
        latest = db.execute("SELECT material_status FROM sync_runs ORDER BY id DESC LIMIT 1").fetchone()
        if not control(db)["automatic"] or not latest or latest[0]!="complete":
            return False
        candidates = set(map(tuple,db.execute("""SELECT i.* FROM study_inbox i
            JOIN study_resources r USING(class_id,session_id,resource_id)
            LEFT JOIN materials m ON (m.class_id,m.session_id,m.lms_id)=(i.class_id,i.session_id,i.resource_id)
            LEFT JOIN study_resource_availability a USING(class_id,session_id,resource_id)
            WHERE coalesce(a.state,'Unknown')='Available'
            AND (r.kind='Video' OR (m.pk IS NOT NULL AND m.assignment_pk IS NULL))""")))
        if not candidates:
            return False
    from .study_session import queue
    items = [r for r in queue(db,active_only=True) if in_scope(r["kind"],scope)
             and (not automatic or key(r) in candidates)]
    if not items and automatic:
        return False
    db.execute("DELETE FROM study_batch_items")
    db.execute("DELETE FROM study_batch_errors")
    db.execute("DELETE FROM study_item_times")
    db.execute("UPDATE study_stage SET stage='',course='',started=NULL,duration=NULL,scope=?",
               ("auto" if automatic else "all",))
    db.executemany("INSERT INTO study_batch_items(class_id,session_id,resource_id,title,kind) VALUES(?,?,?,?,?)",
                   [(*key(r),r["title"],r["kind"]) for r in items])
    db.executemany(f"DELETE FROM study_inbox WHERE {KEY}=(?,?,?)",[key(r) for r in items])
    db.execute("UPDATE study_batch SET state=?,current_title='',detail=?",
               ("Queued" if items else "Finished","" if items else "No verified unfinished materials."))
    return bool(items)


def spawn(token):
    return subprocess.Popen([str(ROOT/".venv/Scripts/python.exe"),"-E","-s","-m","binus_failsafe","study-batch","--batch-id",token],
        cwd=ROOT/"src",stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
        creationflags=subprocess.CREATE_NO_WINDOW)


def request(db, action):
    """Serialize buttons and scheduled triggers. The child waits for its PID claim to commit."""
    recover(db)
    with db:
        db.execute("BEGIN IMMEDIATE")
        row = control(db)
        state = row["state"]
        if action in ("Pause","Cancel"):
            if state in ACTIVE:
                db.execute("UPDATE study_batch SET state=?,detail=''",("Paused" if action=="Pause" else "Cancelled",))
            return
        if row["pid"] is not None:
            return
        if action=="Resume":
            if state not in ("Paused","Deferred"):
                return
        elif action=="Retry Failed":
            if state in ACTIVE:
                return
            changed = db.execute("""UPDATE study_batch_items SET outcome='pending',failure=''
                WHERE failure!='' AND outcome NOT IN ('Completed','pending','Review','Unsupported')""").rowcount
            if not changed:
                return
            db.execute("UPDATE study_stage SET scope='retry'")
        elif action=="Scheduled" and state=="Deferred":
            # A workload pause is never lifted by a schedule: only the owner's Resume continues it.
            if not row["automatic"] or workload_pause(db):
                return
        else:
            if state in ACTIVE:
                return
            found = prepare(db,action=="Scheduled",scope=PROCESS_SCOPES.get(action,"all"))
            if not found and action not in PROCESS_SCOPES:
                return
        if action in PROCESS_SCOPES:
            scope = PROCESS_SCOPES[action]
            db.execute("UPDATE study_stage SET scope=?",("refresh" if scope=="all" else "refresh-"+scope,))
        proc = None
        try:
            token = uuid4().hex
            db.execute("INSERT OR REPLACE INTO study_worker_claim VALUES(1,?)",(token,))
            proc = spawn(token)
            birth = psutil.Process(proc.pid).create_time()
            db.execute("UPDATE study_batch SET state='Queued',pid=?,birth=?,current_title='',detail=''",
                       (proc.pid,birth))
            return proc
        except (OSError,psutil.Error):
            if proc is not None:
                proc.terminate()
            db.execute("INSERT INTO study_batch_errors VALUES('Could not start the worker.')")
            db.execute("UPDATE study_batch SET state='Paused',detail='Worker could not start. Select Resume.'")
