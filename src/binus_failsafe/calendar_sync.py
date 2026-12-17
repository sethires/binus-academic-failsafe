"""Schedules BINUS virtual classes on the dedicated Google Calendar and keeps the local record honest.

State lives in additive tables: `calendar_account` (one row), `calendar_prefs`, `calendar_items` (one row per class,
keyed by a stable class identity that excludes the start time, so a reschedule is an update, not a new class),
`calendar_jobs` (the queue) and `calendar_view` (the Telegram message kept current).

Button handlers only enqueue jobs. A single worker (a thread in the Telegram listener, with the five-minute poll as a
fallback) runs them under one lock, so taps never wait for Google and never overlap.

Phone alarms: an alarm trigger is a second, short event titled `ALARM: ...` that a phone automation may react to.
Nothing here can tell whether the phone rang, so no state says "armed" or "verified". Creating triggers stays off
until the owner reports a passed physical test (`phone_test`).
"""
import hashlib
import json
import os
import sqlite3
import time
from datetime import datetime, timedelta

from . import google_auth
from .google_calendar import ApiError, GoogleCalendar, ZONE
from .discovery import WIB
from .priority import class_events


DEFAULTS = {"reminder_min": "30", "alarm_min": "10", "auto": "0", "alarm_on": "0", "phone_test": "pending",
            "consent": "unknown", "deadlines": "0", "deadline_run": "0"}
REMINDER_CHOICES = (10, 15, 30, 60, 120, 1440)
ALARM_CHOICES = (5, 10, 15, 20, 30)
TESTING_WARN_DAYS = 5  # an External app left in Testing loses its refresh token after 7 days
STALE_JOB = 900.0
RETRY_DELAYS = (30, 120, 600)
MAX_ATTEMPTS = len(RETRY_DELAYS) + 1
REMOVAL_CAP = 0.5  # reconcile refuses to delete more than half of the scheduled classes in one pass

NOT_SCHEDULED, SCHEDULED, ALARM_PENDING, ALARM_TRIGGER, FAILED, NEEDS_UPDATE = (
    "none", "scheduled", "alarm_pending", "alarm_trigger", "failed", "needs_update")
GLYPH = {NOT_SCHEDULED: "⚪", SCHEDULED: "📆", ALARM_PENDING: "⏰", ALARM_TRIGGER: "⏰", FAILED: "❌", NEEDS_UPDATE: "🔄"}
LABEL = {NOT_SCHEDULED: "Not scheduled",
         SCHEDULED: "Calendar reminder scheduled",
         ALARM_PENDING: "Alarm trigger scheduled, phone verification pending",
         ALARM_TRIGGER: "Alarm trigger scheduled (phone test passed; ringing on this class is not confirmed)",
         FAILED: "Scheduling failed",
         NEEDS_UPDATE: "Schedule requires updating"}


# ---- preferences and account ---------------------------------------------------------------------------

def prefs(db):
    values = dict(DEFAULTS)
    values.update({r["key"]: r["value"] for r in db.execute("SELECT key,value FROM calendar_prefs")})
    return {k: (int(v) if v.lstrip("-").isdigit() else v) for k, v in values.items()}


