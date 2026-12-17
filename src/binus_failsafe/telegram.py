"""Short Telegram-only worker. Academic data comes from the verified SQLite snapshot."""

from datetime import datetime, timedelta
import json
import sqlite3
import time

from .database import data_root
from .discovery import WIB, date_value
from .priority import (INCOMPLETE, RESOLVED, active_rows, class_events, daily_bounds, covered_attendance, is_covered_attendance,
                       priority)
from .scheduler import native
from .settings import PORTALS, ROOT, secure_host
from .telegram_api import Bot, Rejected, TelegramAuthError, TelegramError, credential


def account(db):
    return db.execute("SELECT * FROM telegram_account WHERE id=1").fetchone()


def queue(db, key, body, kind=None, ref=""):
    """Queue one message. A `kind` ("deadline", "class", "failure") gives it the interactive buttons."""
    db.execute("""INSERT INTO telegram_outbox(event,body) VALUES(?,?) ON CONFLICT(event)
               DO UPDATE SET body=excluded.body WHERE telegram_outbox.sent=0""", (key, body[:3950]))
    if kind:
        db.execute("INSERT OR IGNORE INTO telegram_notes(event,kind,ref) VALUES(?,?,?)", (key, kind, ref))


LISTENER_STALE = 150  # seconds; the listener beats at least every ~55 s while long polling


def live_listener(db, now=None):
    """True while a live listener process owns getUpdates (pid and birth match, recent heartbeat)."""
    row = db.execute("SELECT * FROM telegram_listener WHERE id=1").fetchone()
    if not row or row["pid"] is None:
        return False
    stamp = (now or datetime.now(WIB)).timestamp()
    if not 0 <= stamp - (row["beat"] or 0) <= LISTENER_STALE:
        return False
    try:
        import psutil
        if psutil.Process(row["pid"]).create_time() == row["birth"]:
            return row
    except Exception:
        return False


def listener_alive(db, now=None):
    return bool(live_listener(db, now))


TRANSPORT_LOG = ROOT / "logs" / "telegram-transport-errors.log"
TRANSPORT_LOG_LINES = 50      # the diagnostic file keeps only the newest entries
RECORD_ATTEMPTS = 2           # one retry for a locked database; each attempt waits at most the connection timeout
RECORD_PAUSE = 0.2
RECORD_FAILURE_WINDOW = 600   # seconds a recording failure stays visible in the health reading


def note_record_failure(source, now, error):
    """Append a bounded diagnostic line. Never raises: diagnostics must not end a polling process."""
    try:
        TRANSPORT_LOG.parent.mkdir(parents=True, exist_ok=True)
        try:
            lines = TRANSPORT_LOG.read_text(encoding="utf-8").splitlines()[-(TRANSPORT_LOG_LINES - 1):]
        except OSError:
            lines = []
        lines.append(json.dumps({"at": now.timestamp(), "source": source, "error": type(error).__name__,
                                 "detail": str(error)[:120]}))
        TRANSPORT_LOG.write_text("\n".join(lines) + "\n", encoding="utf-8")
    except OSError:
        pass


def last_record_failure():
    """Epoch seconds of the newest recording failure, or None."""
    try:
        lines = TRANSPORT_LOG.read_text(encoding="utf-8").splitlines()
        return float(json.loads(lines[-1])["at"]) if lines else None
    except (OSError, ValueError, KeyError, TypeError):
        return None


def record_transport(db, source, bot, now, error=None, *, birth=None, sleep=time.sleep):
    """Store one transport observation and return True, or return False when SQLite refuses.

    Health recording is diagnostic. A SQLite failure (locked, unavailable, full) retries once for a locked
    database, then leaves a diagnostic line and returns False so polling carries on. Nothing is stored in that
    case, so the health reading ages to stale instead of reporting an unobserved success. Only sqlite3 errors
    are absorbed; programming errors still propagate.
    """
    outcome = "ok" if error is None else "auth" if isinstance(error, TelegramAuthError) else "failed"
    failure = None
    for attempt in range(RECORD_ATTEMPTS):
        try:
            with db:
                db.execute("""INSERT INTO telegram_transport(source,bot,birth,observed,outcome) VALUES(?,?,?,?,?)
                    ON CONFLICT(source) DO UPDATE SET bot=excluded.bot,birth=excluded.birth,
                    observed=excluded.observed,outcome=excluded.outcome""", (source, bot, birth, now.timestamp(), outcome))
            return True
        except sqlite3.Error as exc:
            failure = exc
            if attempt + 1 < RECORD_ATTEMPTS and any(word in str(exc).lower() for word in ("locked", "busy")):
                sleep(RECORD_PAUSE)
                continue
            break
    note_record_failure(source, now, failure)
    return False


