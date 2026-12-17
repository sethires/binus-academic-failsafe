"""Background worker for Google Calendar jobs, run inside the Telegram listener (the 5-minute poll is the fallback).

`jobs_tick` runs at most one queued job under the `calendar` lock. `view_tick` keeps the Telegram message the owner is
looking at (Classes list or one class) in step with job progress and results. Neither holds a database connection
or a Telegram call while the other works, and a failure in one tick never ends the loop.
"""
import json
import sqlite3
import time
from datetime import datetime

from . import calendar_sync as cs
from .discovery import WIB
from .state import BusyError, execution_lock, private_root
from .study_sync import digest
from .telegram_api import Rejected, TelegramError

VIEW_GAP = 1.5
RETRY_DELAY = 30.0


class Worker:
    def __init__(self, connect, bot, settings, *, make_api=cs.make_api, lock_dir=None, clock=time.time,
                 now_fn=lambda: datetime.now(WIB)):
        self.connect, self.bot, self.settings, self.make_api, self.clock = connect, bot, settings, make_api, clock
        self.lock_dir = lock_dir
        self.now_fn = now_fn
        self.hold_until = 0.0

    # -- jobs -------------------------------------------------------------------------------------------------

    def jobs_tick(self):
        """Run one pending job if any. Returns True when a job ran."""
        db = self.connect()
        try:
            try:
                with execution_lock(self.lock_dir or private_root() / "calendar"):
                    cs.queue_reconcile_after_sync(db, self.now_fn())
                    cs.queue_deadlines_after_sync(db, self.now_fn())
                    if not cs.active_jobs(db):
                        return False
                    job = cs.process(db, self.make_api, self.now_fn)
            except BusyError:
                return False
            if job and job["state"] != "pending":
                self.finished(db, job)
            return bool(job)
        finally:
            db.close()

    def finished(self, db, job):
        outcome = json.loads(job["result"] or "{}")
        summary = outcome.get("summary", "")
        if job["state"] == "failed":
            summary = "⚠️ " + (summary or "The Calendar job failed.")
        results = outcome.get("results", [])
        from . import telegram_calendar as tc
        shown = tc.view(db)
        if shown["message_id"] and job["message_id"] == shown["message_id"]:
            with db:
                db.execute("UPDATE calendar_view SET notice=?,digest='' WHERE id=1", (summary[:1500],))
            return
        if job["state"] == "done" and not any(r["status"] in ("ok", "removed", "failed", "skipped") for r in results):
            return  # A silent background check that found nothing to change.
        self.notify(db, job, summary)

    def notify(self, db, job, summary):
        from .telegram import account
        owner = account(db)
        if not owner or self.bot is None:
            return
        try:
            self.bot.call("sendMessage", chat_id=job["chat"] or owner["owner"], text="📆 " + summary[:3900],
                          link_preview_options={"is_disabled": True})
        except TelegramError:
            pass  # The result is stored on the job and shown on the Classes screen next time.

    # -- the watched message ----------------------------------------------------------------------------------

    def view_tick(self):
        """Returns True while a calendar message or job needs frequent checks."""
        db = self.connect()
        try:
            from . import telegram_calendar as tc
            shown = tc.view(db)
            busy = bool(cs.active_jobs(db))
            if not shown["message_id"] or self.bot is None:
                return busy
            if self.clock() < self.hold_until:
                return True
            text, rows = tc.render_spec(db, shown["spec"], self.now_fn(), self.settings)
            if shown["notice"]:
                text = shown["notice"] + "\n\n" + text
            if digest(text, rows) == shown["digest"]:
                return True
            if self.clock() - shown["edited"] < VIEW_GAP:
                return True
            try:
                self.bot.call("editMessageText", chat_id=shown["chat"], message_id=shown["message_id"], text=text[:4000],
                              reply_markup={"inline_keyboard": rows}, link_preview_options={"is_disabled": True})
            except Rejected as exc:
                if exc.retry_after:
                    self.hold_until = self.clock() + exc.retry_after
                    return True
                if "not modified" not in exc.description:  # Deleted or too old: stop touching it.
                    with db:
                        db.execute("UPDATE calendar_view SET chat=NULL,message_id=NULL,spec='',digest='',notice='' WHERE id=1")
                    return busy
            except TelegramError:
                self.hold_until = self.clock() + RETRY_DELAY
                return True
            with db:
                db.execute("UPDATE calendar_view SET digest=?,edited=? WHERE id=1 AND message_id=?",
                           (digest(text, rows), self.clock(), shown["message_id"]))
            return True
        except sqlite3.Error:
            return True
        finally:
            db.close()


def loop(tick, stop, busy_delay, idle_delay):
    while not stop.is_set():
        try:
            delay = busy_delay if tick() else idle_delay
        except Exception:
            delay = 15.0
        stop.wait(delay)
