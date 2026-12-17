"""Telegram screens and callbacks for Google Calendar scheduling (callback prefix `q`).

Taps only read state or enqueue a job; the calendar worker talks to Google. A tapped message is remembered in
`calendar_view`, and the worker re-renders it as the jobs progress, so the list shows real state without a tap.
"""
import time

from . import calendar_sync as cs
from .status_report import short
from .telegram_ui import button, class_key, find_class, home_row, paged, show, when

JOB_NAMES = {"all": "Scheduling all classes", "one": "Scheduling the class", "remove": "Removing the schedule",
             "reconcile": "Checking for schedule changes", "refresh": "Refreshing status", "alarmtest": "Creating the test trigger"}
REMINDER_LABEL = {10: "10 min", 15: "15 min", 30: "30 min", 60: "1 h", 120: "2 h", 1440: "1 day"}
CALENDAR_ROW = ("📆 Calendar setup", "m:g")


def usable(db):
    return cs.account(db)["status"] in ("ok", "transient")


def legend():
    return "⚪ not on calendar · 📆 on calendar · ⏰ with phone alarm · ❌ failed · 🔄 needs update"


def job_line(db):
    jobs = cs.active_jobs(db)
    if not jobs:
        return ""
    job = jobs[0]
    return f"⏳ {JOB_NAMES.get(job['kind'], 'Working')}" + (f" {job['progress']}" if job["progress"] else "…") + (
        f" (+{len(jobs) - 1} queued)" if len(jobs) > 1 else "")


def prefs_line(p):
    alarm = (f"{p['alarm_min']} min before" if cs.alarms_allowed(p) else
             f"{p['alarm_min']} min before (off until the phone test passes)")
    return f"Reminder: {p['reminder_min']} min before class · Phone alarm: {alarm}"


def classes_screen(db, now, page=0):
    plan = cs.plan(db, now)
    states = plan["states"]
    rows, page = paged(plan["events"], page, lambda e: button(
        f"{cs.GLYPH[states[cs.item_key(e)]]} {when(e['start'], now)} · {short(e['course'], 20)} · {e['label']}"[:60],
        f"e:{class_key(e)}"), "m:c")
    line, _ = cs.status_text(db, time.time())
    head = f"🎥 Virtual classes ({plan['total']})\nTimes are the last ones confirmed with BINUS."
    if plan["total"]:
        head += f"\n{plan['scheduled']} on your calendar · {plan['todo']} to add or update" + (
            f" · {plan['failed']} failed" if plan["failed"] else "")
        head += "\n" + legend()
    else:
        head += "\nNo upcoming classes."
    text = head + "\n" + line
    busy = job_line(db)
    if busy:
        text += "\n" + busy
    if usable(db):
        if plan["total"]:
            rows.append([button("📆 Schedule all", "q:p"), button("🔄 Refresh", "q:f")])
        rows.append([button("⚙️ Preferences", "q:s")])
    else:
        rows.append([button(*CALENDAR_ROW)])
    rows.append(home_row())
    return text, rows


def class_status(db, event, now):
    p, rows = cs.prefs(db), cs.items(db)
    key = cs.item_key(event)
    state = cs.state_of(rows.get(key), cs.desired(event, p, now), p)
    detail = rows[key]["detail"] if key in rows and rows[key]["state"] in ("failed", "missing") else ""
    text = f"{cs.GLYPH[state]} {cs.LABEL[state]}" + (f"\n{detail}" if detail else "")
    keys = []
    if usable(db):
        if state == cs.NOT_SCHEDULED:
            keys.append(button("📆 Schedule", f"q:o:{class_key(event)}"))
        elif state in (cs.FAILED, cs.NEEDS_UPDATE):
            keys.append(button("🔄 Retry" if state == cs.FAILED else "🔄 Update", f"q:o:{class_key(event)}"))
        if state != cs.NOT_SCHEDULED:
            keys.append(button("🗑 Remove schedule", f"q:x:{class_key(event)}"))
    return text, ([keys] if keys else [])


def preview(db, now):
    plan = cs.plan(db, now)
    p = cs.prefs(db)
    if not plan["total"]:
        return "No upcoming classes to add.", [[button("◀ Classes", "m:c:0")]]
    text = (f"📆 Add all upcoming classes to Google Calendar?\n{plan['total']} upcoming · {plan['scheduled']} already added\n"
            f"To add or update: {plan['todo']}" + (f" ({plan['failed']} failed earlier)" if plan["failed"] else "") +
            f"\n{prefs_line(p)}\nCalendar: BINUS Academic Schedule · Jakarta time")
    if not plan["todo"]:
        return text + "\nEverything is already up to date.", [[button("◀ Classes", "m:c:0")]]
    return text, [[button(f"✅ Confirm ({plan['todo']})", f"q:g:{plan['token']}"), button("Cancel", "m:c:0")]]


