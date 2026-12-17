"""Jakarta deadline boundaries for the latest verified academic snapshot."""

from datetime import datetime, time, timedelta
import re

from .discovery import WIB, date_value

RESOLVED = {"completed", "submitted", "cancelled"}
INCOMPLETE = {"not_started", "in_progress", "overdue"}


def priority(row, now, config):
    if row["status"] in RESOLVED:
        return "resolved"
    due = date_value(row["due"])
    if due is None or row["status"] not in INCOMPLETE:
        return "unverified"
    remaining = due - now
    if remaining <= timedelta(0):
        return "expired"
    for tier, hours in (("critical", config.critical_hours), ("emergency", config.emergency_hours),
                        ("high", config.high_hours), ("approaching", config.approaching_hours)):
        if remaining <= timedelta(hours=hours):
            return tier
    return "upcoming"


def deadline_candidate(row, now):
    """Unfinished individual or group assignment due later today: worth fetching its detail page."""
    due = date_value(row["due"])
    category = (row["category"] or "").casefold().split()
    return (bool(due) and now < due and due.date() == now.astimezone(WIB).date()
            and row["status"] in INCOMPLETE and row["restricted"] == 0
            and row["mode"] in {"individual","group"} and bool({"assignment","project"} & set(category))
            and not re.search(r"\b(?:quizzes|quiz|exams?|examinations?|tests?|ujian|kuis)\b",
                              " ".join(category) + " " + row["title"].casefold()))


def class_events(db, now):
    """Scheduled attendance (virtual or on-site classes) from the stored session schedules.

    A schedule keeps its last confirmed times when a new snapshot marks it Unverified until the classroom pass
    reads it again, so classes do not disappear while a sync runs or after one stops half way. `verified_at`
    says when the times were last confirmed.

    Self-paced 'Online' sessions are windows, not events, and are left to the deadline list. Sessions of one
    class that follow each other without a gap (for example sessions 7 and 8) form one event.
    Returns upcoming or running events, earliest first; whole-day windows are ignored.
    """
    latest = "(SELECT observed_at FROM sync_runs ORDER BY id DESC LIMIT 1)"
    rows = db.execute(f"""SELECT k.id AS class_id,k.course_code,k.component,c.title,s.id AS session_id,s.number,
            sc.start_at,sc.end_at,sc.delivery_mode,sc.observed_at,k.source_url
        FROM session_schedule sc JOIN sessions s ON (s.class_id,s.id)=(sc.class_id,sc.session_id)
        JOIN classes k ON k.id=sc.class_id JOIN courses c ON (c.period_id,c.code)=(k.period_id,k.course_code)
        WHERE k.last_seen={latest} AND s.last_seen={latest}
          AND sc.delivery_mode NOT LIKE 'Online%' AND sc.start_at IS NOT NULL AND sc.end_at IS NOT NULL
        ORDER BY sc.start_at""").fetchall()
    events = []
    for r in sorted(rows, key=lambda r: (r["class_id"], date_value(r["start_at"]) or now)):
        start, end = date_value(r["start_at"]), date_value(r["end_at"])
        if not start or not end:
            continue
        last = events[-1] if events else None
        if (last and last["class_id"] == r["class_id"] and last["mode"] == r["delivery_mode"]
                and timedelta(0) <= start - last["end"] <= timedelta(minutes=5)):
            last["end"], last["numbers"] = end, last["numbers"] + [r["number"]]
            continue
        events.append(dict(class_id=r["class_id"], session_id=r["session_id"], course_code=r["course_code"],
                           component=r["component"], course=r["title"], mode=r["delivery_mode"], start=start,
                           end=end, numbers=[r["number"]], verified_at=r["observed_at"],
                           source_url=r["source_url"]))
    for event in events:
        first, last = event["numbers"][0], event["numbers"][-1]
        event["label"] = f"Session {first}" if first == last else f"Sessions {first}–{last}"
        event["key"] = f"{event['class_id']}:{event['session_id']}:{event['start'].isoformat()}"
    # A whole-day window (00:00-23:59) marks an unscheduled placeholder, not a class meeting.
    return sorted((e for e in events if e["end"] > now and e["end"] - e["start"] < timedelta(hours=12)),
                  key=lambda e: e["start"])


CLASS_VERIFY_LEAD = timedelta(minutes=90)
CLASS_FRESH = timedelta(hours=3)


def class_checkpoints(events, config):
    """When each class's stored schedule should be confirmed by a sync: 90 minutes before it starts.

    A checkpoint that falls within the hour before the daily check moves to the daily check itself,
    so one sync serves both.
    """
    points = set()
    for event in events:
        point = event["start"] - CLASS_VERIFY_LEAD
        daily = datetime.combine(point.astimezone(WIB).date(), time.fromisoformat(config.daily_time), WIB)
        if daily - timedelta(hours=1) <= point < daily:
            point = daily
        points.add(point)
    return sorted(points)


def covered_attendance(events):
    """(class, session number) pairs whose attendance is already tracked as a scheduled class."""
    return {(e["class_id"], str(n)) for e in events for n in e["numbers"]}


def is_covered_attendance(row, covered):
    """An attendance assessment (due when the class ends) for a class that is listed as an event."""
    if "attendance" not in (row["category"] or "").casefold():
        return False
    match = re.search(r"\bSession\s+(\d+)\b", row["title"] or "")
    return bool(match) and (row["class_id"], match[1]) in covered


def active_rows(db):
    return db.execute("""SELECT a.*,c.course_code FROM assignments a JOIN classes c ON c.id=a.class_id
        WHERE a.last_seen=(SELECT observed_at FROM sync_runs ORDER BY id DESC LIMIT 1)
        ORDER BY a.due,c.course_code,a.title""").fetchall()


def daily_bounds(now, config):
    local = now.astimezone(WIB)
    today = datetime.combine(local.date(), time.fromisoformat(config.daily_time), WIB)
    previous = today if today <= now else today - timedelta(days=1)
    return previous, previous + timedelta(days=1)


def checkpoints(rows, config):
    times = set()
    for row in rows:
        due = date_value(row["due"])
        if row["status"] in RESOLVED or due is None:
            continue
        times.update((datetime.combine(due.date(), time.min, WIB),
                      due - timedelta(hours=config.emergency_hours),
                      due - timedelta(hours=config.critical_hours)))
    return sorted(times)
