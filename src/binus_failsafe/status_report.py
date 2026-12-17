"""Plain-language data health shared by Telegram and the dashboard (read-only).

It separates what the student relies on: deadlines, class times, classroom materials and the automatic retry.
It never hides a failure: a partial or stale state is always reported as such, with what is still current.
"""
from datetime import timedelta

from .discovery import date_value
from .priority import class_events

STALE_AFTER = timedelta(hours=26)   # one missed daily check plus margin
CURRENT_WITHIN = timedelta(hours=6)  # older reads may miss deadlines added or changed since
CONFIRM_GAP = timedelta(minutes=10)  # class times confirmed earlier than the latest read are reported as older


def human_size(count):
    """Bytes as a short readable size (1.4 GB, 320 MB, 12 KB)."""
    size = float(count or 0)
    for unit in ("bytes", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{int(size)} bytes" if unit == "bytes" else f"{size:.1f} {unit}" if size < 100 else f"{size:.0f} {unit}"
        size /= 1024


def age_text(delta):
    seconds = max(0, int(delta.total_seconds()))
    if seconds < 90:
        return "just now"
    if seconds < 5400:
        return f"{max(2, seconds // 60)} min ago"
    if seconds < 48 * 3600:
        return f"{round(seconds / 3600)} h ago"
    return f"{seconds // 86400} days ago"


def short(text, limit):
    text = " ".join((text or "").split())
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def course_titles(db):
    """{course code: readable title} for the stored courses."""
    return {r[0]: r[1] for r in db.execute("SELECT code,title FROM courses")}


def report(db, now):
    """Structured health. `level` is none, ok, partial, stale or failed; `lines` explain it for a student."""
    run = db.execute("SELECT * FROM sync_runs ORDER BY id DESC LIMIT 1").fetchone()
    control = db.execute("SELECT * FROM scheduler_state WHERE id=1").fetchone()
    result = control["last_result"] if control else None
    out = dict(level="none", verified=None, age=None, failures=control["failures"] if control else 0,
               result=result, retry=None, missed=[], older_classes=[], lines=[], headline="")
    if not run:
        out["headline"] = "No academic data yet"
        out["lines"] = ["Tap Sync now to read your BINUS records."]
        return out
    verified = date_value(run["observed_at"])
    age = now - verified
    out.update(verified=verified, age=age, material=run["material_status"])
    titles = course_titles(db)
    codes = []
    for r in db.execute("SELECT scope FROM material_errors WHERE run_id=?", (run["id"],)):
        code = r[0].split(" ")[0]
        if code not in codes:
            codes.append(code)
    out["missed"] = [short(titles.get(code, code), 28) for code in codes]
    older = []
    for e in class_events(db, now):
        confirmed = date_value(e["verified_at"])
        name = short(e["course"], 28)
        if confirmed and verified - confirmed > CONFIRM_GAP and name not in older:
            older.append(name)
    out["older_classes"] = older
    out["retry"] = date_value(control["retry_at"]) if control and control["retry_at"] else None
    failed_now = result == "failed"
    if age > STALE_AFTER:
        level = "stale"
    elif result == "running":
        level = "updating"
    elif failed_now:
        level = "failed"
    elif run["material_status"] != "complete" or result == "partial":
        level = "partial"
    else:
        level = "ok"
    out["level"] = level
    when = age_text(age)
    if level == "ok":
        out["headline"] = f"Up to date · updated {when}"
        return out
    if level == "updating":
        out["headline"] = f"Updating from BINUS · last update {when}"
        return out
    lines = []
    if level == "stale":
        out["headline"] = f"Outdated · last updated {verified:%d %b %H:%M} ({when})"
        lines.append("New or changed deadlines are not being detected. Check BINUS directly until an update succeeds.")
        lines.append("Reminders continue from the saved data. Tap Sync now to try again.")
    else:
        out["headline"] = ("Last update failed" if level == "failed" else "Partly updated") + f" · deadlines checked {when}"
        if level == "failed":
            lines.append(f"The latest update did not finish. Deadlines shown are from {when}. Open Details for the reason.")
        elif age <= CURRENT_WITHIN:
            lines.append("Deadlines are current.")
        else:
            lines.append(f"Deadlines were last checked {when}. Changes since then are not shown.")
        if out["missed"]:
            count = len(out["missed"])
            lines.append(f"Materials for {count} class{'es' if count != 1 else ''} could not be updated: "
                         + ", ".join(out["missed"][:3]) + (f" and {count - 3} more" if count > 3 else "") + ".")
        elif level == "partial":
            lines.append("Some classroom materials could not be updated.")
        if older:
            lines.append("Class times not reconfirmed: " + ", ".join(older[:3]) + ". They show the last confirmed times.")
        elif age <= CURRENT_WITHIN:
            lines.append("Class times are current.")
        if out["retry"]:
            lines.append(f"Retrying automatically around {out['retry']:%H:%M}. No action needed unless this keeps happening for days.")
    out["lines"] = lines
    return out


def counter_text(info):
    """The failure counter in student terms, for System details."""
    count = info["failures"]
    if not count:
        return "No incomplete updates since the last full update."
    return (f"{count} update{'s' if count != 1 else ''} since the last full update did not finish completely. "
            "The count resets after an update that reads everything.")
