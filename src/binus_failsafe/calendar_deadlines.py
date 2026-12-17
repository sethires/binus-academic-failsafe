"""Academic deadlines in the dedicated BINUS Google Calendar.

Only verified, unfinished assessments with a known future deadline become events. An event is owned by this
application (its private extended property `binus=1` and an id derived from the stable assessment identity), so
nothing else in the Calendar is ever touched. An event is removed only when the latest verified snapshot positively
shows the assessment completed, submitted or cancelled. A missing assessment, a failed sync or a partial read never
removes anything.
"""
from datetime import timedelta

from . import calendar_sync as cs
from .discovery import WIB, date_value
from .google_calendar import ApiError
from .priority import INCOMPLETE, RESOLVED, class_events, covered_attendance, is_covered_attendance

PREFIX = "deadline:"
REMINDER_MINUTES = (1440, 60)  # 24 hours and 1 hour before the deadline
BLOCK = timedelta(minutes=15)
USABLE_RUNS = ("complete", "partial")  # a partial run is partial in study materials; the assessment list was read


def key_of(row):
    return f"{PREFIX}{row['class_id']}:{row['lms_id']}:{row['session_id'] or ''}"


def verified_rows(db, now):
    """Assessment rows of the latest usable, fresh snapshot, or None when there is no such snapshot."""
    run = cs.latest_run(db)
    if not run or run["material_status"] not in USABLE_RUNS or not cs.fresh_run(run, now):
        return None
    return db.execute("""SELECT a.*,k.course_code,k.component,c.title AS course FROM assignments a
        JOIN classes k ON k.id=a.class_id JOIN courses c ON (c.period_id,c.code)=(k.period_id,k.course_code)
        WHERE a.last_seen=? ORDER BY a.due,k.course_code,a.title""", (run["observed_at"],)).fetchall()


def wanted(db, rows, now):
    """{key: row} of unfinished assessments with a known future deadline that need a Calendar event."""
    covered = covered_attendance(class_events(db, now))
    found = {}
    for row in rows:
        due = date_value(row["due"])
        if (due is None or due.tzinfo is None or due <= now or row["status"] not in INCOMPLETE
                or row["status"] == "overdue" or is_covered_attendance(row, covered)):
            continue
        found[key_of(row)] = row
    return found


def desired(row):
    """The Calendar event body for one assessment and its fingerprint. Never invents a missing value."""
    due = date_value(row["due"])
    unconfirmed = bool(row["restricted"])
    title = f"[BINUS due] {row['course_code']} {row['title']}" + (" (availability unconfirmed)" if unconfirmed else "")
    lines = [f"{row['course']} ({row['course_code']} {row['component']})", f"{row['title']}",
             f"Category: {row['category'] or 'not stated'}", f"Deadline: {due:%a %d %b %Y %H:%M} WIB",
             f"LMS status when last verified: {row['raw_status'] or row['status']}"]
    if unconfirmed:
        lines.append("BINUS marks this item restricted or unavailable. Whether it can be submitted is not confirmed; "
                     "check the LMS.")
    if row["source_url"]:
        lines.append(row["source_url"])
    lines.append("Managed by BINUS Academic Fail-Safe.")
    key = key_of(row)
    body = {"summary": title, "description": "\n".join(lines),
            "start": cs.stamp(due), "end": cs.stamp(due + BLOCK),
            "reminders": {"useDefault": False,
                          "overrides": [{"method": "popup", "minutes": m} for m in REMINDER_MINUTES]},
            "extendedProperties": {"private": {"binus": "1", "key": key, "role": "deadline"}}}
    return {"key": key, "title": title, "body": body, "fp": cs.digest(body), "due": due, "alarm": None, "alarm_fp": ""}


