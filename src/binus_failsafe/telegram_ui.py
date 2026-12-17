"""Interactive Telegram dashboard: screens, keyboards and callback handling.

Browsing reads only the stored verified snapshot; no screen starts an LMS sync. Every update is handled
inside one database transaction per step and is ignored unless it comes from the paired owner's private chat.
"""

from datetime import datetime, timedelta
from hashlib import sha1
import sqlite3
import time
from urllib.parse import quote

from .discovery import WIB, date_value
from .priority import RESOLVED, active_rows, class_events, covered_attendance, is_covered_attendance, priority
from .settings import PORTALS, secure_host
from .status_report import age_text, counter_text, course_titles, human_size, report, short
from .telegram_api import Rejected, TelegramError, private_owner

PAGE = 5
SNOOZE = {"30": 30, "60": 60, "180": 180}
_requested = {"sync": 0.0}


# ---- formatting and small queries -------------------------------------------------------------------------

def button(text, data):
    assert len(data.encode()) <= 64, data
    return {"text": text, "callback_data": data}


def link_button(text, url):
    return {"text": text, "url": url}


def portal(url):
    return url if url and secure_host(url) in PORTALS else ""


def when(moment, now):
    day = (moment.date() - now.date()).days
    name = "Today" if day == 0 else "Tomorrow" if day == 1 else "Yesterday" if day == -1 else f"{moment:%a %d %b}"
    return f"{name} {moment:%H:%M}"


def remaining(moment, now):
    seconds = int((moment - now).total_seconds())
    sign = "overdue " if seconds < 0 else ""
    seconds = abs(seconds)
    if seconds >= 86400:
        return f"{sign}{seconds // 86400}d {seconds % 86400 // 3600}h"
    return f"{sign}{seconds // 3600}h {seconds % 3600 // 60}m"


