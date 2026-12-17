"""One process per Windows trigger. The database lock is never held across LMS I/O."""

import ctypes
from datetime import datetime, timedelta
import os
import subprocess
import time

import psutil
from .discovery import WIB, date_value
from .priority import (CLASS_FRESH, active_rows, checkpoints, class_checkpoints, class_events, daily_bounds,
                       priority)
from .settings import ROOT


class SchedulerError(Exception):
    pass


def native(operation, value=None):
    shell = os.path.join(os.environ["SystemRoot"], "System32", "WindowsPowerShell", "v1.0", "powershell.exe")
    command = [shell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "RemoteSigned",
               "-File", str(ROOT / "scripts" / "task-backend.ps1"), "-Operation", operation]
    if value:
        command.extend(("-Value", value))
    result = subprocess.run(command, capture_output=True, text=True, errors="replace", timeout=30,
                            creationflags=subprocess.CREATE_NO_WINDOW)
    if result.returncode:
        raise SchedulerError(result.stderr.strip()[:1200] or f"Task Scheduler {operation} failed.")
    return result.stdout.strip()


MIN_FREE_MEMORY = 3 * 1024**3  # a sync peaks near 1.5 GB; leave a game and the system real headroom


def fullscreen():
    """True while Windows reports a full-screen app, presentation or game (the user's notification state)."""
    state = ctypes.c_int()
    result = ctypes.windll.shell32.SHQueryUserNotificationState(ctypes.byref(state))
    return result == 0 and state.value in (2, 3, 4)


def blocking_kind(config):
    """The workload protection condition now in force: 'fullscreen', 'load' or '' when processing may run."""
    if fullscreen():
        return "fullscreen"
    return "load" if high_load(config) else ""


def high_load(config):
    if config.max_cpu_percent or config.max_gpu_percent:
        # Heavy work also waits when free memory is low (the thresholds below are off only when both are 0).
        if psutil.virtual_memory().available < MIN_FREE_MEMORY:
            return True
    if config.max_cpu_percent:
        def sample():
            values = [ctypes.c_ulonglong() for _ in range(3)]
            if not ctypes.windll.kernel32.GetSystemTimes(*(ctypes.byref(v) for v in values)):
                return None
            return values[0].value, values[1].value + values[2].value
        first = sample()
        time.sleep(0.35)
        last = sample()
        if first and last and last[1] > first[1]:
            cpu = 100 * (1 - (last[0] - first[0]) / (last[1] - first[1]))
            if cpu >= config.max_cpu_percent:
                return True
    if config.max_gpu_percent:
        try:
            return int(native("Load")) >= config.max_gpu_percent
        except (SchedulerError, subprocess.TimeoutExpired, ValueError):
            pass
    return False


def state(db):
    return db.execute("SELECT * FROM scheduler_state WHERE id=1").fetchone()


def schedule(db, now, config):
    """Return the reason to sync now, next independent deadline, and next daily discovery."""
    control = state(db)
    latest = db.execute("SELECT observed_at,material_status FROM sync_runs ORDER BY id DESC LIMIT 1").fetchone()
    daily, next_daily = daily_bounds(now, config)
    classes = class_checkpoints(class_events(db, now), config)
    points = sorted({*checkpoints(active_rows(db), config), *classes})
    alarm = next((point for point in points if point > now), None)
    retry = date_value(control["retry_at"])
    if retry and retry > now:
        return None, retry, next_daily
    watermark = date_value(latest["observed_at"]) if latest else None
    if control["needs_sync"] or not watermark or latest["material_status"] != "complete":
        reason = "pending sync"
    elif watermark < daily or watermark > now:
        reason = "daily discovery"
    elif any(watermark < point <= now for point in checkpoints(active_rows(db), config)):
        reason = "deadline verification"
    elif any(watermark < point <= now and point - watermark > CLASS_FRESH for point in classes):
        reason = "class schedule verification"
    else:
        reason = None
    return reason, alarm, next_daily


def arm(db, now, config, backend=native, force=False):
    reason, alarm, _ = schedule(db, now, config)
    if reason:
        # Includes a boundary crossed during a long material download.
        alarm = now + timedelta(minutes=1)
    if alarm and alarm.microsecond:
        # Windows triggers have second precision. Never fire before the SQLite gate opens.
        alarm = alarm.replace(microsecond=0) + timedelta(seconds=1)
    value = alarm.isoformat(timespec="seconds") if alarm else None
    if force or value != state(db)["alarm_at"]:
        backend("Alarm", value)
        with db:
            db.execute("UPDATE scheduler_state SET alarm_at=? WHERE id=1", (value,))


def install(db, config, now, backend=native):
    if not db.execute("SELECT 1 FROM sync_runs WHERE material_status='complete' LIMIT 1").fetchone():
        raise SchedulerError("Complete a verified read-only sync before registering tasks.")
    backend("Install", config.daily_time)
    with db:
        db.execute("UPDATE scheduler_state SET enabled=1 WHERE id=1")
    arm(db, now, config, backend, force=True)


def remove(db, backend=native):
    with db:
        db.execute("""UPDATE scheduler_state SET enabled=0,retry_at=NULL,
                   failures=0,defer_since=NULL,alarm_at=NULL WHERE id=1""")
    backend("Remove")


def urgent_notices(db, now, config):
    added = []
    with db:
        for row in active_rows(db):
            tier = priority(row, now, config)
            if tier not in {"emergency", "critical"}:
                continue
            if tier == "emergency" and date_value(row["due"]).date() != now.astimezone(WIB).date():
                continue
            inserted = db.execute("INSERT OR IGNORE INTO deadline_notices VALUES(?,?,?,?)",
                                  (row["pk"], row["due"], tier, now.isoformat()))
            if inserted.rowcount:
                added.append(tier)
    return added