def set_pref(db, key, value):
    if key not in DEFAULTS:
        raise ValueError(key)
    with db:
        db.execute("INSERT INTO calendar_prefs(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                   (key, str(value)))


def alarms_allowed(p):
    """Alarm triggers are created only when the owner wants them AND reported a passed physical phone test."""
    return p["alarm_on"] == 1 and p["phone_test"] == "passed"


def account(db):
    return db.execute("SELECT * FROM calendar_account WHERE id=1").fetchone()


def set_status(db, status, detail="", now=None):
    """Record the connection state; queue one Telegram notice per change into a problem state."""
    now = now or time.time()
    row = account(db)
    stamp = {"last_ok": now} if status == "ok" else {}
    with db:
        db.execute("UPDATE calendar_account SET status=?,detail=?,last_ok=COALESCE(?,last_ok) WHERE id=1",
                   (status, detail[:300], stamp.get("last_ok")))
        if status == "ok":
            db.execute("UPDATE calendar_account SET notified=? WHERE id=1", ("ok",))
    if status not in ("ok", "transient") and row["notified"] != status:
        from . import telegram
        body = {"reauthorize": "📆 Google Calendar sign-in expired or was revoked. Scheduling is paused; Add to Calendar links "
                               "still work. On the laptop run: binus.ps1 calendar-authorize",
                "needs_authorization": "📆 Google Calendar is not signed in yet. Run on the laptop: binus.ps1 calendar-authorize",
                "not_configured": "📆 Google Calendar is not set up. Add to Calendar links still work.",
                "config": "📆 Google Calendar access is not enabled for the Cloud project. Enable it in Google Cloud Console."
                }.get(status, "📆 Google Calendar problem: " + detail[:200])
        try:
            with db:
                telegram.queue(db, f"calendar:{status}:{int(now)}", body)
                db.execute("UPDATE calendar_account SET notified=? WHERE id=1", (status,))
        except sqlite3.Error:
            pass


def status_text(db, now=None):
    """(one line, actionable detail) for Telegram and the dashboard."""
    now = now or time.time()
    row, p = account(db), prefs(db)
    status = row["status"]
    if status == "ok":
        age = (now - row["authorized_at"]) / 86400 if row["authorized_at"] else 0
        if p["consent"] == "testing" and age >= TESTING_WARN_DAYS:
            return ("Google Calendar connected, sign-in expires soon",
                    f"The Google app is in Testing status, so access lapses 7 days after consent (now day {age:.0f}). "
                    "Publish it to Production, then run: binus.ps1 calendar-authorize")
        return "Google Calendar connected", f"Calendar “BINUS Academic Schedule” · last used {datetime.fromtimestamp(row['last_ok'] or now, WIB):%d %b %H:%M}."
    return {"not_configured": ("Google Calendar not set up", "Add to Calendar links still work. Setting it up is optional."),
            "needs_authorization": ("Google Calendar not signed in", "Run on the laptop: binus.ps1 calendar-authorize"),
            "reauthorize": ("Google Calendar sign-in expired", "Run on the laptop: binus.ps1 calendar-authorize. Add to Calendar links still work."),
            "config": ("Google Calendar not enabled", row["detail"] or "Enable the Google Calendar API in the Cloud project."),
            "request_refused": ("Google Calendar needs attention", row["detail"] or "Google refused the Calendar request."),
            "transient": ("Google Calendar temporarily unreachable", row["detail"] or "A Calendar request failed. It will retry.")
            }.get(status, ("Google Calendar: " + status, row["detail"]))


# ---- identities and desired state ----------------------------------------------------------------------

def item_key(event):
    """Stable identity of a class: its class and first session, never its time."""
    return f"class:{event['class_id']}:{event['session_id']}"


def event_id(key, role="class"):
    return hashlib.sha1((key if role == "class" else key + ":alarm").encode()).hexdigest()  # hex digits are valid ids


def stamp(moment):
    return {"dateTime": moment.astimezone(WIB).isoformat(timespec="seconds"), "timeZone": ZONE}


def digest(*parts):
    return hashlib.sha1(json.dumps(parts, sort_keys=True, default=str).encode()).hexdigest()[:16]


def desired(event, p, now):
    """The class event body, the alarm trigger body (or None) and their fingerprints."""
    key, link = item_key(event), event.get("source_url") or ""
    title = f"[BINUS] {event['course_code']} {event['label']} (virtual class)"
    text = f"{event['course']} · scheduled attendance, not a submission deadline" + (f"\n{link}" if link else "")
    meta = {"binus": "1", "key": key}
    body = {"summary": title, "description": text + "\nManaged by BINUS Academic Fail-Safe.",
            "start": stamp(event["start"]), "end": stamp(event["end"]),
            "reminders": {"useDefault": False, "overrides": [{"method": "popup", "minutes": p["reminder_min"]}]},
            "extendedProperties": {"private": dict(meta, role="class")}}
    result = {"key": key, "title": title, "body": body, "fp": digest(body), "alarm": None, "alarm_fp": ""}
    ring = event["start"] - timedelta(minutes=p["alarm_min"])
    if alarms_allowed(p) and ring > now:
        alarm = {"summary": f"ALARM: {event['course_code']} {event['label']} in {p['alarm_min']} min",
                 "description": "Alarm trigger for a phone automation. Managed by BINUS Academic Fail-Safe.",
                 "start": stamp(ring), "end": stamp(ring + timedelta(minutes=5)),
                 "reminders": {"useDefault": False, "overrides": []},
                 "extendedProperties": {"private": dict(meta, role="alarm")}}
        result["alarm"], result["alarm_fp"] = alarm, digest(alarm)
    return result


def items(db):
    return {r["item_key"]: r for r in db.execute("SELECT * FROM calendar_items")}


def state_of(row, want, p):
    """One of the five indicator states for a class, from the stored row and what would be scheduled now."""
    if row is None:
        return NOT_SCHEDULED
    if row["state"] == "failed":
        return FAILED
    if row["state"] == "missing" or row["fingerprint"] != want["fp"]:
        return NEEDS_UPDATE
    if want["alarm"] is not None or row["alarm_state"] == "trigger":
        if (want["alarm"] is None) != (row["alarm_state"] != "trigger") or row["alarm_fp"] != want["alarm_fp"]:
            return NEEDS_UPDATE
        return ALARM_PENDING
    return SCHEDULED


def indicators(db, events, now):
    """{item key: state} for each event."""
    p, rows = prefs(db), items(db)
    return {item_key(e): state_of(rows.get(item_key(e)), desired(e, p, now), p) for e in events}


def plan(db, now):
    events = class_events(db, now)
    states = indicators(db, events, now)
    done = sum(1 for s in states.values() if s in (SCHEDULED, ALARM_PENDING, ALARM_TRIGGER))
    return {"events": events, "states": states, "total": len(events), "scheduled": done,
            "todo": len(events) - done, "failed": sum(1 for s in states.values() if s == FAILED),
            "token": digest(sorted(states.items()), prefs(db))}


# ---- jobs ------------------------------------------------------------------------------------------------

def enqueue(db, kind, ref="", chat=None, message_id=None):
    """Queue a job unless an identical one is already waiting or running. Returns (id, newly_queued)."""
    with db:
        row = db.execute("SELECT id FROM calendar_jobs WHERE kind=? AND ref=? AND state IN ('pending','running')",
                         (kind, ref)).fetchone()
        if row:
            if message_id:
                db.execute("UPDATE calendar_jobs SET chat=?,message_id=? WHERE id=?", (chat, message_id, row["id"]))
            return row["id"], False
        cur = db.execute("INSERT INTO calendar_jobs(kind,ref,chat,message_id,state,created) VALUES(?,?,?,?,'pending',?)",
                         (kind, ref, chat, message_id, time.time()))
        return cur.lastrowid, True


def active_jobs(db):
    return db.execute("SELECT * FROM calendar_jobs WHERE state IN ('pending','running') ORDER BY id").fetchall()


def job_busy(db):
    return bool(active_jobs(db))


def alive(pid, birth):
    if not pid:
        return False
    try:
        import psutil
        proc = psutil.Process(pid)
        return abs(proc.create_time() - (birth or 0)) < 2 and proc.is_running()
    except Exception:
        return False


def automatic_job(job):
    return job["kind"] in ("reconcile", "deadlines") or (job["kind"] == "all" and job["ref"] == "auto")


def retry_job(db, job, stamp, detail, *, retry_after=0):
    """Persist the retry budget and a shared Google cooldown under the Calendar lock."""
    row = db.execute("SELECT attempts FROM calendar_job_retry WHERE job_id=?", (job["id"],)).fetchone()
    attempts = row["attempts"] if row else 0
    retry = bool(attempts and attempts < MAX_ATTEMPTS)
    exhausted = attempts >= MAX_ATTEMPTS
    delay = max(retry_after, RETRY_DELAYS[min(max(attempts - 1, 0), len(RETRY_DELAYS) - 1)])
    outcome = {"summary": detail, "results": []}
    if exhausted:
        outcome["summary"] += " Automatic attempts exhausted for this sync."
    with db:
        db.execute("""INSERT INTO calendar_job_retry(job_id,retry_at,exhausted) VALUES(?,?,?)
            ON CONFLICT(job_id) DO UPDATE SET retry_at=excluded.retry_at,exhausted=excluded.exhausted""",
                   (job["id"], stamp + delay, exhausted))
        db.execute("""UPDATE calendar_jobs SET state=?,pid=NULL,birth=NULL,finished=?,progress=?,result=? WHERE id=?""",
                   ("pending" if retry else "failed", None if retry else stamp, "waiting to retry" if retry else "",
                    json.dumps(outcome), job["id"]))
        if exhausted and job["kind"] == "reconcile":
            # Bulk scheduling must not bypass reconciliation's retry budget.
            db.execute("""UPDATE calendar_jobs SET state='failed',finished=?,result=?
                WHERE kind='all' AND ref='auto' AND state='pending'""", (stamp, json.dumps(outcome)))
    return db.execute("SELECT * FROM calendar_jobs WHERE id=?", (job["id"],)).fetchone()


def requeue_stale(db, now=None):
    now = now or time.time()
    for row in db.execute("""SELECT j.*,coalesce(r.attempts,0) AS attempts FROM calendar_jobs j
        LEFT JOIN calendar_job_retry r ON r.job_id=j.id WHERE j.state='running'""").fetchall():
        if now - (row["started"] or now) > STALE_JOB or not alive(row["pid"], row["birth"]):
            if automatic_job(row) and row["attempts"]:
                retry_job(db, row, now, "The previous Calendar worker stopped before confirming the result.")
            else:
                with db:
                    db.execute("UPDATE calendar_jobs SET state='pending',pid=NULL,birth=NULL,progress='' WHERE id=?", (row["id"],))


def claim(db, run_id, stamp, latest_id=None):
    row = db.execute("""SELECT * FROM calendar_jobs WHERE state='pending'
        AND (? OR (kind<>'reconcile' AND (kind<>'all' OR ref<>'auto')))
        AND NOT EXISTS (SELECT 1 FROM calendar_job_retry WHERE retry_at>?)
        ORDER BY (kind='all' AND ref='auto'), id LIMIT 1""", (run_id is not None, stamp)).fetchone()
    if not row:
        return None
    try:
        import psutil
        birth = psutil.Process(os.getpid()).create_time()
    except Exception:
        birth = None
    db.execute("UPDATE calendar_jobs SET state='running',pid=?,birth=?,started=?,progress='' WHERE id=?",
               (os.getpid(), birth, stamp, row["id"]))
    if automatic_job(row):
        db.execute("""INSERT INTO calendar_job_retry(job_id,run_id,attempts) VALUES(?,?,1)
            ON CONFLICT(job_id) DO UPDATE SET run_id=excluded.run_id,attempts=attempts+1""",
                   (row["id"], run_id if run_id is not None else latest_id))
    return row


def progress(db, job, text):
    with db:
        db.execute("UPDATE calendar_jobs SET progress=? WHERE id=?", (text, job["id"]))


# ---- operations (each returns per-class results; never raises for one class) ------------------------------

def result(label, status, detail=""):
    return {"label": label, "status": status, "detail": detail}


def calendar_id(db, api):
    row = account(db)
    cal, created = api.ensure_calendar(row["calendar_id"])
    if cal != row["calendar_id"]:
        with db:  # Stored at once so a crash after creation never leads to a second calendar.
            db.execute("UPDATE calendar_account SET calendar_id=? WHERE id=1", (cal,))
        if row["calendar_id"] and created:
            with db:  # The calendar was deleted outside the app: every event is gone with it.
                db.execute("UPDATE calendar_items SET state='missing' WHERE state='scheduled'")
    return cal


def write_row(db, key, event, want, state, alarm_state, detail=""):
    with db:
        db.execute("""INSERT INTO calendar_items(item_key,event_id,state,fingerprint,start_at,end_at,title,alarm_state,alarm_fp,
                      detail,updated) VALUES(?,?,?,?,?,?,?,?,?,?,?)
                      ON CONFLICT(item_key) DO UPDATE SET state=excluded.state,fingerprint=excluded.fingerprint,
                      start_at=excluded.start_at,end_at=excluded.end_at,title=excluded.title,alarm_state=excluded.alarm_state,
                      alarm_fp=excluded.alarm_fp,detail=excluded.detail,updated=excluded.updated""",
                   (key, event_id(key), state, want["fp"], event["start"].isoformat(), event["end"].isoformat(),
                    want["title"], alarm_state, want["alarm_fp"], detail[:300], time.time()))


def stop_batch(error, automatic):
    return error.kind in ("auth", "config") or (
        error.kind == "transient" and (automatic or error.status in (403, 429) or error.retry_after)
    )


def apply_item(db, api, cal, event, p, now, row=None, *, automatic=False):
    """Make Calendar match one class. Stop the batch when Google asks the worker to back off."""
    key, want = item_key(event), desired(event, p, now)
    label = f"{event['course_code']} {event['label']}"
    row = row or items(db).get(key)
    if row is not None and state_of(row, want, p) in (SCHEDULED, ALARM_PENDING, ALARM_TRIGGER):
        return result(label, "unchanged")
    try:
        verb = api.upsert(cal, event_id(key), want["body"])
        alarm_state = row["alarm_state"] if row else "none"
        if want["alarm"] is not None:
            api.upsert(cal, event_id(key, "alarm"), want["alarm"])
            alarm_state = "trigger"
        elif alarm_state == "trigger":
            api.delete(cal, event_id(key, "alarm"))
            alarm_state = "none"
        write_row(db, key, event, want, "scheduled", alarm_state)
        return result(label, "ok", verb)
    except ApiError as exc:
        if stop_batch(exc, automatic):
            raise
        write_row(db, key, event, want, "failed", row["alarm_state"] if row else "none", exc.detail)
        return result(label, "failed", exc.detail)


def remove_item(db, api, cal, key, label="class", *, automatic=False):
    try:
        api.delete(cal, event_id(key))
        api.delete(cal, event_id(key, "alarm"))
    except ApiError as exc:
        if stop_batch(exc, automatic):
            raise
        with db:
            db.execute("UPDATE calendar_items SET state='failed',detail=? WHERE item_key=?", (exc.detail[:300], key))
        return result(label, "failed", exc.detail)
    with db:
        db.execute("DELETE FROM calendar_items WHERE item_key=?", (key,))
    return result(label, "removed")


def refresh(db, api, cal):
    """Compare stored items with the live Calendar: an event deleted there becomes 'missing' (needs updating)."""
    live = api.events(cal)
    changed = 0
    with db:
        for row in db.execute("SELECT * FROM calendar_items WHERE state='scheduled'").fetchall():
            if row["event_id"] not in live:
                db.execute("UPDATE calendar_items SET state='missing',detail='Event not found in Calendar' WHERE item_key=?",
                           (row["item_key"],))
                changed += 1
    return changed


def latest_run(db):
    return db.execute("SELECT id,observed_at,material_status FROM sync_runs ORDER BY id DESC LIMIT 1").fetchone()


def fresh_run(run, now):
    observed = date_value(run["observed_at"]) if run else None
    return observed is not None and observed.tzinfo is not None and timedelta(0) <= now - observed <= timedelta(hours=36)


def uncertain_classes(db, run, now):
    """Hold automatic changes to a class with an unread open session or a retained upcoming schedule."""
    return {row["class_id"] for row in db.execute("""
        SELECT DISTINCT s.class_id FROM sessions s
        JOIN session_schedule sc ON (sc.class_id,sc.session_id)=(s.class_id,s.id)
        LEFT JOIN session_availability sa ON (sa.class_id,sa.session_id)=(s.class_id,s.id)
        WHERE s.last_seen=? AND sc.status<>'Verified'
          AND (sa.state='Available' OR julianday(sc.end_at)>julianday(?))
    """, (run["observed_at"], now.isoformat()))}


def reconcile(db, api, cal, p, now, events, uncertain):
    """Update verified class changes and limit automatic removals."""
    events = {item_key(event): event for event in events}
    # Deadline events have their own reconciliation; classes never remove or rewrite them.
    stored, out = {k: r for k, r in items(db).items() if k.startswith("class:")}, []
    gone = [k for k, r in stored.items() if k not in events and k.split(":")[1] not in uncertain
            and (date_value(r["start_at"]) or now) > now]
    future = [k for k, r in stored.items() if r["state"] in ("scheduled", "missing") and (date_value(r["start_at"]) or now) > now]
    if gone and len(gone) > max(1, len(future) * REMOVAL_CAP):
        out.append(result("reconcile", "skipped", f"{len(gone)} of {len(future)} classes vanished from the schedule at once; "
                                                  "nothing was deleted. Check the sync, then refresh."))
        gone = []
    for key in gone:
        out.append(remove_item(db, api, cal, key, stored[key]["title"][:40], automatic=True))
    for key, event in sorted(events.items(), key=lambda kv: kv[1]["start"]):
        row = stored.get(key)
        if row is not None and row["state"] != "missing" and state_of(row, desired(event, p, now), p) == NEEDS_UPDATE:
            out.append(apply_item(db, api, cal, event, p, now, row, automatic=True))
    with db:
        db.execute("DELETE FROM calendar_items WHERE end_at < ?", ((now - timedelta(days=2)).isoformat(),))
    return out


def date_value(text):
    try:
        return datetime.fromisoformat(text)
    except (TypeError, ValueError):
        return None


def run_job(db, api, job, now, events, uncertain):
    """Execute one job; returns {'summary': str, 'results': [...]}"""
    p, kind, results = prefs(db), job["kind"], []
    cal = calendar_id(db, api)
    if kind == "all":
        stored = items(db)
        todo = [e for e in events if state_of(stored.get(item_key(e)), desired(e, p, now), p) not in
                (SCHEDULED, ALARM_PENDING, ALARM_TRIGGER)]
        for i, event in enumerate(todo, 1):
            progress(db, job, f"{i}/{len(todo)}")
            results.append(apply_item(db, api, cal, event, p, now, stored.get(item_key(event)),
                                      automatic=automatic_job(job)))
        results += [result(f"{e['course_code']} {e['label']}", "unchanged") for e in events if e not in todo]
    elif kind == "one":
        event = next((e for e in events if item_key(e) == job["ref"]), None)
        results.append(apply_item(db, api, cal, event, p, now) if event else result("class", "failed", "No longer on the schedule."))
    elif kind == "remove":
        results.append(remove_item(db, api, cal, job["ref"], (items(db).get(job["ref"]) or {"title": "class"})["title"][:40]))
    elif kind == "reconcile":
        refresh(db, api, cal)
        results = reconcile(db, api, cal, p, now, events, uncertain)
    elif kind == "deadlines":
        from . import calendar_deadlines
        refresh(db, api, cal)
        results = calendar_deadlines.reconcile(db, api, cal, now)
    elif kind == "refresh":
        n = refresh(db, api, cal)
        results.append(result("refresh", "ok", f"{n} event(s) missing from Calendar" if n else "Calendar matches"))
    elif kind == "alarmtest":
        start = now + timedelta(minutes=10)
        key = "test:alarm"
        api.upsert(cal, event_id(key), {"summary": "ALARM: test", "description": "Phone alarm feasibility test.",
                                        "start": stamp(start), "end": stamp(start + timedelta(minutes=5)),
                                        "reminders": {"useDefault": False, "overrides": []},
                                        "extendedProperties": {"private": {"binus": "1", "key": key, "role": "test"}}})
        results.append(result("ALARM: test", "ok", f"event at {start.astimezone(WIB):%H:%M} WIB"))
    summary = results[0]["detail"] if kind in ("refresh", "alarmtest") and results and results[0]["status"] == "ok" else summarize(results)
    return {"summary": summary, "results": results}


def summarize(results):
    count = lambda s: sum(1 for r in results if r["status"] == s)
    parts = [(count("ok"), "scheduled or updated"), (count("unchanged"), "already up to date"),
             (count("removed"), "removed"), (count("failed"), "failed"), (count("skipped"), "skipped")]
    line = " · ".join(f"{n} {t}" for n, t in parts if n) or "Nothing to do"
    bad = [f"• {r['label']}: {r['detail']}" for r in results if r["status"] in ("failed", "skipped")][:8]
    return line + ("\n" + "\n".join(bad) if bad else "")


def process(db, make_api, now_fn=lambda: datetime.now(WIB)):
    """Run the next eligible job under the Calendar lock. Return its persisted outcome or retry state."""
    now = now_fn()
    stamp = now.timestamp()
    requeue_stale(db, stamp)
    # Capture the run marker and class events from one SQLite snapshot. Release it before calling Google.
    with db:
        db.execute("BEGIN IMMEDIATE")
        run = latest_run(db)
        complete = run is not None and run["material_status"] == "complete"
        usable = account(db)["status"] in ("ok", "transient")
        job = claim(db, run["id"] if complete and usable else None, stamp, run["id"] if run else None)
        if not job:
            return None
        kind = job["kind"]
        automatic = automatic_job(job)
        fresh = not automatic or fresh_run(run, now)
        uncertain = uncertain_classes(db, run, now) if automatic and fresh else set()
        events = []
        if fresh and kind in ("all", "one", "reconcile"):
            events = [event for event in class_events(db, now) if event["class_id"] not in uncertain]
    outcome = {"summary": "", "results": []}
    state = "done"
    reconciled_run = None
    unexpected = False
    try:
        if fresh:
            outcome = run_job(db, make_api(), job, now, events, uncertain)
            set_status(db, "ok")
            if kind == "reconcile":
                reconciled_run = run["id"]
            if kind == "deadlines" and not any(r["status"] == "skipped" for r in outcome["results"]):
                set_pref(db, "deadline_run", run["id"])
        else:
            outcome["results"] = [result(kind, "skipped", "The last verified sync is too old to use.")]
            outcome["summary"] = summarize(outcome["results"])
    except (google_auth.AuthError, ApiError) as exc:
        if exc.kind == "transient":
            set_status(db, "transient", exc.detail)
            return retry_job(db, job, now_fn().timestamp(), exc.detail, retry_after=exc.retry_after)
        state, outcome["summary"] = "failed", exc.detail
        status = exc.kind if isinstance(exc, google_auth.AuthError) else {
            "auth": "reauthorize", "config": "config",
        }.get(exc.kind, "request_refused")
        set_status(db, status, exc.detail)
    except Exception as exc:  # A bug in one job must not kill the worker; the job is reported failed.
        state, outcome["summary"] = "failed", f"Unexpected error ({type(exc).__name__}). See logs."
        unexpected = True
    with db:
        if reconciled_run is not None:
            db.execute("UPDATE calendar_account SET reconciled_run=? WHERE id=1", (reconciled_run,))
        if unexpected and automatic:
            db.execute("UPDATE calendar_job_retry SET exhausted=1 WHERE job_id=?", (job["id"],))
            if kind == "reconcile":
                db.execute("""UPDATE calendar_jobs SET state='failed',finished=?,result=?
                    WHERE kind='all' AND ref='auto' AND state='pending'""",
                           (now_fn().timestamp(), json.dumps(outcome)))
        db.execute("UPDATE calendar_jobs SET state=?,finished=?,result=?,pid=NULL WHERE id=?",
                   (state, time.time(), json.dumps(outcome), job["id"]))
    return db.execute("SELECT * FROM calendar_jobs WHERE id=?", (job["id"],)).fetchone()


def queue_reconcile_after_sync(db, now=None):
    """After a new verified sync, reconcile existing schedules and, when enabled, schedule newly discovered classes."""
    run, row, p = latest_run(db), account(db), prefs(db)
    if (not run or run["material_status"] != "complete" or row["status"] not in ("ok", "transient")
            or row["reconciled_run"] == run["id"] or not fresh_run(run, now or datetime.now(WIB))):
        return False
    if not items(db) and not p["auto"]:
        with db:
            db.execute("UPDATE calendar_account SET reconciled_run=? WHERE id=1", (run["id"],))
        return False
    exhausted = {r["kind"] for r in db.execute("""SELECT j.kind FROM calendar_jobs j
        JOIN calendar_job_retry r ON r.job_id=j.id WHERE r.run_id=? AND r.exhausted""", (run["id"],))}
    if "reconcile" in exhausted:
        return False
    _, queued = enqueue(db, "reconcile")
    if p["auto"] and "all" not in exhausted:
        _, auto_queued = enqueue(db, "all", "auto")
        queued = queued or auto_queued
    return queued


def queue_deadlines_after_sync(db, now=None):
    """After a usable verified sync, queue one deadline reconciliation when the owner has enabled it."""
    from . import calendar_deadlines
    now = now or datetime.now(WIB)
    run, row, p = latest_run(db), account(db), prefs(db)
    if (p["deadlines"] != 1 or not run or run["material_status"] not in calendar_deadlines.USABLE_RUNS
            or row["status"] not in ("ok", "transient") or p["deadline_run"] == run["id"] or not fresh_run(run, now)):
        return False
    exhausted = db.execute("""SELECT 1 FROM calendar_jobs j JOIN calendar_job_retry r ON r.job_id=j.id
        WHERE j.kind='deadlines' AND r.run_id=? AND r.exhausted""", (run["id"],)).fetchone()
    if exhausted:
        return False
    _, queued = enqueue(db, "deadlines", "auto")
    return queued


def make_api(tokens=None):
    return GoogleCalendar(tokens or google_auth.Tokens())