def ago(delta):
    minutes = max(0, int(delta.total_seconds() // 60))
    return f"{minutes} min" if minutes < 90 else f"{minutes // 60} h" if minutes < 2880 else f"{minutes // 1440} d"


def latest_run(db):
    row = db.execute("SELECT observed_at FROM sync_runs ORDER BY id DESC LIMIT 1").fetchone()
    return date_value(row[0]) if row else None


def obligations(db, now, settings):
    """Unfinished dated obligations from the latest verified snapshot, earliest first."""
    covered = covered_attendance(class_events(db, now))
    names = course_titles(db)
    found = []
    for r in active_rows(db):
        due = date_value(r["due"])
        if r["status"] in RESOLVED or not due or (due > now and is_covered_attendance(r, covered)):
            continue
        found.append(dict(pk=r["pk"], due=due, course=r["course_code"], course_name=names.get(r["course_code"], r["course_code"]),
                          title=r["title"],
                          tier=priority(r, now, settings.schedule), status=r["raw_status"], row=r))
    return sorted(found, key=lambda o: o["due"])


def split(items, now):
    overdue = [o for o in items if o["due"] <= now]
    today = [o for o in items if o["due"] > now and o["due"].date() == now.date()]
    upcoming = [o for o in items if o["due"] > now]
    return overdue, today, upcoming


def assignment_url(db, pk):
    direct = db.execute("SELECT direct_url FROM assignment_views WHERE assignment_pk=?", (pk,)).fetchone()
    if direct and portal(direct[0]):
        return direct[0]
    row = db.execute("SELECT source_url FROM assignments WHERE pk=?", (pk,)).fetchone()
    return portal(row[0]) if row else ""


TIER_LABEL = {"critical": "Very urgent", "emergency": "Urgent", "high": "Soon", "approaching": "Coming up",
              "upcoming": "Not urgent", "expired": "Past due", "unverified": "Deadline not confirmed"}


def class_kind(event):
    return "Virtual class" if "virtual" in (event["mode"] or "").lower() else "Class"


def class_key(event):
    return sha1(event["key"].encode()).hexdigest()[:10]


def find_class(db, now, token):
    return next((e for e in class_events(db, now) if class_key(e) == token), None)


# ---- Google Calendar prefilled links (no account access, nothing stored) ------------------------------------

OFFSETS = {"deadline": ((60, "1 hour"), (180, "3 hours"), (1440, "1 day"), (2880, "2 days")),
           "class": ((10, "10 min"), (30, "30 min"), (60, "1 hour"), (1440, "1 day"))}


def calendar_link(title, start, end, details=""):
    """A Google Calendar 'create event' link in Asia/Jakarta. Opening it on the phone asks for a save."""
    stamp = lambda moment: moment.astimezone(WIB).strftime("%Y%m%dT%H%M%S")
    query = {"action": "TEMPLATE", "text": title[:150], "dates": f"{stamp(start)}/{stamp(end)}",
             "ctz": "Asia/Jakarta", "details": details[:500]}
    return "https://calendar.google.com/calendar/render?" + "&".join(f"{k}={quote(v, safe='/:')}" for k, v in query.items())


def deadline_event(db, pk, now, settings):
    """(title, start, end, details) of the deadline as a 30-minute event ending at the due time."""
    row = db.execute("""SELECT a.*,c.course_code FROM assignments a JOIN classes c ON c.id=a.class_id WHERE a.pk=?""", (pk,)).fetchone()
    due = date_value(row["due"]) if row else None
    if not due:
        return None
    link = assignment_url(db, pk)
    return (f"[BINUS] {row['title']} due", due - timedelta(minutes=30), due,
            f"{row['course_code']} \u00b7 deadline {due:%a %d %b %H:%M} WIB" + (f"\n{link}" if link else ""))


def class_event_entry(event):
    link = portal(event["source_url"])
    return (f"[BINUS] {event['course_code']} {event['label']} (virtual class)", event["start"], event["end"],
            f"{event['course']} \u00b7 virtual class" + (f"\n{link}" if link else ""))


def calendar_buttons(db, kind, ref, now, settings):
    """[Add to Calendar link, Set reminder callback] for a deadline pk or class token, or [] if undated."""
    if kind == "deadline":
        entry = deadline_event(db, int(ref), now, settings)
        code = f"r:d:{ref}"
    else:
        event = find_class(db, now, ref)
        entry = class_event_entry(event) if event else None
        code = f"r:e:{ref}"
    if not entry:
        return []
    return [link_button("📆 Add to Calendar", calendar_link(*entry)), button("⏰ Set reminder", code)]


DAY_CHOICES = (0, 1, 2, 3)
TIME_CHOICES = ("0700", "0800", "0900", "1200", "1800", "2000")


def reminder_link(entry, moment, back):
    link = calendar_link("⏰ " + entry[0], moment, moment + timedelta(minutes=15), entry[3])
    return (f"⏰ Reminder for {moment:%a %d %b %H:%M} WIB\nTap to save it in Google Calendar. "
            "It then alerts your phone even when the laptop is off.",
            [[link_button("📆 Save reminder", link)], [button("◀ Back", back)]])


def reminder_screen(db, kind, ref, minutes, now, settings, clock=None):
    """Offsets, then a guided custom time (day, then hour), then the link: a 15-minute calendar event."""
    letter = "d" if kind == "deadline" else "e"
    back = f"d:{ref}:u" if kind == "deadline" else f"e:{ref}"
    if kind == "deadline":
        entry = deadline_event(db, int(ref), now, settings)
        target = entry[2] if entry else None
    else:
        event = find_class(db, now, ref)
        entry = class_event_entry(event) if event else None
        target = entry[1] if entry else None
    if not entry:
        return "That item is no longer scheduled.", [[button("◀ Back", back)]]
    key = "deadline" if kind == "deadline" else "class"
    here = f"r:{letter}:{ref}"
    if minutes is None:
        rows = [[button(label, f"{here}:{m}") for m, label in OFFSETS[key][i:i + 2]] for i in range(0, 4, 2)]
        rows.append([button("✏️ Pick a day and time", f"{here}:c")])
        rows.append([button("◀ Back", back)])
        what = "before it is due" if kind == "deadline" else "before it starts"
        return f"⏰ Remind me {what}\n{entry[0]}\n{target:%a %d %b %H:%M} WIB", rows
    if minutes == "c":
        days = [(n, target - timedelta(days=n)) for n in DAY_CHOICES if (target - timedelta(days=n)).date() >= now.date()]
        rows = [[button("Same day" if n == 0 else f"{n} day{'s' if n > 1 else ''} before ({day:%a %d %b})", f"{here}:c{n}")]
                for n, day in days]
        rows.append([button("◀ Back", here)])
        sample = (target - timedelta(hours=2)).strftime("%Y-%m-%d %H:%M")
        typed = f"/remind {ref if kind == 'deadline' else 'class ' + ref} {sample}"
        return f"✏️ Which day?\n{entry[0]}\n{target:%a %d %b %H:%M} WIB\n\nOr type: {typed}", rows
    if minutes.startswith("c") and minutes[1:].isdigit():
        n = int(minutes[1:])
        day = (target - timedelta(days=n)).date()
        if clock is None:
            times = [t for t in TIME_CHOICES if datetime.combine(day, datetime.strptime(t, "%H%M").time(), WIB) > now
                     and datetime.combine(day, datetime.strptime(t, "%H%M").time(), WIB) < target]
            rows = [[button(f"{t[:2]}:{t[2:]}", f"{here}:{minutes}:{t}") for t in times[i:i + 3]] for i in range(0, len(times), 3)]
            rows.append([button("◀ Back", f"{here}:c")])
            note = "" if times else "\nNo preset time fits before it starts. Go back and pick another day."
            return f"🕐 What time on {day:%a %d %b}?{note}", rows
        if clock not in TIME_CHOICES:
            return "That time is not available.", [[button("◀ Back", f"{here}:c")]]
        moment = datetime.combine(day, datetime.strptime(clock, "%H%M").time(), WIB)
        if moment <= now or moment >= target:
            return "That time has passed or is after the item. Pick another.", [[button("◀ Back", f"{here}:{minutes}")]]
        return reminder_link(entry, moment, here)
    if not minutes.isdigit():
        return "That reminder time is not available.", [[button("◀ Back", here)]]
    moment = target - timedelta(minutes=int(minutes))
    if moment <= now:
        return "That time has already passed. Pick a shorter offset.", [[button("◀ Back", here)]]
    return reminder_link(entry, moment, back)


def calendar_status(db=None, now=None):
    """Google Calendar: connection, what is scheduled automatically and the reminder choice."""
    from . import calendar_sync as cs
    from .telegram_calendar import REMINDER_LABEL
    if db is None:
        return "📆 Google Calendar\nOpen Classes to add a class to your calendar."
    line, detail = cs.status_text(db)
    p = cs.prefs(db)
    lines = ["📆 Google Calendar", f"{'✅' if cs.account(db)['status'] == 'ok' else '⚠️'} {line}", detail]
    if cs.account(db)["status"] in ("ok", "transient"):
        plan = cs.plan(db, now or datetime.now(WIB))
        lines.append(f"🎥 Classes: {plan['scheduled']} of {plan['total']} on your calendar · new classes are added "
                     + ("automatically" if p["auto"] else "when you tap Schedule"))
        if plan["failed"]:
            lines.append(f"❌ {plan['failed']} could not be scheduled. Open Classes to retry.")
        events = db.execute("SELECT count(*) FROM calendar_items WHERE item_key LIKE 'deadline:%' "
                            "AND state NOT IN ('failed','missing')").fetchone()[0]
        lines.append("⏳ Deadlines: " + (f"{events} on your calendar · kept in step after each update" if p["deadlines"]
                                         else "not added to your calendar"))
        lines.append(f"⏰ Class reminder: {REMINDER_LABEL.get(p['reminder_min'], str(p['reminder_min']) + ' min')} before")
    elif "Add to Calendar" not in detail:
        lines.append("Add to Calendar links on each class and deadline still work.")
    return "\n".join(lines)


# ---- status ------------------------------------------------------------------------------------------------

def study_line(db):
    from .study_jobs import ACTIVE, snapshot
    batch = snapshot(db)
    if batch["state"] in ACTIVE:
        title = f" · {batch['current_title'][:40]}" if batch["current_title"] else ""
        return f"Study {batch['state'].lower()}: {batch['processed']} of {batch['total']} done{title}"
    return ""


def operation_line(db):
    control = db.execute("SELECT last_result FROM scheduler_state WHERE id=1").fetchone()
    parts = ["Updating from BINUS…" if control and control[0] == "running" else "", study_line(db)]
    return " · ".join(p for p in parts if p) or "Ready"


def health(db, now, detail=False):
    """One line for browsing screens; with detail=True, the lines that explain what is and is not current."""
    info = report(db, now)
    icon = {"ok": "✅", "none": "❌", "updating": "🔄"}.get(info["level"], "⚠️")
    line = f"{icon} {info['headline']}"
    return line + ("\n" + "\n".join(info["lines"]) if detail and info["lines"] else "")


# ---- screens: each returns (text, keyboard rows) ---------------------------------------------------------

HOME_BUTTONS = [
    [("📅 Today", "m:t"), ("⏳ Deadlines", "m:u:0")],
    [("🎥 Classes", "m:c:0"), ("📚 Courses", "m:k:0")],
    [("📖 Study", "m:s"), ("🩺 System", "m:y")],
    [("🔄 Sync now", "a:s"), ("📆 Calendar", "m:g")],
]


def home_row():
    return [button("🏠 Home", "m:h")]


def home(db, now, settings):
    items = obligations(db, now, settings)
    overdue, today, upcoming = split(items, now)
    events = class_events(db, now)
    todays = [e for e in events if e["start"].date() == now.date()]
    info = report(db, now)
    lines = [f"🎓 BINUS Fail-Safe · {now:%a %d %b %H:%M}", health(db, now)]
    if info["level"] not in ("ok", "none", "updating"):
        lines.append(info["lines"][0] + " Details: 🩺 System.")
    lines += ["", f"📅 Today: {len(today)} due · {len(todays)} class" + ("es" if len(todays) != 1 else ""),
              f"⏳ Upcoming: {len(upcoming)} deadline" + ("s" if len(upcoming) != 1 else "")]
    if overdue:
        lines.append(f"⚠️ Overdue: {len(overdue)}")
    lines.append("🎥 Next class: " + (f"{when(events[0]['start'], now)} · {short(events[0]['course'], 28)} ({events[0]['label']})"
                                      if events else "none scheduled"))
    lines += ["", operation_line(db)]
    rows = [[button(t, d) for t, d in row] for row in HOME_BUTTONS]
    if overdue:
        rows.insert(0, [button(f"⚠️ Overdue ({len(overdue)})", "m:o:0")])
    return "\n".join(lines), rows


def deadline_label(item, now):
    return f"{when(item['due'], now)} · {short(item['course_name'], 18)} · {item['title']}"[:60]


def paged(items, page, make_button, nav):
    pages = max(1, -(-len(items) // PAGE))
    page = min(max(page, 0), pages - 1)
    rows = [[make_button(item)] for item in items[page * PAGE:(page + 1) * PAGE]]
    if pages > 1:
        rows.append([button("◀", f"{nav}:{page - 1}") if page else button("·", f"{nav}:{page}"),
                     button(f"{page + 1}/{pages}", f"{nav}:{page}"),
                     button("▶", f"{nav}:{page + 1}") if page < pages - 1 else button("·", f"{nav}:{page}")])
    return rows, page


def deadlines(db, now, settings, page=0, overdue_only=False, today_only=False):
    items = obligations(db, now, settings)
    overdue, today, upcoming = split(items, now)
    shown, nav, title = ((overdue, "m:o", "⚠️ Overdue") if overdue_only else
                         (today, "m:t", "📅 Due today") if today_only else (upcoming, "m:u", "⏳ Upcoming deadlines"))
    code = {"m:o": "o", "m:t": "t", "m:u": "u"}[nav]
    rows, page = paged(shown, page, lambda o: button(deadline_label(o, now), f"d:{o['pk']}:{code}"), nav)
    text = f"{title} ({len(shown)})\n{health(db, now)}"
    if not shown:
        text += "\n" + ("No overdue items." if overdue_only else "Nothing due today." if today_only else "No upcoming deadlines.")
    if overdue_only is False and today_only is False and overdue:
        rows.append([button(f"⚠️ Overdue ({len(overdue)})", "m:o:0")])
    rows.append(home_row())
    return text, rows


def today(db, now, settings, page=0):
    """Today's unfinished deadlines and still-pending classes, in separate sections. Empty only when both are empty."""
    due = split(obligations(db, now, settings), now)[1]
    todays = [e for e in class_events(db, now) if e["start"].date() == now.date()]
    lines = [f"📅 Today · {now:%a %d %b}", health(db, now), "", f"⏳ Due today ({len(due)})"]
    if not due:
        lines.append("Nothing due today.")
    rows, page = paged(due, page, lambda o: button(deadline_label(o, now), f"d:{o['pk']}:t"), "m:t")
    lines += [f"{o['due']:%H:%M} · {short(o['course_name'], 30)} · {short(o['title'], 50)}"
              for o in due[page * PAGE:(page + 1) * PAGE]]
    lines += ["", f"🎥 Classes today ({len(todays)})"]
    if not todays:
        lines.append("No classes today.")
    for e in todays:
        lines.append(f"{e['start']:%H:%M}–{e['end']:%H:%M} · {short(e['course'], 30)} ({e['component']}) · {e['label']}"
                     f" · {class_kind(e)}")
        rows.append([button(f"🎥 {e['start']:%H:%M} · {short(e['course'], 22)} · {e['label']}"[:60], f"e:{class_key(e)}")])
    if todays:
        lines.append("Class times are the last ones confirmed with BINUS.")
    if not due and not todays:
        lines += ["", "Nothing due and no classes today."]
    rows.append(home_row())
    return "\n".join(lines)[:3900], rows


def classes(db, now, page=0):
    from .telegram_calendar import classes_screen
    return classes_screen(db, now, page)


def courses(db, now, page=0):
    latest = "(SELECT observed_at FROM sync_runs ORDER BY id DESC LIMIT 1)"
    found = db.execute(f"""SELECT DISTINCT k.course_code,c.title FROM classes k JOIN courses c
        ON (c.period_id,c.code)=(k.period_id,k.course_code) WHERE k.last_seen={latest} ORDER BY c.title""").fetchall()
    rows, page = paged(found, page, lambda c: button(short(c["title"], 40), f"k:{c['course_code']}"), "m:k")
    rows.append(home_row())
    return f"📚 Courses ({len(found)})\nTap a course for its deadlines and next class.", rows


def assignment_detail(db, pk, now, settings):
    row = db.execute("""SELECT a.*,c.course_code,co.title AS course FROM assignments a JOIN classes c ON c.id=a.class_id
        JOIN courses co ON (co.period_id,co.code)=(c.period_id,c.course_code) WHERE a.pk=?""", (pk,)).fetchone()
    if not row:
        return "That item is no longer in the verified snapshot.", []
    due = date_value(row["due"])
    tier = priority(row, now, settings.schedule)
    lines = [row["title"], row["course"],
             f"Due {due:%a %d %b %H:%M} WIB · {remaining(due, now)}" if due else "Deadline not confirmed",
             f"BINUS status: {row['raw_status']} · {TIER_LABEL.get(tier, tier)}",
             f"Last checked {when(date_value(row['last_seen']), now)}"]
    if row["instructions"]:
        lines += ["", row["instructions"][:700]]
    keys = []
    url = assignment_url(db, pk)
    if url:
        keys.append(link_button("🔗 Open assignment", url))
    cal = calendar_buttons(db, "deadline", str(pk), now, settings) if due and due > now else []
    return "\n".join(lines)[:3900], [r for r in (keys, cal) if r]


def class_detail(db, event, now):
    lines = [f"🎥 {event['course']} ({event['component']})", f"{class_kind(event)} · {event['label']}",
             f"{event['start']:%a %d %b %H:%M}–{event['end']:%H:%M} WIB · starts in {remaining(event['start'], now)}"
             if event["start"] > now else f"{event['start']:%a %d %b %H:%M}–{event['end']:%H:%M} WIB · in progress",
             f"Times confirmed with BINUS {when(date_value(event['verified_at']), now)}."]
    keys = [link_button("🔗 Open classroom", portal(event["source_url"]))] if portal(event["source_url"]) else []
    cal = calendar_buttons(db, "class", class_key(event), now, None)
    from .telegram_calendar import class_status
    status, schedule_rows = class_status(db, event, now)
    lines.append(status)
    return "\n".join(lines), [r for r in (keys, *schedule_rows, cal) if r]


def class_screen(db, now, token):
    event = find_class(db, now, token)
    if not event:
        return "That class is no longer scheduled.", [[button("◀ Classes", "m:c:0")], home_row()]
    text, keys = class_detail(db, event, now)
    return text, keys + [[button("◀ Classes", "m:c:0"), button("🏠 Home", "m:h")]]


def course_detail(db, code, now, settings):
    row = db.execute("""SELECT c.title FROM courses c JOIN classes k ON (k.period_id,k.course_code)=(c.period_id,c.code)
        WHERE k.course_code=? ORDER BY k.last_seen DESC LIMIT 1""", (code,)).fetchone()
    if not row:
        return "Course not found.", [home_row()]
    items = [o for o in obligations(db, now, settings) if o["course"] == code]
    events = [e for e in class_events(db, now) if e["course_code"] == code]
    lines = [f"📚 {row['title']}", f"⏳ Unfinished deadlines: {len(items)}",
             "🎥 Next class: " + (f"{when(events[0]['start'], now)} · {events[0]['label']}" if events else "none scheduled")]
    rows = [[button(deadline_label(o, now), f"d:{o['pk']}:k")] for o in items[:PAGE]]
    link = db.execute("SELECT source_url FROM classes WHERE course_code=? ORDER BY last_seen DESC LIMIT 1", (code,)).fetchone()
    if link and portal(link[0]):
        rows.append([link_button("🔗 Open course", link[0])])
    rows.append([button("◀ Courses", "m:k:0"), button("🏠 Home", "m:h")])
    return "\n".join(lines), rows


START_LABELS = {"all": "▶ Process All", "documents": "Documents", "slides": "Slides", "notes": "Lecture Notes",
                "videos": "Videos"}


def start_rows():
    """One row per start operation, mirroring the desktop Process buttons (Process All first)."""
    return [[button(START_LABELS["all"], "c:a:all")],
            [button(START_LABELS[k], "c:a:" + k) for k in ("documents", "slides")],
            [button(START_LABELS[k], "c:a:" + k) for k in ("notes", "videos")]]


def study_screen(db):
    from .study_jobs import ACTIVE, snapshot
    batch = snapshot(db)
    latest = "(SELECT observed_at FROM sync_runs ORDER BY id DESC LIMIT 1)"
    counts = dict(db.execute(f"""SELECT r.progress,count(*) FROM study_resources r JOIN classes k ON k.id=r.class_id
        WHERE k.last_seen={latest} GROUP BY r.progress""").fetchall())
    total = sum(counts.values())
    unfinished = counts.get('Not started', 0) + counts.get('In progress', 0)
    lines = ["📖 Study materials", f"{counts.get('Completed', 0)} of {total} completed in BINUS · {unfinished} unfinished"
             + (f" · {counts.get('Optional', 0)} optional" if counts.get('Optional') else "")]
    rows = []
    state = batch["state"]
    if state in ACTIVE:
        lines.append(f"{state}: {batch['processed']} of {batch['total']} processed, {batch['confirmed']} confirmed"
                     + (f"\nNow: {batch['current_title'][:60]}" if batch["current_title"] else "")
                     + (f"\n{batch['stage'][:80]}" if batch.get("stage") else ""))
        controls = [button("⏸ Pause", "c:p")] if state in ("Queued", "Running") else [button("▶ Resume", "c:r")]
        rows.append(controls + [button("✖ Cancel", "c:x:" + claim(db))])
    elif batch["total"]:
        lines.append(f"Last run {state.lower()}: {batch['confirmed']} of {batch['total']} confirmed"
                     + (f" · {batch['failed']} failed" if batch["failed"] else "")
                     + (f" · {batch['review']} need your review" if batch["review"] else ""))
        if batch["retryable"]:
            rows.append([button(f"↻ Retry failed ({batch['retryable']})", "c:f")])
    else:
        lines.append("Nothing processed yet. Process All marks unfinished materials as viewed in BINUS.")
    if state not in ACTIVE and not batch["pid"]:
        rows.extend(start_rows())
    rows.append([button("↻ Refresh", "m:s"), button("🏠 Home", "m:h")])
    return "\n".join(lines), rows


def claim(db):
    row = db.execute("SELECT token FROM study_worker_claim WHERE id=1").fetchone()
    return (row[0] if row else "none")[:8]


def cs_line(db):
    from . import calendar_sync as cs
    line, detail = cs.status_text(db)
    return f"📆 {line}" + ("" if line.endswith("connected") else f" · {detail}")


def system_screen(db, now, settings):
    from .scheduler import schedule
    from .telegram import transport_health
    info = report(db, now)
    control = db.execute("SELECT * FROM scheduler_state WHERE id=1").fetchone()
    reason, _, daily = schedule(db, now, settings.schedule)
    unconfirmed = db.execute("SELECT count(*) FROM telegram_outbox WHERE sent=2").fetchone()[0]
    level, telegram_label, telegram_detail = transport_health(db, now)
    lines = ["🩺 System", health(db, now, detail=True), ""]
    if info["level"] != "ok" and info["failures"]:
        lines += [counter_text(info), ""]
    lines.append(f"{'✅' if level == 'ok' else '⚠️'} Telegram: {telegram_label}" + ("" if level == "ok" else f" · {telegram_detail}"))
    if unconfirmed:
        lines.append(f"⚠️ {unconfirmed} message{'s' if unconfirmed != 1 else ''} may not have arrived. Check this chat.")
    lines.append(cs_line(db))
    lines.append("⏱ " + ("Automatic updates are OFF. Turn them on from the dashboard." if not control["enabled"] else
                          f"Next automatic update {when(daily, now)}" + (f" · overdue: {reason}" if reason else "")))
    lines.append(operation_line(db))
    return "\n".join(lines), [[button("🔄 Sync now", "a:s"), button("↻ Refresh", "m:y")],
                              [button("📄 Details", "m:z")], home_row()]


def failure_details(db, now):
    info = report(db, now)
    row = db.execute("SELECT * FROM sync_attempt_log ORDER BY id DESC LIMIT 1").fetchone()
    control = db.execute("SELECT * FROM scheduler_state WHERE id=1").fetchone()
    lines = ["📄 Update details", health(db, now, detail=True), counter_text(info)]
    if row:
        lines.append(f"Last attempt: {row['origin'].lower()}, {row['outcome']}, started {when(date_value(row['started']), now)}")
    errors = db.execute("""SELECT scope,reason FROM material_errors WHERE run_id=(SELECT max(id) FROM sync_runs) LIMIT 6""").fetchall()
    names = course_titles(db)
    lines += [f"• {short(names.get(e['scope'].split(' ')[0], e['scope']), 30)} ({e['scope'].split(' ')[-1]}): {e['reason']}" for e in errors]
    if control["retry_at"]:
        lines.append(f"Next automatic retry: {when(date_value(control['retry_at']), now)}")
    return "\n".join(lines)[:3800]


# ---- operations ---------------------------------------------------------------------------------------------

def request_sync(db, backend):
    """Ask the existing scheduler to run a read-only sync. Duplicates and running syncs are refused."""
    control = db.execute("SELECT * FROM scheduler_state WHERE id=1").fetchone()
    if not control["enabled"]:
        return "Automatic updates are turned off on the laptop, so no update was requested."
    if control["last_result"] == "running":
        return "An update is already running."
    if time.monotonic() - _requested["sync"] < 90:
        return "An update was just requested. Give it a minute."
    with db:
        db.execute("UPDATE scheduler_state SET needs_sync=1,retry_at=NULL WHERE id=1")
    _requested["sync"] = time.monotonic()
    backend("RunAcademic")
    return "Update requested. It only reads BINUS and starts within a few minutes if the laptop is on."


def study_start(db, scope):
    """Start a batch through the same request path as the desktop buttons; never a second or concurrent one."""
    from .study_jobs import ACTIVE, PROCESS_SCOPES, control, request
    action = next((name for name, value in PROCESS_SCOPES.items() if value == scope), None)
    if action is None:
        return "That option is not available."
    row = control(db)
    if row["state"] in ACTIVE or row["pid"] is not None:
        return "Something is already processing; nothing new was started."
    request(db, action)
    row = control(db)
    if row["state"] in ACTIVE:
        return f"{action} started."
    return f"{action} did not start. " + (row["detail"] or "No verified unfinished materials.")


def study_control(db, action, token=None):
    from .study_jobs import ACTIVE, control, request
    state = control(db)["state"]
    if action == "Cancel":
        if token != claim(db) or state not in ACTIVE:
            return "That run has already finished; nothing was cancelled."
    elif action == "Pause" and state not in ("Queued", "Running"):
        return "Nothing is running right now."
    elif action == "Resume" and state not in ("Paused", "Deferred"):
        return "Nothing is paused."
    request(db, action)
    return {"Pause": "Pausing after the current classroom.", "Resume": "Resuming.",
            "Cancel": "Cancelled. Items already confirmed in BINUS stay confirmed.", "Retry Failed": "Retrying failed items."}[action]


# ---- notification buttons --------------------------------------------------------------------------------

def note_for_event(db, event):
    if event.startswith("snooze:"):
        try:
            return db.execute("SELECT * FROM telegram_notes WHERE id=?", (int(event.split(":")[1]),)).fetchone()
        except (ValueError, IndexError):
            return None
    return db.execute("SELECT * FROM telegram_notes WHERE event=?", (event,)).fetchone()


def note_markup(db, note, now=None, mode="summary"):
    now = now or datetime.now(WIB)
    nid = note["id"]
    done = "✓ Acknowledged" if note["acked"] else "✓ Acknowledge"
    later = button("⏰ Remind me later", f"n:{nid}:l")
    ack = button(done, f"n:{nid}:a")
    detail = button("◀ Summary" if mode == "details" else "📄 Details", f"n:{nid}:{'b' if mode == 'details' else 'v'}")
    if note["kind"] == "deadline":
        url = assignment_url(db, int(note["ref"]))
        cal = calendar_buttons(db, "deadline", note["ref"], now, None)
        return [[detail] + ([link_button("🔗 Open assignment", url)] if url else []), [ack, later]] + ([cal] if cal else [])
    if note["kind"] == "class":
        event = find_class(db, now, class_key({"key": note["ref"]}))
        url = portal(event["source_url"]) if event else ""
        cal = calendar_buttons(db, "class", class_key({"key": note["ref"]}), now, None) if event else []
        return [([link_button("🔗 Open classroom", url)] if url else []) + [detail],
                [button("🗓 Schedule", f"n:{nid}:s"), ack, later]] + ([cal] if cal else [])
    if note["kind"] == "failure":
        return [[button("📄 Details" if mode != "details" else "◀ Summary", f"n:{nid}:{'b' if mode == 'details' else 'v'}"),
                 button("🩺 System", f"n:{nid}:y")], [button("🔄 Try again now", f"n:{nid}:r")]]
    return None


def markup_for_event(db, event, now=None):
    note = note_for_event(db, event)
    rows = note_markup(db, note, now) if note else None
    return {"inline_keyboard": rows} if rows else None


# ---- Telegram I/O ---------------------------------------------------------------------------------------------

def show(bot, chat, message_id, text, rows):
    """Edit the tapped message in place; if it cannot be edited, send a fresh one."""
    markup = {"inline_keyboard": rows}
    try:
        if message_id:
            return bot.call("editMessageText", chat_id=chat, message_id=message_id, text=text[:4000],
                            reply_markup=markup, link_preview_options={"is_disabled": True})
    except Rejected as exc:
        if "not modified" in exc.description:
            return None
    except TelegramError:
        raise
    return bot.call("sendMessage", chat_id=chat, text=text[:4000], reply_markup=markup,
                    link_preview_options={"is_disabled": True})


def send(bot, chat, text, rows):
    return show(bot, chat, None, text, rows)


def screen(db, now, settings, name, arg=""):
    """(text, rows) for a menu screen code."""
    page = int(arg) if arg.isdigit() else 0
    if name == "h":
        return home(db, now, settings)
    if name == "t":
        return today(db, now, settings, page)
    if name == "u":
        return deadlines(db, now, settings, page)
    if name == "o":
        return deadlines(db, now, settings, page, overdue_only=True)
    if name == "c":
        return classes(db, now, page)
    if name == "k":
        return courses(db, now, page)
    if name == "s":
        return study_screen(db)
    if name == "z":
        return failure_details(db, now), [[button("◀ System", "m:y"), button("🏠 Home", "m:h")]]
    if name == "g":
        return calendar_status(db, now), [[button("🎥 Classes", "m:c:0"), button("⚙️ Reminder settings", "q:s")], home_row()]
    return system_screen(db, now, settings)


COMMANDS = {"/start": "h", "/menu": "h", "/dashboard": "h", "/status": "y", "/today": "t", "/upcoming": "u",
            "/overdue": "o", "/calendar": "g", "/classes": "c", "/courses": "k", "/study": "s"}


def shows_study(data):
    """True when this callback leaves the Study dashboard on the message (not a confirmation or another page)."""
    parts = (data or "").split(":")
    if parts[0] == "m":
        return parts[1:2] == ["s"]
    return parts[0] == "c" and parts[1:2] in (["p"], ["r"], ["f"], ["X"], ["A"])


def handle_callback(db, bot, query, owner, settings, now, backend):
    """Dispatch a button press, then keep the live-dashboard tracker pointing only at a message that shows Study."""
    result = callback(db, bot, query, owner, settings, now, backend)
    message = query.get("message", {})
    chat, mid = message.get("chat", {}).get("id"), message.get("message_id")
    if isinstance(result, dict) and result.get("message_id"):
        mid = result["message_id"]  # The edit fell back to a fresh message.
    if chat and mid:
        from . import study_sync
        try:
            if shows_study(query.get("data")):
                study_sync.track(db, chat, mid, *study_screen(db))
            else:
                study_sync.untrack(db, mid)
            from .telegram_calendar import spec_for, track as track_calendar
            track_calendar(db, chat, mid, spec_for(query.get("data")))
        except sqlite3.Error:
            pass  # Tracking is best effort; the button action itself already succeeded.
    return result


def callback(db, bot, query, owner, settings, now, backend):
    message = query.get("message", {})
    chat, mid = message.get("chat", {}).get("id"), message.get("message_id")
    try:
        bot.call("answerCallbackQuery", callback_query_id=query["id"])
    except TelegramError:
        pass  # Late or repeated queries cannot be answered; the action below is still idempotent.
    parts = (query.get("data") or "").split(":")
    kind = parts[0]
    if kind == "m" and len(parts) >= 2:
        text, rows = screen(db, now, settings, parts[1], parts[2] if len(parts) > 2 else "")
        return show(bot, chat, mid, text, rows)
    if kind == "d" and len(parts) >= 3 and parts[1].isdigit():
        text, keys = assignment_detail(db, int(parts[1]), now, settings)
        back = {"u": "m:u:0", "t": "m:t:0", "o": "m:o:0", "k": "m:k:0"}.get(parts[2], "m:h")
        return show(bot, chat, mid, text, keys + [[button("◀ Back", back), button("🏠 Home", "m:h")]])
    if kind == "e" and len(parts) == 2:
        return show(bot, chat, mid, *class_screen(db, now, parts[1]))
    if kind == "q":
        from .telegram_calendar import callback as calendar_callback
        return calendar_callback(db, bot, chat, mid, parts, now, settings)
    if kind == "k" and len(parts) == 2:
        text, rows = course_detail(db, parts[1], now, settings)
        return show(bot, chat, mid, text, rows)
    if kind == "r" and len(parts) >= 3:
        what = "deadline" if parts[1] == "d" else "class"
        minutes = parts[3] if len(parts) > 3 else None
        clock = parts[4] if len(parts) > 4 else None
        text, rows = reminder_screen(db, what, parts[2], minutes, now, settings, clock)
        return show(bot, chat, mid, text, rows)
    if kind == "a" and parts[1:] == ["s"]:
        result = request_sync(db, backend)
        text, rows = system_screen(db, now, settings)
        return show(bot, chat, mid, result + "\n\n" + text, rows)
    if kind == "c" and len(parts) >= 2:
        return study_callback(db, bot, chat, mid, parts, now, settings)
    if kind == "n" and len(parts) == 3 and parts[1].isdigit():
        return note_callback(db, bot, chat, mid, query, int(parts[1]), parts[2], owner, settings, now, backend)
    return None


def study_callback(db, bot, chat, mid, parts, now, settings):
    action = parts[1]
    if action == "x" and len(parts) == 3:  # ask to confirm, bound to the current batch
        if parts[2] != claim(db):
            result = "That run has already finished; nothing was cancelled."
            text, rows = study_screen(db)
            return show(bot, chat, mid, result + "\n\n" + text, rows)
        return show(bot, chat, mid, "Cancel processing? Items already confirmed in BINUS stay confirmed.",
                    [[button("Yes, cancel", "c:X:" + parts[2]), button("No, keep going", "m:s")]])
    if action == "a" and len(parts) == 3 and parts[2] in START_LABELS:  # ask before starting a batch
        from .study_jobs import ACTIVE, control
        row = control(db)
        if row["state"] in ACTIVE or row["pid"] is not None:
            text, rows = study_screen(db)
            return show(bot, chat, mid, "Something is already processing; nothing new was started."+"\n\n"+text, rows)
        name = "all verified unfinished materials" if parts[2] == "all" else f"unfinished {START_LABELS[parts[2]].lower()}"
        return show(bot, chat, mid, f"Start processing {name}? BINUS will record them as viewed.",
                    [[button("Yes, start", "c:A:" + parts[2]), button("No", "m:s")]])
    if action == "A" and len(parts) == 3 and parts[2] in START_LABELS:
        result = study_start(db, parts[2])
    elif action == "X" and len(parts) == 3:
        result = study_control(db, "Cancel", parts[2])
    elif action in ("p", "r", "f"):
        result = study_control(db, {"p": "Pause", "r": "Resume", "f": "Retry Failed"}[action])
    else:
        return None
    text, rows = study_screen(db)
    return show(bot, chat, mid, result + "\n\n" + text, rows)


def note_callback(db, bot, chat, mid, query, nid, action, owner, settings, now, backend):
    note = db.execute("SELECT * FROM telegram_notes WHERE id=?", (nid,)).fetchone()
    if not note:
        return None
    body = (query.get("message") or {}).get("text") or ""
    if action == "a":
        with db:
            db.execute("UPDATE telegram_notes SET acked=1,snooze_until=NULL WHERE id=?", (nid,))
        note = db.execute("SELECT * FROM telegram_notes WHERE id=?", (nid,)).fetchone()
        text = body if "✓ Acknowledged" in body else body + "\n✓ Acknowledged. Later deadline and class reminders still arrive."
        return show(bot, chat, mid, text, note_markup(db, note, now) or [])
    if action == "l":
        return show(bot, chat, mid, body, [[button("30 min", f"n:{nid}:l30"), button("1 hour", f"n:{nid}:l60"),
                                            button("3 hours", f"n:{nid}:l180")], [button("◀ Back", f"n:{nid}:b")]])
    if action.startswith("l") and action[1:] in SNOOZE:
        until = int(now.timestamp()) + SNOOZE[action[1:]] * 60
        with db:  # One row per note, so a double tap never creates two reminders.
            db.execute("UPDATE telegram_notes SET snooze_until=?,acked=0 WHERE id=?", (until, nid))
        stamp = datetime.fromtimestamp(until, WIB)
        base = body.split("\n⏰ Reminder set")[0]
        return show(bot, chat, mid, base + f"\n⏰ Reminder set for about {stamp:%H:%M} WIB (checked every 5 minutes).",
                    note_markup(db, note, now) or [])
    if action in ("v", "b"):
        if action == "b":
            row = db.execute("SELECT body FROM telegram_outbox WHERE event=?", (note["event"],)).fetchone()
            return show(bot, chat, mid, row[0] if row else body, note_markup(db, note, now) or [])
        if note["kind"] == "deadline":
            text = assignment_detail(db, int(note["ref"]), now, settings)[0]
        elif note["kind"] == "class":
            event = find_class(db, now, class_key({"key": note["ref"]}))
            text = class_detail(db, event, now)[0] if event else "That class is no longer scheduled."
        else:
            text = failure_details(db, now)
        return show(bot, chat, mid, text, note_markup(db, note, now, "details") or [])
    if action == "s":
        text, rows = classes(db, now)
        return send(bot, chat, text, rows)
    if action == "y":
        text, rows = system_screen(db, now, settings)
        return send(bot, chat, text, rows)
    if action == "r":
        result = request_sync(db, backend)
        return show(bot, chat, mid, body.split("\n↻ ")[0] + f"\n↻ {result}", note_markup(db, note, now) or [])
    return None


def handle_message(db, bot, message, settings, now, backend):
    words = (message.get("text") or "").split()
    if not words:
        return None
    if not words[0].startswith("/"):
        return None          # free text is ignored; only commands and buttons are handled
    command = words[0].split("@")[0]
    chat = message["chat"]["id"]
    if command == "/sync":
        result = request_sync(db, backend)
        text, rows = system_screen(db, now, settings)
        return send(bot, chat, result + "\n\n" + text, rows)
    if command == "/remind":
        return send(bot, chat, *remind_command(db, words[1:], now, settings))
    if command == "/storage":
        from .materials import managed_size
        from .database import data_root
        return send(bot, chat, f"💾 Saved study files use {human_size(managed_size(data_root(db)))} on this laptop.", [home_row()])
    if command in COMMANDS:
        text, rows = screen(db, now, settings, COMMANDS[command])
        sent = send(bot, chat, text, rows)
        if COMMANDS[command] == "s" and isinstance(sent, dict) and sent.get("message_id"):
            from . import study_sync
            study_sync.track(db, chat, sent["message_id"], text, rows)
        return sent
    from .telegram import HELP
    return send(bot, chat, "Commands\n" + HELP + "\n\nMost things are one tap away in /menu.", [home_row()])


def remind_command(db, args, now, settings):
    """/remind <deadline number> YYYY-MM-DD HH:MM  or  /remind class <token> YYYY-MM-DD HH:MM"""
    usage = ("To set a reminder, open a deadline or class and tap ⏰ Set reminder. "
             "Typing works too: /remind <number> <YYYY-MM-DD> <HH:MM> in Jakarta time. "
             "The number is shown after you tap Pick a day and time.", [home_row()])
    try:
        if args and args[0] == "class":
            kind, ref, rest = "class", args[1], args[2:]
        else:
            kind, ref, rest = "deadline", args[0], args[1:]
            int(ref)
        when = datetime.strptime(" ".join(rest[:2]), "%Y-%m-%d %H:%M").replace(tzinfo=WIB)
    except (IndexError, ValueError):
        return usage
    entry = (deadline_event(db, int(ref), now, settings) if kind == "deadline"
             else (lambda e: class_event_entry(e) if e else None)(find_class(db, now, ref)))
    if not entry:
        return "That item is no longer upcoming.", [home_row()]
    if when <= now:
        return "That time has already passed. Choose a later time.", [home_row()]
    link = calendar_link("⏰ " + entry[0], when, when + timedelta(minutes=15), entry[3])
    return (f"⏰ Reminder for {when:%a %d %b %H:%M} WIB\nTap to save it in Google Calendar.",
            [[link_button("📆 Save reminder", link)], [home_row()[0]]])


def handle_update(db, bot, update, current, settings, now, backend):
    """Run one update. Duplicates and everyone except the paired owner's private chat are ignored."""
    uid = update["update_id"]
    query = update.get("callback_query")
    msg = (query or {}).get("message", {}) if query else update.get("message", {})
    sender = (query or msg).get("from", {})
    with db:
        db.execute("BEGIN IMMEDIATE")
        if not db.execute("INSERT OR IGNORE INTO telegram_updates VALUES(?,?)", (uid, int(now.timestamp()))).rowcount:
            return None
        db.execute("UPDATE telegram_account SET offset=? WHERE id=1", (uid + 1,))
    if private_owner(sender, msg.get("chat", {})) != current["owner"]:
        return None
    if query:
        return handle_callback(db, bot, query, current["owner"], settings, now, backend)
    return handle_message(db, bot, msg, settings, now, backend)