def plan(db, now, rows=None):
    """Proposed changes against the stored Calendar items, without calling Google.

    Returns None when no usable snapshot exists, else (creates, updates, deletes, unchanged), each a list of
    (key, label, due). Deletions require positive evidence of completion or cancellation."""
    rows = verified_rows(db, now) if rows is None else rows
    if rows is None:
        return None
    stored = {k: r for k, r in cs.items(db).items() if k.startswith(PREFIX)}
    want = wanted(db, rows, now)
    creates, updates, deletes, same = [], [], [], []
    for key, row in want.items():
        goal = desired(row)
        entry = (key, goal["title"], goal["due"])
        current = stored.get(key)
        if current is None:
            creates.append(entry)
        elif current["state"] in ("missing", "failed") or current["fingerprint"] != goal["fp"]:
            updates.append(entry)
        else:
            same.append(entry)
    for row in rows:
        key = key_of(row)
        if key in stored and row["status"] in RESOLVED:
            deletes.append((key, stored[key]["title"], date_value(row["due"])))
    return creates, updates, deletes, same


def reconcile(db, api, cal, now):
    """Apply the plan. Returns per-assessment results; raises ApiError when Google asks to back off."""
    rows = verified_rows(db, now)
    if rows is None:
        return [cs.result("deadlines", "skipped", "No fresh verified assessment snapshot; nothing was changed.")]
    creates, updates, deletes, same = plan(db, now, rows)
    want = wanted(db, rows, now)
    out = []
    for key, label, due in creates + updates:
        goal = desired(want[key])
        event = {"start": goal["due"], "end": goal["due"] + BLOCK}
        try:
            verb = api.upsert(cal, cs.event_id(key), goal["body"])
            cs.write_row(db, key, event, goal, "scheduled", "none")
            out.append(cs.result(label, "ok", verb))
        except ApiError as exc:
            if cs.stop_batch(exc, True):
                raise
            cs.write_row(db, key, event, goal, "failed", "none", exc.detail)
            out.append(cs.result(label, "failed", exc.detail))
    for key, label, _ in deletes:
        try:
            api.delete(cal, cs.event_id(key))
        except ApiError as exc:
            if cs.stop_batch(exc, True):
                raise
            with db:
                db.execute("UPDATE calendar_items SET state='failed',detail=? WHERE item_key=?", (exc.detail[:300], key))
            out.append(cs.result(label, "failed", exc.detail))
            continue
        with db:
            db.execute("DELETE FROM calendar_items WHERE item_key=?", (key,))
        out.append(cs.result(label, "removed", "completed or cancelled"))
    out += [cs.result(label, "unchanged") for _, label, _ in same]
    return out


def preview_text(db, now):
    """Human-readable preview of what the first live reconciliation would do."""
    found = plan(db, now)
    if found is None:
        return "No fresh verified assessment snapshot: nothing to preview."
    creates, updates, deletes, same = found
    lines = [f"Deadline events: {len(creates)} to create, {len(updates)} to update, {len(deletes)} to remove, "
             f"{len(same)} unchanged. Reminders {', '.join(str(m // 60) + ' h' for m in REMINDER_MINUTES)} before."]
    for tag, entries in (("CREATE", creates), ("UPDATE", updates), ("REMOVE", deletes)):
        for _, label, due in entries:
            lines.append(f"{tag} {due.astimezone(WIB):%Y-%m-%d %H:%M} WIB  {label}" if due else f"{tag} {label}")
    return "\n".join(lines)


def token_health(db, make_api=cs.make_api):
    """(healthy, detail) from one real read-only request: a token refresh and a GET of the stored calendar."""
    import urllib.parse
    from . import google_auth
    row = cs.account(db)
    if not row["calendar_id"]:
        return False, "No BINUS calendar exists yet."
    try:
        make_api().request("GET", f"/calendars/{urllib.parse.quote(row['calendar_id'], safe='')}")
    except (google_auth.AuthError, ApiError) as exc:
        return False, exc.detail
    return True, "token refreshed and the BINUS calendar answered."