def transport_health(db, now):
    """Report incoming API evidence independently of process liveness and delivery receipts.

    An unreadable evidence table is a warning, never a healthy reading."""
    try:
        return read_transport_health(db, now)
    except sqlite3.Error as exc:
        return "warn", "Status unavailable", f"Database error: {type(exc).__name__}."


def read_transport_health(db, now):
    paired = account(db)
    if not paired:
        return "warn", "Not set up", "Pair your private bot in the dashboard under Tools → Telegram."
    listener = live_listener(db, now)
    source = "listener" if listener else "poll"
    rows = {row["source"]: row for row in db.execute("SELECT * FROM telegram_transport WHERE bot=?", (paired["bot"],))}
    poll = rows.get(source)
    if listener and poll and poll["birth"] != listener["birth"]:
        poll = None
    stamp = now.timestamp()
    interval = paired["poll_seconds"] or 300
    poll_limit = LISTENER_STALE if listener else interval + 90
    detail = "Always-on connection active." if listener else "Always-on connection is off; checking every few minutes instead."
    recent = poll and 0 <= stamp - poll["observed"] <= poll_limit
    latest = max((row for row in rows.values() if row["observed"] <= stamp),
                 key=lambda row: (row["observed"], row["outcome"] == "auth"), default=None)
    if (recent and poll["outcome"] == "auth") or (latest and latest["outcome"] == "auth"):
        return "bad", "Bot sign-in failed", "Check the saved bot credential on the laptop."
    delivery = rows.get("delivery")
    if delivery and delivery["outcome"] == "failed" and 0 <= stamp - delivery["observed"] <= interval + 90:
        return "warn", "Messages not delivered", "Telegram refused or missed a message. It will retry automatically."
    unconfirmed = db.execute("SELECT count(*) FROM telegram_outbox WHERE sent=2").fetchone()[0]
    if unconfirmed:
        return "warn", f"{unconfirmed} message{'s' if unconfirmed != 1 else ''} unconfirmed", "Check this chat to see whether they arrived."
    failed_at = last_record_failure()
    newest = max((row["observed"] for row in rows.values()), default=0)
    if failed_at and failed_at > newest and 0 <= stamp - failed_at <= RECORD_FAILURE_WINDOW:
        return "warn", "Status recording problem", "Telegram still works. Details: logs/telegram-transport-errors.log."
    if recent:
        if poll["outcome"] == "ok":
            return "ok", "Connected", detail
        return "warn", "Connection problem", detail
    if poll:
        return "warn", "No recent contact", detail
    if not listener and "listener" in rows:
        return "warn", "Reconnecting", "Waiting for the next scheduled check."
    return "warn", "Starting up", detail


def update_offset(db, current, now):
    """Telegram can restart update numbering after a week without updates. Start over instead of waiting for ids that never come."""
    last = db.execute("SELECT max(processed) FROM telegram_updates").fetchone()[0]
    if last and now.timestamp() - last > 6 * 86400:
        with db:
            db.execute("DELETE FROM telegram_updates")
            db.execute("UPDATE telegram_account SET offset=0 WHERE id=1")
        return 0
    return current["offset"]


