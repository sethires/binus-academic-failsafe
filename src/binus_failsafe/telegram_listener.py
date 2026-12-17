"""Persistent Telegram long-poll listener.

One small process that answers private-chat buttons and commands within about a second. It never starts a
browser and never evaluates academic reminders: the five-minute `telegram-poll` task still owns those and
keeps working if this process stops. While this listener is alive it is the only getUpdates consumer; the
poll task checks the heartbeat and skips its own getUpdates call.
"""

from datetime import datetime
import os
import sqlite3
import sys
import threading

import psutil

from .database import DATA, database
from .discovery import WIB
from .scheduler import native
from .settings import load_settings
from .state import BusyError, execution_lock, private_root, safe_dir
from .telegram import COMMANDS, account, note_record_failure, process, record_transport, update_offset
from .telegram_api import Bot, Rejected, TelegramAuthError, TelegramError, credential

WAIT = 50          # seconds Telegram may hold one request open
BACKOFF = (5, 10, 20, 40, 60)


def connect():
    """A short-lived connection. None is held across the long wait, so no lock spans it."""
    db = sqlite3.connect(DATA / "database" / "academic.sqlite3", timeout=10)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    return db


def beat(db, clock=lambda: datetime.now(WIB)):
    proc = psutil.Process()
    birth = proc.create_time()
    with db:
        db.execute("INSERT OR REPLACE INTO telegram_listener VALUES(1,?,?,?)",
                   (proc.pid, birth, clock().timestamp()))
    return birth


def observe_failure(bot, exc, birth, clock):
    """Record a failed poll. A database problem here is noted and must not stop the retry loop."""
    try:
        db = connect()
    except sqlite3.Error as problem:
        note_record_failure("listener", clock(), problem)
        return
    try:
        record_transport(db, "listener", bot, clock(), exc, birth=birth)
    finally:
        db.close()


def retire(db):
    with db:
        db.execute("UPDATE telegram_listener SET pid=NULL WHERE id=1 AND pid=?", (os.getpid(),))


def delay_for(exc, failures):
    """Seconds to wait after a failed getUpdates: Telegram's retry_after, a long pause for conflicts, else backoff."""
    if isinstance(exc, Rejected):
        if exc.retry_after:
            return exc.retry_after
        if "onflict" in exc.description:
            return 30
    return BACKOFF[min(failures, len(BACKOFF) - 1)]


def publish_commands(bot):
    try:
        bot.call("setMyCommands", commands=[{"command": c.lstrip("/"), "description": d[:250]}
                                            for c, d in COMMANDS.items() if c != "/help"])
    except TelegramError:
        pass  # The command menu is cosmetic.


def watch(settings, stop, *, bot=None, connect_db=connect, make_watcher=None):
    """Background thread: keeps the Telegram Study dashboard current and issues workload pause/ready notices.

    It uses its own Telegram connection and database connections, so the 50 s long poll never delays an edit."""
    from .study_sync import Watcher
    try:
        bot = bot or Bot(credential())
        bot.keepalive = True
    except TelegramError:
        return
    from .study_sync import loop
    loop((make_watcher or Watcher)(connect_db, bot=bot, config=settings.schedule), stop)


def watch_calendar(settings, stop, *, bot=None, connect_db=connect):
    """Two threads: Google Calendar jobs, and the calendar message kept current. Own Telegram connection."""
    from .calendar_worker import Worker, loop
    try:
        bot = bot or Bot(credential())
        bot.keepalive = True
    except TelegramError:
        return
    worker = Worker(connect_db, bot, settings)
    threading.Thread(target=loop, args=(worker.view_tick, stop, 2.0, 10.0), name="calendar-view", daemon=True).start()
    loop(worker.jobs_tick, stop, 1.0, 5.0)


def serve(settings, *, bot=None, stop=None, backend=native, sleep=None, clock=lambda: datetime.now(WIB), watcher=None):
    injected = bot is not None
    stop = stop or threading.Event()
    sleep = sleep or stop.wait
    db = connect()
    try:
        current = account(db)
        if not current:
            return 0
        try:
            bot = bot or Bot(credential())
            bot.keepalive = True
            if bot.id != current["bot"]:
                raise TelegramAuthError("The stored credential differs from the paired bot.")
        except TelegramError:
            record_transport(db, "poll", current["bot"], clock(), TelegramAuthError())
            raise
        birth = beat(db, clock)
    finally:
        db.close()
    publish_commands(bot)
    if watcher or (watcher is None and not injected):
        threading.Thread(target=watch, args=(settings, stop), name="study-dashboard-watch", daemon=True).start()
        threading.Thread(target=watch_calendar, args=(settings, stop), name="calendar-worker", daemon=True).start()
    failures = 0
    while not stop.is_set():
        try:
            db = connect()
            try:
                current = account(db)
                if not current:
                    return 0
                beat(db, clock)
                offset = update_offset(db, current, clock())
            finally:
                db.close()
        except (sqlite3.Error, OSError) as problem:
            # A locked or briefly unavailable database must not end the listener; note it and try again.
            note_record_failure("listener", clock(), problem)
            sleep(delay_for(problem, failures))
            failures += 1
            continue
        try:
            updates = bot.updates(offset, wait=WAIT)
            failures = 0
        except TelegramError as exc:
            observe_failure(current["bot"], exc, birth, clock)
            sleep(delay_for(exc, failures))
            failures += 1
            continue
        db = connect()
        try:
            record_transport(db, "listener", current["bot"], clock(), birth=birth)
            for update in updates:
                try:
                    process(db, update, current, settings, clock(), bot, backend)
                except Exception:
                    # One bad update or a failed reply must not stop the listener or touch reminders.
                    continue
            beat(db, clock)
        finally:
            db.close()
    stop.set()
    db = connect()
    try:
        retire(db)
    finally:
        db.close()
    return 0


def main():
    settings = load_settings()
    directory = safe_dir(private_root())
    with database():
        pass  # Apply additive schema changes once at start.
    try:
        with execution_lock(directory / "listener"):
            return serve(settings)
    except BusyError:
        return 0  # Another listener already runs.


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (TelegramError, OSError, sqlite3.Error, ValueError) as problem:
        # pythonw has no console, so leave the reason where the transport diagnostics already live.
        note_record_failure("listener-exit", datetime.now(WIB), problem)
        sys.exit(1)