INITIAL_RETRY_MINUTES = (10, 30, 60)
BOUNDED_RETRY_MINUTES = 180
SIGN_IN_RETRY_MINUTES = 1440


def retry_delay(count, failure=None):
    """Minutes before the next automatic attempt after the count-th consecutive failure.

    Ten, thirty and sixty minutes first, then a bounded three hours so a persistent fault never leaves a
    day-long gap. A sign-in or access problem is not cured by asking again, so it waits for the next
    daily check instead of repeating requests to BINUS."""
    text = str(failure or "").lower()
    if "login_required" in text or "login_cancelled" in text or "access_denied" in text:
        return SIGN_IN_RETRY_MINUTES
    return INITIAL_RETRY_MINUTES[count - 1] if count <= len(INITIAL_RETRY_MINUTES) else BOUNDED_RETRY_MINUTES


def retry_time(db, now, delay, config):
    _, next_daily = daily_bounds(now, config)
    future = [t for t in (*checkpoints(active_rows(db), config), *class_checkpoints(class_events(db, now), config))
              if t > now]
    return min([now + delay, next_daily, *future])


def recorded_refresh(db, refresh, manual, clock):
    # The caller holds the academic worker lock. A previous open attempt
    # therefore belongs to a worker that exited before recording its result.
    with db:
        db.execute("""UPDATE sync_attempt_log SET outcome='interrupted',run_id=(
            SELECT min(s.id) FROM sync_runs s WHERE s.id>sync_attempt_log.previous_run)
            WHERE outcome='running'""")
        attempt = db.execute("""INSERT INTO sync_attempt_log(started,origin,outcome,previous_run)
            SELECT ?,?,'running',coalesce(max(id),0) FROM sync_runs""",
            (clock().isoformat(),"Manual" if manual else "Automatic")).lastrowid
    result = 1
    try:
        result = refresh()
        return result
    finally:
        outcome = {0:"complete",3:"partial"}.get(result,"failed")
        with db:
            db.execute("""UPDATE sync_attempt_log SET finished=?, outcome=?,run_id=(
                SELECT min(s.id) FROM sync_runs s WHERE s.id>sync_attempt_log.previous_run) WHERE id=?""",
                (clock().isoformat(),outcome,attempt))


def dispatch(db, config, refresh, *, manual=False, clock=lambda: datetime.now(WIB),
             backend=native, busy=high_load):
    now = clock()
    control = state(db)
    if not control["enabled"]:
        return recorded_refresh(db,refresh,manual,clock) if manual else 0
    reason, _, _ = schedule(db, now, config)
    if not manual and not reason:
        arm(db, now, config, backend)
        return 0
    if not manual and (config.max_cpu_percent or config.max_gpu_percent):
        since = date_value(control["defer_since"]) or now
        limit = since + timedelta(minutes=config.max_defer_minutes)
        soon = timedelta(hours=config.emergency_hours)
        urgent = (any(date_value(r["due"]) and timedelta(0) < date_value(r["due"]) - now <= soon
                      for r in active_rows(db) if r["status"] not in {"completed", "submitted", "cancelled"})
                  or any(timedelta(0) < e["start"] - now <= soon for e in class_events(db, now)))
        if now < limit and not urgent and busy(config):
            retry = min(limit, retry_time(db, now, timedelta(minutes=config.defer_minutes), config))
            with db:
                db.execute("""UPDATE scheduler_state SET needs_sync=1,defer_since=?,retry_at=?,last_result='load deferred'
                           WHERE id=1""", (since.isoformat(), retry.isoformat()))
            arm(db, now, config, backend)
            return 0
    previous_run = db.execute("SELECT coalesce(max(id),0) FROM sync_runs").fetchone()[0]
    # Commit the pending flag first. A crash or shutdown leaves work recoverable at login.
    with db:
        db.execute("UPDATE scheduler_state SET needs_sync=1,retry_at=NULL,last_result='running' WHERE id=1")
    result = 1
    failure = None
    try:
        result = recorded_refresh(db,refresh,manual,clock)
        return result
    except BaseException as exc:
        failure = exc
        raise
    finally:
        finished = clock()
        with db:
            if result == 0:
                db.execute("""UPDATE scheduler_state SET needs_sync=0,failures=0,retry_at=NULL,
                           defer_since=NULL,last_result='complete',last_finished=? WHERE id=1""", (finished.isoformat(),))
            else:
                count = control["failures"] + 1
                delay = retry_delay(count, failure)
                retry = retry_time(db, finished, timedelta(minutes=delay), config)
                db.execute("""UPDATE scheduler_state SET failures=?,retry_at=?,defer_since=NULL,
                           last_result=?,last_finished=? WHERE id=1""",
                           (count, retry.isoformat(), "partial" if result == 3 else "failed", finished.isoformat()))
        arm(db, finished, config, backend)
        # A failed file transfer still leaves a fresh, independently verified
        # assignment snapshot. A failed academic read supplies no such evidence.
        verified = db.execute("""SELECT 1 FROM sync_runs WHERE id>? AND material_status IN ('complete','partial')
                              LIMIT 1""", (previous_run,)).fetchone()
        if verified:
            notices = urgent_notices(db, finished, config)
            if notices:
                backend("Notice", f"{notices.count('critical')} critical and {notices.count('emergency')} emergency deadline(s). Open BINUS priorities for details.")