def snooze_due(db, rows, events, now):
    """Queue a fresh reminder for each snoozed note whose time has come and whose subject is still current."""
    stamp = int(now.timestamp())
    due = {r["pk"]: r for r in rows}
    live = {e["key"]: e for e in events}
    for note in db.execute("SELECT * FROM telegram_notes WHERE snooze_until IS NOT NULL AND snooze_until<=? AND acked=0",
                           (stamp,)).fetchall():
        text = None
        if note["kind"] == "deadline":
            r = due.get(int(note["ref"]))
            when = date_value(r["due"]) if r else None
            if r and r["status"] not in RESOLVED and when and when > now:
                minutes = int((when - now).total_seconds() // 60)
                left = f"{minutes // 60} h {minutes % 60} min" if minutes >= 60 else f"{minutes} min"
                text = (f"\u23f0 Reminder \u00b7 {r['title']}\nDue {when:%a %d %b %H:%M} WIB \u00b7 in {left}"
                        f"\nBINUS status: {r['raw_status']}")
        elif note["kind"] == "class":
            event = live.get(note["ref"])
            if event and event["start"] > now:
                text = "\u23f0 " + class_reminder(event, now)
        else:
            old = db.execute("SELECT body FROM telegram_outbox WHERE event=?", (note["event"],)).fetchone()
            text = "\u23f0 Reminder\n" + old[0] if old else None
        if text:
            queue(db, f"snooze:{note['id']}:{note['snoozes']}", text)
        db.execute("UPDATE telegram_notes SET snooze_until=NULL,snoozes=snoozes+1 WHERE id=?", (note["id"],))


CLASS_STAGES = (("ten", timedelta(minutes=10)), ("hour", timedelta(minutes=60)), ("day", timedelta(hours=24)))


def class_stage(start, now):
    """The reminder that is current for a class starting at `start`: ten minutes, an hour or a day before."""
    remaining = start - now
    return next((name for name, span in CLASS_STAGES if remaining <= span), None)


def retire_obsolete(db, now):
    """Drop unsent notes about earlier days so a returning laptop does not replay history."""
    today = now.date()
    for prefix in ("daily", "failure", "partial", "storage", "storage-hard"):
        for (event,) in db.execute("SELECT event FROM telegram_outbox WHERE sent=0 AND event LIKE ?", (prefix + ":%",)).fetchall():
            try:
                day = datetime.strptime(event.split(":")[1][:10], "%Y-%m-%d").date()
            except (IndexError, ValueError):
                continue
            if day < today - (timedelta(days=0) if prefix == "daily" else timedelta(days=1)):
                db.execute("DELETE FROM telegram_outbox WHERE event=?", (event,))


def failure_notice(exc, attempt, verified):
    """(kind, message) for a failed sync, so a sign-in problem, a network problem and an unconfirmed session read differently."""
    text = str(exc).lower()
    if "login_required" in text or "login_cancelled" in text:
        kind, message = "auth", "⚠️ BINUS needs you to sign in again. Run binus.ps1 auth on the laptop. Deadlines will not update until you do."
    elif "access_denied" in text:
        kind, message = "denied", "⚠️ BINUS denied access to the signed-in account. Check the account on the laptop."
    elif ("connection_or_service_error" in text or "net::" in text or isinstance(exc, OSError)):
        kind, message = "network", "⚠️ Could not reach BINUS (network or BINUS problem). Retrying automatically."
    elif "unverified" in text:
        kind, message = "unverified", ("⚠️ Could not confirm the BINUS sign-in. Retrying automatically. "
                                       "If this repeats, run binus.ps1 auth-check on the laptop.")
    elif "timeout" in text and "exceeded" in text:
        # A page operation timed out. BINUS may well be reachable, so the message must not claim otherwise.
        kind, message = "navigation", ("⚠️ A BINUS page did not respond as expected (a page operation timed out). "
                                       "Your network and sign-in may be fine. Retrying automatically.")
    elif type(exc).__module__.startswith("playwright"):
        kind, message = "browser", "⚠️ The browser hit an unexpected error while reading BINUS. Retrying automatically."
    else:
        kind, message = "other", "⚠️ The BINUS update failed. Check the laptop for details."
    message += f" Attempt {attempt}."
    if verified:
        message += f" Deadlines shown are still those last verified {verified}."
    if attempt >= 3:
        message += " Repeated failure: the data may be out of date."
    return kind, message


def partial_notice(verified_at, errors, attempt, names=()):
    """A partial sync read the assessments but not every classroom page. Say which part is current."""
    stamp = date_value(verified_at) if verified_at else None
    when = f"{stamp:%d %b %H:%M} WIB" if stamp else "this run"
    which = f" ({', '.join(names[:3])}{' and more' if len(names) > 3 else ''})" if names else ""
    return (f"⚠️ Partly updated. Deadlines were verified at {when} and are current. "
            f"{errors} classroom page{'s' if errors != 1 else ''} could not be read{which}, so some classroom materials "
            f"may be missing or out of date. Retrying automatically (attempt {attempt}). "
            "No action needed unless this continues for days.")


def class_line(event):
    kind = "Virtual class" if "virtual" in (event["mode"] or "").lower() else "Class"
    return (f"🎥 {event['start']:%a %d %b %H:%M}\u2013{event['end']:%H:%M} \u00b7 {event['course']} "
            f"({event['component']}) \u00b7 {event['label']} \u00b7 {kind}")


def class_reminder(event, now):
    minutes = max(1, int((event["start"] - now).total_seconds() // 60))
    wait = f"{minutes} min" if minutes < 120 else f"{minutes // 60} h"
    kind = "Virtual class" if "virtual" in (event["mode"] or "").lower() else "Class"
    return (f"🎥 {kind} starts in {wait}\n{event['course']} ({event['component']})\n"
            f"{event['label']} \u00b7 {event['start']:%a %d %b %H:%M}\u2013{event['end']:%H:%M} WIB\n"
            f"Times confirmed with BINUS {date_value(event['verified_at']):%d %b %H:%M}.")


def summary(db, now, settings, command):
    rows = active_rows(db)
    if command == "/courses":
        return "\n".join(sorted({r[0] for r in db.execute("""SELECT DISTINCT title FROM courses JOIN classes
            ON courses.code=classes.course_code AND courses.period_id=classes.period_id
            WHERE last_seen=(SELECT observed_at FROM sync_runs ORDER BY id DESC LIMIT 1)""")})) or "No verified courses."
    if command == "/storage":
        from .materials import managed_size
        from .status_report import human_size
        return f"Saved study files use {human_size(managed_size(data_root(db)))} across all semesters."
    if command == "/status":
        result = db.execute("SELECT last_result,last_finished FROM scheduler_state").fetchone()
        from .status_report import report
        info = report(db, now)
        return info["headline"] + "".join("\n" + line for line in info["lines"]) + f"\n{len(rows)} assessments tracked."
    items = []
    from .status_report import course_titles
    names = course_titles(db)
    covered = covered_attendance(class_events(db, now))
    for r in rows:
        due = date_value(r["due"])
        if r["status"] in RESOLVED or not due or (due > now and is_covered_attendance(r, covered)):
            continue
        if command == "/today" and due.date() != now.date():
            continue
        if command == "/overdue":
            if due > now:
                continue
            seen = date_value(r["last_seen"])
            label = "overdue" if seen and seen >= due and r["status"] in INCOMPLETE else "check BINUS for status"
            items.append(f"{due:%a %d %b %H:%M} · {names.get(r['course_code'], r['course_code'])} · {r['title']} · {label}")
            continue
        if command != "/today" and due <= now:
            continue
        items.append(f"⏳ {due:%a %d %b %H:%M} · {names.get(r['course_code'], r['course_code'])} · {r['title']}")
    if command in ("/today", "/upcoming"):
        horizon = now.date() if command == "/today" else None
        classes = [class_line(e) for e in class_events(db, now) if horizon is None or e["start"].date() == horizon]
        items = classes + items
    empty = {"/today": "Nothing due or scheduled today.", "/upcoming": "No upcoming deadlines.", "/overdue": "Nothing overdue."}
    return "\n".join(items)[:3850] or empty.get(command, "Nothing to show.")


OVERDUE_LISTED = 5


def overdue_block(db, now):
    """Overdue, unresolved assessments for the daily summary, by what BINUS itself shows.

    Open: BINUS shows the item's window still open. Check: BINUS does not say whether it still accepts work, so
    the owner must look in the LMS. Closed or restricted items are only counted, never listed as tasks."""
    ACTIONABLE, CLOSED = "open", "closed"
    windows = {(w["class_id"], w["session_id"]): (w["state"], date_value(w["end_at"]))
               for w in db.execute("SELECT class_id,session_id,state,end_at FROM session_availability")}
    groups = {ACTIONABLE: [], CLOSED: [], "unknown": []}
    from .status_report import course_titles
    names = course_titles(db)
    for r in active_rows(db):
        due = date_value(r["due"])
        if r["status"] in RESOLVED or not due or due > now:
            continue
        # A deadline or an incomplete status never proves that BINUS still accepts work: only BINUS's own
        # restricted flag or session window decides.
        window, end = windows.get((r["class_id"], r["session_id"]), (None, None))
        if r["restricted"] or window == "Unavailable":
            state = CLOSED
        elif window == "Available" and end and end > now:
            state = ACTIONABLE
        else:
            state = "unknown"
        groups.setdefault(state, []).append(f"{due:%d %b %H:%M} WIB · {names.get(r['course_code'], r['course_code'])} · {r['title']}")
    lines = []
    for state, label in ((ACTIONABLE, "Still open in BINUS"),
                         ("unknown", "Check in BINUS (it does not say if work is still accepted)")):
        entries = groups.get(state) or []
        if entries:
            lines.append(f"{label}:")
            lines += [e.replace(" WIB", "") for e in entries[:OVERDUE_LISTED]]
            if len(entries) > OVERDUE_LISTED:
                lines.append(f"…and {len(entries) - OVERDUE_LISTED} more. Send /overdue to see them.")
    closed = len(groups.get(CLOSED) or [])
    if closed:
        lines.append(f"{closed} past item{'s' if closed != 1 else ''} already closed in BINUS (not listed).")
    return "\n".join(lines) or "None"


def academic_events(db, settings, now):
    current = account(db)
    rows = active_rows(db)
    latest = db.execute("SELECT observed_at FROM sync_runs ORDER BY id DESC LIMIT 1").fetchone()
    if not latest:
        return
    stamp = date_value(latest[0])
    retire_obsolete(db, now)
    # Verified data older than a day: say so once for this snapshot and each further day it stays stale.
    # The check reads only SQLite, so it also fires while the scheduler is backing off and no sync runs.
    age_days = int((now - stamp).total_seconds() // 86400)
    if age_days >= 1:
        queue(db, f"stale:{stamp:%Y%m%dT%H%M%S}:{age_days}",
              f"⚠️ Your BINUS data is {age_days} day{'s' if age_days > 1 else ''} old (last updated {stamp:%d %b %H:%M}). "
              "New or changed deadlines are not being detected. Reminders continue from the saved data. "
              "Check BINUS directly until an update succeeds.", "failure")
    # The summary follows the morning sync. If that sync has not produced today's snapshot two hours after
    # the daily check, send it anyway, clearly marked, rather than saying nothing.
    if stamp.date() == now.date() or now >= daily_bounds(now, settings.schedule)[0] + timedelta(hours=2):
        from .status_report import report as health_report
        info = health_report(db, now)
        notice = "" if info["level"] == "ok" else "\n".join(["⚠️ " + info["headline"]] + info["lines"]) + "\n"
        if stamp.date() != now.date():
            notice = (f"⚠️ Outdated: the last update is from {stamp:%d %b %H:%M}. Today's update did not finish, "
                      "so deadlines and classes below may have changed.\n") + ("" if info["level"] == "ok" else notice)
        queue(db, "daily:" + str(now.date()), f"☀️ Daily summary · {now:%a %d %b}\n" + notice +
              "\n📅 Today\n" + summary(db, now, settings, "/today") +
              "\n\n⚠️ Overdue\n" + overdue_block(db, now) +
              "\n\n🎥 Classes in the next 3 days\n" + ("\n".join(
                  class_line(e) for e in class_events(db, now) if e["start"] <= now + timedelta(days=3)) or "None"))
    history = db.execute("""SELECT h.*,a.title FROM assignment_history h JOIN assignments a ON a.pk=h.assignment_pk
                          WHERE h.seq>? ORDER BY h.seq""", (current["history_seq"],)).fetchall()
    for h in history:
        previous = db.execute("SELECT due,status FROM assignment_history WHERE assignment_pk=? AND seq<? ORDER BY seq DESC LIMIT 1",
                              (h["assignment_pk"], h["seq"])).fetchone()
        if not previous or previous["due"] != h["due"] or h["status"] in RESOLVED:
            label = "New assignment" if not previous else "Assignment updated"
            queue(db, f"change:{h['seq']}", f"{label} · #{h['assignment_pk']} {h['title']}\nDeadline {h['due'] or 'unverified'} · {h['status']}")
    if history:
        db.execute("UPDATE telegram_account SET history_seq=? WHERE id=1", (history[-1]["seq"],))
    active = set()
    scheduled = set()
    events = class_events(db, now)
    covered = covered_attendance(events)
    for event in events:
        # One reminder per class stage (a day, an hour, ten minutes): only the stage that is current now.
        if event["start"] <= now:
            continue
        stage = class_stage(event["start"], now)
        if stage is None:
            continue
        key = f"class:{event['key']}:{stage}"
        scheduled.add(key)
        queue(db, key, class_reminder(event, now), "class", event["key"])
        db.execute("UPDATE telegram_outbox SET sent=0 WHERE event=? AND sent=2", (key,))
    for row in db.execute("SELECT event FROM telegram_outbox WHERE sent=0 AND event LIKE 'class:%'").fetchall():
        if row[0] not in scheduled:
            db.execute("DELETE FROM telegram_outbox WHERE event=?", (row[0],))
    for r in rows:
        tier = priority(r, now, settings.schedule)
        if tier not in ("approaching", "high", "emergency", "critical") or is_covered_attendance(r, covered):
            continue
        key = f"deadline:{r['pk']}:{r['due']}:{tier}"
        active.add(key)
        minutes = max(0, int((date_value(r["due"]) - now).total_seconds() / 60))
        title = db.execute("""SELECT c.title FROM courses c JOIN classes k ON c.period_id=k.period_id
                            AND c.code=k.course_code WHERE k.id=?""", (r["class_id"],)).fetchone()[0]
        due_at = date_value(r["due"])
        left = f"{minutes // 60} h {minutes % 60} min" if minutes >= 60 else f"{minutes} min"
        label = {"critical": "🔴 Very urgent", "emergency": "🟠 Urgent", "high": "🟡 Due soon", "approaching": "⏳ Coming up"}[tier]
        details = f"{label} · due in {left}\n{r['title']}\n{title}\nDue {due_at:%a %d %b %H:%M} WIB\n"
        details += f"BINUS status: {r['raw_status']} · checked {date_value(r['last_seen']):%d %b %H:%M}"
        if tier in ("emergency", "critical"):
            details += "\nInstructions: " + (r["instructions"] or "See the assignment in BINUS.")[:1200]
            refs = db.execute("""SELECT DISTINCT title FROM materials WHERE class_id=? AND session_id=?
                               AND category='references' ORDER BY title LIMIT 4""",
                              (r["class_id"], r["session_id"]))
            names = [ref[0][:110] for ref in refs]
            if names:
                details += "\nReferences: " + ", ".join(names)
        if secure_host(r["source_url"]) in PORTALS:
            details += "\nAssessment list: " + r["source_url"]
        queue(db, key, details, "deadline", str(r["pk"]))
    snooze_due(db, rows, events, now)
    # Deadline warnings left unconfirmed by the former at-most-once rule are retried while still current.
    for key in active:
        db.execute("UPDATE telegram_outbox SET sent=0 WHERE event=? AND sent=2", (key,))
    for row in db.execute("SELECT event FROM telegram_outbox WHERE sent=0 AND event LIKE 'deadline:%'").fetchall():
        if row[0] not in active:
            db.execute("DELETE FROM telegram_outbox WHERE event=?", (row[0],))


COMMANDS = {
    "/menu": "Home: today, deadlines, classes and more",
    "/today": "What is due and which classes you have today",
    "/upcoming": "Upcoming deadlines",
    "/overdue": "Items that are past due",
    "/classes": "Upcoming classes and Calendar scheduling",
    "/calendar": "Google Calendar status and reminders",
    "/remind": "Custom reminder: tap an item, or /remind <number> <date> <time>",
    "/courses": "Your courses and their deadlines",
    "/study": "Process study materials",
    "/status": "Is my data up to date? Connections and retries",
    "/sync": "Update from BINUS now",
    "/storage": "Space used by saved study files",
    "/help": "List the commands",
}
HELP = "\n".join(f"{command}  \u2014  {description}" for command, description in COMMANDS.items())


def process(db, update, current, settings, now, bot=None, backend=native):
    """Handle one owner update with the interactive dashboard."""
    from .telegram_ui import handle_update
    return handle_update(db, bot, update, current, settings, now, backend)


def configure_poll(db, settings, backend=native, force=False):
    current = account(db)
    if not current or not db.execute("SELECT enabled FROM scheduler_state").fetchone()[0]:
        return
    seconds = settings.telegram_idle_seconds
    if force or current["poll_seconds"] != seconds:
        backend("Telegram", str(seconds))
        with db:
            db.execute("UPDATE telegram_account SET poll_seconds=? WHERE id=1", (seconds,))


def flush(db, bot, owner, backend, now=None):
    """Send queued events. One failing event never blocks the rest; the first error is raised at the end."""
    failure = None
    attempted = False
    for row in db.execute("""SELECT event,body FROM telegram_outbox WHERE sent=0
                          ORDER BY CASE WHEN event LIKE 'deadline:%:critical' OR event LIKE 'class:%:hour' OR event LIKE 'class:%:ten' THEN 0
                          WHEN event LIKE 'deadline:%:emergency' OR event LIKE 'sync:%' OR event LIKE 'snooze:%' THEN 1 ELSE 2 END,
                          rowid LIMIT 20""").fetchall():
        if row["event"].startswith("sync:"):
            backend("RunAcademic")
        elif row["event"].startswith("maintenance:"):
            # Retired storage commands (Phase G1): close any request queued before removal.
            with db:
                db.execute("UPDATE telegram_outbox SET sent=1 WHERE event=?", (row["event"],))
        else:
            # Telegram has no idempotency key for sendMessage. An interrupted send
            # remains unconfirmed until the owner checks the chat. The claim is atomic, so two
            # processes flushing at once cannot both send the same event.
            with db:
                claimed = db.execute("UPDATE telegram_outbox SET sent=2 WHERE event=? AND sent=0", (row["event"],)).rowcount
            if not claimed:
                continue
            attempted = True
            try:
                from .telegram_ui import markup_for_event
                extra = {}
                markup = markup_for_event(db, row["event"], now)
                if markup:
                    extra["reply_markup"] = markup
                bot.call("sendMessage", chat_id=owner, text=row["body"], link_preview_options={"is_disabled": True}, **extra)
            except TelegramError as exc:
                # Explicit rejections never delivered. Deadline warnings are at-least-once: a duplicate
                # costs less than a lost warning. Other ambiguous sends stay unconfirmed.
                if isinstance(exc, Rejected) or row["event"].startswith(("deadline:", "class:")):
                    with db:
                        db.execute("UPDATE telegram_outbox SET sent=0 WHERE event=?", (row["event"],))
                failure = failure or exc
                continue
        with db:
            db.execute("UPDATE telegram_outbox SET sent=1 WHERE event=?", (row["event"],))
    paired = account(db) if attempted else None
    if paired:
        record_transport(db, "delivery", paired["bot"], now or datetime.now(WIB), failure)
    if failure:
        raise failure


def calendar_fallback(db, bot, settings):
    """Run queued Google Calendar jobs from the five-minute task when the listener is not alive."""
    try:
        from .calendar_worker import Worker
        from .telegram_listener import connect
        worker = Worker(connect, bot, settings)
        worker.jobs_tick()
    except Exception:
        pass  # Calendar problems never block reminders.


def poll(db, settings, bot=None, backend=native, now=None):
    current = account(db)
    if not current:
        return
    clock = (lambda: now) if now is not None else (lambda: datetime.now(WIB))
    now = clock()
    try:
        bot = bot or Bot(credential())
        if bot.id != current["bot"]:
            raise TelegramAuthError("The stored credential differs from the paired bot.")
    except TelegramError:
        record_transport(db, "poll", current["bot"], clock(), TelegramAuthError())
        raise
    configure_poll(db, settings, backend)
    with db:
        academic_events(db, settings, now)
    primary = listener_alive(db, now)
    if primary:
        updates = []  # The listener owns getUpdates; a second consumer would conflict with it.
    else:
        try:
            updates = bot.updates(update_offset(db, current, now))
        except TelegramError as error:
            record_transport(db, "poll", current["bot"], clock(), error)
            # An incoming-update outage must not suppress outgoing deadline warnings.
            flush(db, bot, current["owner"], backend)
            raise
        record_transport(db, "poll", current["bot"], clock())
    failure = None
    try:
        flush(db, bot, current["owner"], backend, clock())
    except TelegramError as error:
        failure = error
    if not primary and not listener_alive(db, clock()):
        calendar_fallback(db, bot, settings)  # No listener thread to run queued Calendar jobs.
    for update in updates:
        try:
            process(db, update, current, settings, now, bot, backend)
        except TelegramError:
            pass  # The update is recorded; a failed reply never blocks reminders.
    configure_poll(db, settings, backend)
    if failure:
        raise failure
