"""Keeps the desktop and Telegram study dashboards in step with the one authoritative job state.

The state lives in `study_batch` (and its stage, error and event tables). Every command, from either interface,
goes through `study_jobs.request`; nothing here changes processing state. This module only watches that state and
reports it:

* edits the Telegram Study dashboard message the owner is currently looking at (never a page they left),
* sends one Telegram notice and plays one desktop sound per workload pause and per "ready to resume",
* samples the blocking condition while a workload pause waits, with hysteresis, and raises "ready" once.

One `Watcher` runs inside the Telegram listener and one inside the desktop dashboard. Whichever is alive delivers;
the claim columns in `study_events` make each delivery happen once even when both run.
"""
import ctypes
import hashlib
import json
import os
import sqlite3
import time

from . import study_jobs as jobs
from .database import DATA
from .scheduler import blocking_kind
from .telegram_api import Rejected, TelegramError

ACTIVE_DELAY = 2.0        # seconds between checks while a batch is active or a dashboard message is being kept current
IDLE_DELAY = 10.0         # seconds between cheap checks otherwise
STATE_EDIT_GAP = 1.5      # minimum seconds between edits when the set of controls or the state changed
PROGRESS_EDIT_GAP = 6.0   # minimum seconds between edits that only change progress text
FULL_CHECK = 60.0         # re-render the tracked dashboard at least this often even without a state change
CLEAR_SAMPLE_GAP = 15.0   # seconds between samples of a blocking condition while a workload pause waits
CLEAR_SAMPLES = 3         # consecutive clear samples (about 45 s) before "ready to resume" is raised
RETRY_DELAY = 30.0        # seconds before a failed Telegram delivery is tried again


def connect():
    """A short-lived connection to the academic database (the watcher never holds one across its wait)."""
    db = sqlite3.connect(DATA / "database" / "academic.sqlite3", timeout=10)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    return db


def loop(watcher, stop):
    """Tick until `stop` is set. A transient database or network error never ends the loop."""
    while not stop.is_set():
        try:
            delay = watcher.tick()
        except Exception:
            delay = 15.0
        stop.wait(delay)


def desktop_loop(config, stop):
    """The desktop dashboard's watcher: pause/ready sounds and the shared 'ready' sampling, no Telegram."""
    loop(Watcher(connect, config=config), stop)


# ---- desktop sound ----------------------------------------------------------------------------------------

def interactive_session():
    """True when this process runs in the signed-in user's console session (audio is only audible there)."""
    try:
        mine = ctypes.c_ulong()
        if not ctypes.windll.kernel32.ProcessIdToSessionId(os.getpid(), ctypes.byref(mine)):
            return False
        active = ctypes.windll.kernel32.WTSGetActiveConsoleSessionId()
        return mine.value != 0 and mine.value == active
    except (AttributeError, OSError):
        return False


def play(kind):
    """A short system sound: attention for a pause, a softer one for ready. Never raises."""
    try:
        import winsound
        alias = "SystemExclamation" if kind == "pause" else "SystemAsterisk"
        winsound.PlaySound(alias, winsound.SND_ALIAS | winsound.SND_ASYNC)
    except (ImportError, RuntimeError, OSError):
        pass


# ---- event claims -----------------------------------------------------------------------------------------

def events(db):
    return db.execute("SELECT * FROM study_events WHERE id=1").fetchone()


def claim(db, column, seq):
    """Atomically take one delivery. True for exactly one caller per episode."""
    assert column in ("tg_pause", "tg_ready", "snd_pause", "snd_ready") and seq in ("pause_seq", "ready_seq")
    with db:
        return db.execute(f"UPDATE study_events SET {column}={seq} WHERE id=1 AND {column}<{seq}").rowcount == 1


def release(db, column, seq_value):
    """Give a claim back after a failed delivery so the next tick retries it."""
    assert column in ("tg_pause", "tg_ready", "snd_pause", "snd_ready")
    with db:
        db.execute(f"UPDATE study_events SET {column}=? WHERE id=1 AND {column}>?", (seq_value - 1, seq_value - 1))


class Clearing:
    """Samples the workload protection condition while a pause waits and raises 'ready' once it has stayed clear."""

    def __init__(self, config, blocked=blocking_kind, clock=time.monotonic):
        self.config, self.blocked, self.clock = config, blocked, clock
        self.streak, self.last = 0, None

    def poll(self, db):
        if not jobs.workload_pause(db):
            self.streak, self.last = 0, None
            return False
        now = self.clock()
        if self.last is None:
            self.last = now  # A new pause: the first sample is one full gap after it began.
            return False
        if now - self.last < CLEAR_SAMPLE_GAP:
            return False
        self.last = now
        if self.blocked(self.config):
            self.streak = 0
            return False
        self.streak += 1
        return self.streak >= CLEAR_SAMPLES and jobs.mark_ready(db)


# ---- Telegram ---------------------------------------------------------------------------------------------

def digest(*parts):
    return hashlib.sha1(json.dumps(parts, sort_keys=True, default=str).encode()).hexdigest()[:16]


def track(db, chat, message_id, text, rows, now=None):
    """Remember the message that currently shows the Study dashboard, with what it displays."""
    with db:
        db.execute("""UPDATE study_dashboard SET chat=?,message_id=?,digest=?,coarse=?,edited=? WHERE id=1""",
                   (chat, message_id, digest(text, rows), digest(rows), now or time.time()))


def untrack(db, message_id=None):
    """Stop editing a message once the owner navigates away (only if it is the one being kept current)."""
    with db:
        db.execute("""UPDATE study_dashboard SET chat=NULL,message_id=NULL,digest='',coarse='' WHERE id=1
                   AND (? IS NULL OR message_id=?)""", (message_id, message_id))