def prefs_screen(db, note=""):
    p = cs.prefs(db)
    text = ("⚙️ Reminder settings\n" + prefs_line(p) + "\nNew classes are added automatically: " + ("yes" if p["auto"] else "no") +
            (f"\n{note}" if note else ""))
    rows = [[button(("✓ " if p["reminder_min"] == m else "") + REMINDER_LABEL[m], f"q:r:{m}") for m in cs.REMINDER_CHOICES[:3]],
            [button(("✓ " if p["reminder_min"] == m else "") + REMINDER_LABEL[m], f"q:r:{m}") for m in cs.REMINDER_CHOICES[3:]],
            [button(("✓ " if p["alarm_min"] == m else "") + f"{m} min", f"q:a:{m}") for m in cs.ALARM_CHOICES],
            [button("Add new classes automatically: " + ("ON · tap to turn off" if p["auto"] else "OFF · tap to turn on"), f"q:u:{0 if p['auto'] else 1}")]]
    text += "\n\nFirst two rows: how long before class the calendar reminds you. Third row: when the phone alarm rings."
    if p["phone_test"] == "passed":
        rows.append([button("Phone alarm: " + ("ON · tap to turn off" if p["alarm_on"] else "OFF · tap to turn on"), f"q:l:{0 if p['alarm_on'] else 1}")])
    else:
        text += ("\nPhone alarms stay off until a test rings on your phone. Create the test, lock the phone, "
                 "then tell me what happened.")
        rows.append([button("🧪 Create phone test", "q:t")])
        rows.append([button("✅ It rang", "q:T:p"), button("❌ It did not ring", "q:T:f")])
    rows.append([button("◀ Classes", "m:c:0")])
    return text, rows


def needs_update_note(db, now):
    plan = cs.plan(db, now)
    stale = sum(1 for s in plan["states"].values() if s == cs.NEEDS_UPDATE)
    return f"{stale} class{'es' if stale != 1 else ''} on your calendar need updating. Open Classes and tap Schedule all." if stale else ""


def spec_for(data):
    """The screen a tapped button leaves on the message, or None when it is not a calendar-aware screen."""
    parts = (data or "").split(":")
    if parts[0] == "m" and parts[1:2] == ["c"]:
        return data
    if parts[0] == "e" and len(parts) == 2:
        return data
    if parts[0] == "q" and parts[1:2] in (["g"], ["f"]):
        return "m:c:0"
    if parts[0] == "q" and parts[1:2] in (["o"], ["x"]) and len(parts) == 3:
        return "e:" + parts[2]
    return None


def track(db, chat, mid, spec):
    with db:
        if spec and chat and mid:
            db.execute("UPDATE calendar_view SET chat=?,message_id=?,spec=?,digest='',edited=0,notice='' WHERE id=1", (chat, mid, spec))
        else:
            db.execute("UPDATE calendar_view SET chat=NULL,message_id=NULL,spec='',digest='',notice='' WHERE id=1")


def view(db):
    return db.execute("SELECT * FROM calendar_view WHERE id=1").fetchone()


def render_spec(db, spec, now, settings):
    from .telegram_ui import class_screen
    if spec.startswith("e:"):
        return class_screen(db, now, spec[2:])
    page = spec.split(":")[2] if spec.count(":") >= 2 and spec.split(":")[2].isdigit() else "0"
    return classes_screen(db, now, int(page))


def callback(db, bot, chat, mid, parts, now, settings):
    action = parts[1] if len(parts) > 1 else ""
    arg = parts[2] if len(parts) > 2 else ""
    if action == "p":
        text, rows = preview(db, now)
        return show(bot, chat, mid, text, rows)
    if action == "s":
        return show(bot, chat, mid, *prefs_screen(db))
    if action in ("r", "a", "u", "l") and arg.isdigit():
        key = {"r": "reminder_min", "a": "alarm_min", "u": "auto", "l": "alarm_on"}[action]
        value = int(arg)
        allowed = {"r": cs.REMINDER_CHOICES, "a": cs.ALARM_CHOICES, "u": (0, 1), "l": (0, 1)}[action]
        if value not in allowed or (action == "l" and value and cs.prefs(db)["phone_test"] != "passed"):
            return show(bot, chat, mid, *prefs_screen(db, "That option is not available."))
        cs.set_pref(db, key, value)
        return show(bot, chat, mid, *prefs_screen(db, needs_update_note(db, now)))
    if action == "T" and arg in ("p", "f"):
        cs.set_pref(db, "phone_test", "passed" if arg == "p" else "failed")
        if arg == "f":
            cs.set_pref(db, "alarm_on", 0)
        return show(bot, chat, mid, *prefs_screen(db, "Saved. The test rang, so phone alarms can be turned on. It does not guarantee every class rings."
                                                       if arg == "p" else "Saved. Phone alarms stay off."))
    if not usable(db):
        text, _ = cs.status_text(db)
        return show(bot, chat, mid, text + "\nAdd to Calendar links still work on each class.", [[button(*CALENDAR_ROW)], [button("◀ Classes", "m:c:0")]])
    if action == "g":
        plan = cs.plan(db, now)
        if arg != plan["token"]:
            return show(bot, chat, mid, "The classes or settings changed. Please review again.\n\n" + preview(db, now)[0], preview(db, now)[1])
        cs.enqueue(db, "all", "", chat, mid)
        return show(bot, chat, mid, *classes_screen(db, now))
    if action == "f":
        cs.enqueue(db, "refresh", "", chat, mid)
        return show(bot, chat, mid, *classes_screen(db, now))
    if action == "t":
        cs.enqueue(db, "alarmtest", "", chat, mid)
        return show(bot, chat, mid, *prefs_screen(db, "Creating a test alarm about 10 minutes from now in the BINUS Academic Schedule calendar. "
                                                       "Make sure that calendar syncs on your phone."))
    if action in ("o", "x"):
        event = find_class(db, now, arg)
        if not event:
            return show(bot, chat, mid, "That class is no longer upcoming.", [[button("◀ Classes", "m:c:0")], home_row()])
        cs.enqueue(db, "one" if action == "o" else "remove", cs.item_key(event), chat, mid)
        from .telegram_ui import class_screen
        return show(bot, chat, mid, *class_screen(db, now, arg))
    return None