def tracked(db):
    return db.execute("SELECT * FROM study_dashboard WHERE id=1").fetchone()


def pause_text(db):
    data = jobs.snapshot(db)
    kind = jobs.workload_pause(db) or events(db)["pause_kind"]
    reason = {"fullscreen": "a full-screen application is active", "load": "the computer is under heavy load"}.get(
        kind, "of the system workload")
    return (f"⏸ Study processing paused because {reason}.\n"
            f"Progress is kept: {data['processed']}/{data['total']} processed, {data['confirmed']} confirmed.\n"
            "I will tell you when it is clear. It will not resume by itself.")


def ready_text(db):
    data = jobs.snapshot(db)
    return (f"✅ The system is clear again. Study processing is ready to resume "
            f"({data['processed']}/{data['total']} processed, {data['confirmed']} confirmed).\n"
            "Tap Resume to continue.")


class Watcher:
    """One cheap periodic check. `connect` returns a fresh sqlite connection; `bot` is optional (desktop has none)."""

    def __init__(self, connect, *, bot=None, config=None, sound=True, player=play, session=interactive_session,
                 clock=time.time, blocked=blocking_kind, monotonic=time.monotonic):
        self.connect, self.bot, self.player, self.session, self.clock = connect, bot, player, session, clock
        self.sound = sound
        self.clearing = Clearing(config, blocked, monotonic)
        self.last_token = None
        self.last_full = 0.0
        self.hold_until = 0.0  # Telegram rate limit or outage: no Telegram call before this time
        self.api_calls = 0

    # -- one tick -------------------------------------------------------------------------------------------

    def tick(self):
        """Run every check once and return the number of seconds to wait before the next tick."""
        db = self.connect()
        try:
            token = jobs.change_token(db)
            self.clearing.poll(db)
            self.play_sounds(db)
            if self.bot is not None and self.clock() >= self.hold_until:
                self.notify(db)
                self.refresh(db, token)
            watched = token[0] in jobs.ACTIVE or token[3] or (self.bot is not None and tracked(db)["message_id"])
            return ACTIVE_DELAY if watched else IDLE_DELAY
        finally:
            db.close()

    # -- desktop sound --------------------------------------------------------------------------------------

    def play_sounds(self, db):
        if not self.sound or not self.session():
            return  # Not the interactive session: leave the claim for a process that can be heard.
        current = events(db)
        if current["snd_pause"] < current["pause_seq"]:
            if claim(db, "snd_pause", "pause_seq") and not current["quiet"] and jobs.workload_pause(db):
                self.player("pause")
        if current["snd_ready"] < current["ready_seq"]:
            if claim(db, "snd_ready", "ready_seq") and jobs.workload_pause(db):
                self.player("ready")

    # -- Telegram notices -----------------------------------------------------------------------------------

    def notify(self, db):
        from .telegram import account
        from .telegram_ui import button
        owner = account(db)
        if not owner or self.bot is None:
            return
        current = events(db)
        for column, seq, build, rows in (
                ("tg_pause", "pause_seq", pause_text, [[button("📖 Study dashboard", "m:s")]]),
                ("tg_ready", "ready_seq", ready_text, [[button("▶ Resume", "c:r"), button("📖 Study dashboard", "m:s")]])):
            if current[column] >= current[seq] or not claim(db, column, seq):
                continue
            # Skip notices that are no longer true (resumed or cancelled meanwhile) and flapping repeats.
            if not jobs.workload_pause(db) or (column == "tg_pause" and current["quiet"]):
                continue
            try:
                self.bot.call("sendMessage", chat_id=owner["owner"], text=build(db),
                              reply_markup={"inline_keyboard": rows}, link_preview_options={"is_disabled": True})
                self.api_calls += 1
            except Rejected as exc:
                release(db, column, current[seq])
                self.hold_until = self.clock() + (exc.retry_after or RETRY_DELAY)
                return
            except TelegramError:
                release(db, column, current[seq])
                self.hold_until = self.clock() + RETRY_DELAY
                return

    # -- live dashboard message -----------------------------------------------------------------------------

    def refresh(self, db, token):
        from .telegram_ui import study_screen
        shown = tracked(db)
        if not shown["message_id"] or self.bot is None:
            self.last_token = None
            return
        now = self.clock()
        if token == self.last_token and now - self.last_full < FULL_CHECK:
            return
        text, rows = study_screen(db)
        if digest(text, rows) == shown["digest"]:
            self.last_token, self.last_full = token, now
            return
        gap = STATE_EDIT_GAP if digest(rows) != shown["coarse"] else PROGRESS_EDIT_GAP
        if now - shown["edited"] < gap:
            return  # Debounce: the change stays pending and the next tick applies the latest state.
        try:
            self.bot.call("editMessageText", chat_id=shown["chat"], message_id=shown["message_id"], text=text[:4000],
                          reply_markup={"inline_keyboard": rows}, link_preview_options={"is_disabled": True})
            self.api_calls += 1
        except Rejected as exc:
            if "not modified" in exc.description:
                pass
            elif exc.retry_after:
                self.hold_until = now + exc.retry_after
                return
            else:  # Deleted, too old or otherwise not editable: stop touching it and do not post a replacement.
                untrack(db, shown["message_id"])
                return
        except TelegramError:
            self.hold_until = now + RETRY_DELAY
            return
        track(db, shown["chat"], shown["message_id"], text, rows, now)
        self.last_token, self.last_full = token, now
