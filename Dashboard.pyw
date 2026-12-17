"""Local BINUS dashboard with on-demand read-only LMS synchronization."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime
import ctypes
import json
import re
from pathlib import Path
import sqlite3
import subprocess
import tempfile
from threading import Event, Thread
import time
import sys
import tkinter as tk
from tkinter import ttk

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "src"))
from binus_failsafe.discovery import WIB, date_value
from binus_failsafe.dashboard_data import calendar_cell, calendar_token, records, timestamp
from binus_failsafe.dashboard_ui import THEME, Workspace, apply_style
from binus_failsafe.scheduler import native
from binus_failsafe.settings import load_settings
from binus_failsafe.study_sync import desktop_loop
from binus_failsafe.telegram import transport_health
from binus_failsafe.activity import active, counters, usage

VISIBLE_REFRESH_MS = 5 * 60 * 1000
FRESH_HOURS, STALE_HOURS = 26, 50  # the daily check runs once a day; two missed days is a problem
LEVEL_WORD = {"ok": "OK", "warn": "Attention", "bad": "Problem"}
LEVEL_COLOR = {"ok": THEME["ok"], "warn": THEME["warn"], "bad": THEME["bad"]}


def age_text(stamp, now):
    seconds = max(0, int((now - stamp).total_seconds()))
    if seconds < 3600:
        return f"{max(1, seconds // 60)} min"
    if seconds < 48 * 3600:
        return f"{seconds // 3600} h"
    return f"{seconds // 86400} d"


def health(now, run, attempt, control, tasks, telegram):
    """Plain-language status cells: (title, level, headline, detail). level is ok, warn or bad."""
    cells = []
    verified = date_value(run["observed_at"]) if run else None
    outcome = attempt["outcome"] if attempt else None
    if not verified:
        cells.append(("Data", "bad", "No data yet", "Use Sync now to read your BINUS records."))
    else:
        hours = (now - verified).total_seconds() / 3600
        level = ("bad" if hours >= STALE_HOURS else "warn" if hours >= FRESH_HOURS or outcome not in (None, "complete")
                 or run["material_status"] != "complete" else "ok")
        partial = run["material_status"] != "complete"
        errors = run["material_errors"] if "material_errors" in run.keys() else 0
        if hours >= FRESH_HOURS:
            headline = "Outdated"
            detail = "Deadlines may have changed. Use Sync now, or check BINUS directly."
        elif outcome == "failed":
            headline = "Last update failed"
            detail = "Deadlines shown are from " + age_text(verified, now) + " ago. Retrying automatically."
        elif partial or outcome not in (None, "complete"):
            headline = "Partly updated"
            current = "Deadlines are current. " if hours <= 6 else f"Deadlines were last checked {age_text(verified, now)} ago. "
            detail = current + (
                f"Materials for {errors} classroom{'s' if errors != 1 else ''} could not be updated; retrying automatically."
                if errors else "Some classroom materials could not be updated; retrying automatically.")
        else:
            headline = "Up to date"
            detail = "Deadlines, classes and materials are current."
        cells.append(("Data", level, headline, f"Checked {age_text(verified, now)} ago. " + detail))
    if outcome == "complete":
        cells.append(("Sign-in", "ok", "Valid at last sync", "The last sync reached BINUS without a sign-in request."))
    elif outcome:
        cells.append(("Sign-in", "warn", "Not confirmed", f"The last sync ended {outcome}. Use Test sign-in to check."))
    else:
        cells.append(("Sign-in", "warn", "Not checked yet", "Use Test sign-in to check it now."))
    if tasks is None:
        cells.append(("Updates", "bad", "Unavailable", "Windows Task Scheduler could not be read."))
    else:
        states = [task["state"] for task in tasks]
        upcoming = [date_value(task["next"]) for task in tasks[:2] if task["next"] and control["enabled"]]
        nxt = timestamp(min(upcoming).isoformat()) if upcoming else "no timed run"
        if -1 in states:
            cells.append(("Updates", "bad", "Not installed", "Use Tools → Monitoring → Enable scheduling."))
        elif not control["enabled"] or 1 in states[:2]:
            cells.append(("Updates", "warn", "Off", "Automatic updates are off. Use Tools → Monitoring → Enable scheduling."))
        elif 4 in states[:2]:
            cells.append(("Updates", "ok", "Running now", f"Next automatic update {nxt}"))
        else:
            cells.append(("Updates", "ok" if states[0] in (2, 3) else "warn", "Automatic", f"Next automatic update {nxt}"))
    cells.append(("Telegram", *telegram))
    return cells


def snapshot(metrics=True, task_cache=None, force=False):
    path = ROOT / "data" / "database" / "academic.sqlite3"
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=3)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        groups = records(db)
        run = db.execute("SELECT observed_at,material_status,material_errors FROM sync_runs ORDER BY id DESC LIMIT 1").fetchone()
        control = db.execute("SELECT enabled,last_finished,last_result FROM scheduler_state WHERE id=1").fetchone()
        last_attempt = None
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='sync_attempt_log'").fetchone():
            last_attempt = db.execute("""SELECT finished,outcome FROM sync_attempt_log WHERE finished IS NOT NULL
                ORDER BY id DESC LIMIT 1""").fetchone()
        calendar = calendar_cell(db, datetime.now(WIB))
        telegram = transport_health(db, datetime.now(WIB))
    tasks = None
    try:
        if force or not task_cache or time.monotonic() >= task_cache["refresh_at"]:
            tasks = json.loads(native("DashboardStatus"))
            if task_cache is not None:
                running = any(t["state"] in (2, 4) for t in tasks)
                task_cache.update(tasks=tasks, refresh_at=time.monotonic() + (5 if running else 45))
        else:
            tasks = task_cache["tasks"]
    except Exception:
        tasks = None
    now = datetime.now(WIB)
    cells = health(now, run, last_attempt, control, tasks, telegram) + [calendar]
    status = "Idle"
    if tasks and 4 in (tasks[0]["state"], tasks[1]["state"]):
        status = "Running now"
    elif tasks and 2 in (tasks[0]["state"], tasks[1]["state"]):
        status = "Queued"
    if metrics:
        workers, performance = usage()
    else:
        _, workers, _ = counters(labels_only=True)
        performance = "Turn on System details to sample CPU and RAM."
    if "Academic sync" in workers:
        status = "Sync running"
    if "Processing study materials" in workers:
        status = "Processing study materials"
    return dict(status=status, cells=cells, groups=groups, performance=performance)


class Dashboard:
    def __init__(self, root):
        self.root = root
        self.scale = apply_style(root)
        px = lambda value: int(value * self.scale)
        root.title("BINUS Fail-Safe")
        root.geometry(f"{px(1200)}x{px(800)}")
        root.minsize(px(900), px(660))
        bar = tk.Frame(root, bg=THEME["surface"], padx=px(20), pady=px(10),
                       highlightthickness=1, highlightbackground=THEME["rule"])
        bar.pack(fill="x")
        tk.Label(bar, text="BINUS Fail-Safe", bg=THEME["surface"], fg=THEME["ink"],
                 font=("Segoe UI Semibold", 14)).pack(side="left")
        self.state = tk.Label(bar, text="", bg=THEME["surface"], fg=THEME["muted"], font=("Segoe UI", 10))
        self.state.pack(side="left", padx=16)
        self.button = ttk.Button(bar, text="Refresh", command=self.refresh)
        self.button.pack(side="right")
        self.child = None
        self.sync_button = ttk.Button(bar, text="Sync now", style="Accent.TButton", command=self.sync_now)
        self.sync_button.pack(side="right", padx=8)
        main = ttk.Frame(root, padding=(px(20), px(12), px(20), px(8)))
        main.pack(fill="both", expand=True)
        strip = ttk.Frame(main)
        strip.pack(fill="x", pady=(0, px(10)))
        self.cells = {}
        for column, title in enumerate(("Data", "Sign-in", "Updates", "Telegram", "Calendar")):
            strip.columnconfigure(column, weight=1, uniform="cells")
            card = ttk.Frame(strip, style="Card.TFrame", padding=(px(12), px(6)))
            card.grid(row=0, column=column, sticky="nsew", padx=(0 if column == 0 else px(8), 0))
            head = tk.Frame(card, bg=THEME["surface"])
            head.pack(fill="x")
            dot = tk.Label(head, text="●", bg=THEME["surface"], fg=THEME["muted"], font=("Segoe UI", 10))
            dot.pack(side="left")
            tk.Label(head, text=title, bg=THEME["surface"], fg=THEME["ink"],
                     font=("Segoe UI Semibold", 10)).pack(side="left", padx=(4, 0))
            word = tk.Label(head, text="", bg=THEME["surface"], fg=THEME["muted"], font=("Segoe UI", 9))
            word.pack(side="right")
            headline = tk.Label(card, text="Loading…", bg=THEME["surface"], fg=THEME["ink"], anchor="w",
                                font=("Segoe UI Semibold", 11))
            headline.pack(fill="x", pady=(2, 0))
            detail = tk.Label(card, text="", bg=THEME["surface"], fg=THEME["muted"], anchor="w", justify="left",
                              font=("Segoe UI", 9), wraplength=px(230))
            detail.pack(fill="x")
            card.bind("<Configure>", lambda e, d=detail: d.configure(wraplength=max(120, e.width - px(28))))
            self.cells[title] = (dot, word, headline, detail)
        foot = ttk.Frame(main)
        foot.pack(side="bottom", fill="x", pady=(8, 0))
        self.footer = ttk.Label(foot, style="Small.TLabel")
        self.footer.pack(side="left")
        self.feedback = ttk.Label(foot, style="Muted.TLabel")
        self.feedback.pack(side="left", padx=16)
        self.expanded = tk.BooleanVar(value=False)
        ttk.Checkbutton(foot, text="System details", variable=self.expanded,
                        command=self.toggle_metrics).pack(side="right")
        self.details = ttk.Label(main, style="Small.TLabel", justify="left")
        self.foot = foot
        self.workspace = Workspace(main, self.feedback, self.sync_now, refresh_batch=lambda: self.refresh(False))
        ttk.Button(self.cells["Sign-in"][0].master.master, text="Test sign-in", style="Quiet.TButton",
                   command=lambda: self.workspace.run("Check sign-in", "auth-check")).pack(anchor="w", pady=(4, 0))
        self.pool = ThreadPoolExecutor(max_workers=1)
        self.timer = None
        self.task_cache = {}
        self.visible = False
        self.reading = False
        self.refresh_needed = False
        self.closed = Event()
        root.protocol("WM_DELETE_WINDOW", self.close)
        root.bind("<Map>", self.on_visibility, add="+")
        root.bind("<Unmap>", self.on_visibility, add="+")
        root.bind("<F5>", lambda _: self.refresh())
        self.calendar_seen = None
        root.after(3000, self.watch_calendar)
        if root.winfo_ismapped():
            self.visible = True
            self.refresh()

    def watch_calendar(self):
        """Reflect Calendar scheduling changes (made from Telegram or the worker) without waiting for the 5-minute refresh."""
        try:
            if self.visible and not self.closed.is_set():
                path = ROOT / "data" / "database" / "academic.sqlite3"
                with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
                    db.row_factory = sqlite3.Row
                    token = calendar_token(db)
                if self.calendar_seen is not None and token != self.calendar_seen and not self.reading:
                    self.refresh(False)
                self.calendar_seen = token
        except (sqlite3.Error, OSError, TypeError):
            pass
        if not self.closed.is_set():
            self.root.after(3000, self.watch_calendar)

    def on_visibility(self,event):
        if event.widget is not self.root:
            return
        visible = event.type == tk.EventType.Map
        if self.visible == visible:
            return
        self.visible = visible
        self.cancel_timer()
        if visible:
            self.refresh()

    def cancel_timer(self):
        if self.timer is not None:
            self.root.after_cancel(self.timer)
            self.timer = None

    def toggle_metrics(self):
        if self.expanded.get():
            self.details.pack(before=self.foot, side="bottom", fill="x")
            if self.button.instate(["!disabled"]):
                self.refresh(False)
        else:
            self.details.pack_forget()

    def close(self):
        self.closed.set()
        self.cancel_timer()
        if self.child is not None:
            self.diagnostic.close()
        self.workspace.actions.shutdown(wait=False,cancel_futures=True)
        self.pool.shutdown(wait=False,cancel_futures=True)
        self.root.destroy()

    def sync_now(self):
        self.start_worker()

    def start_worker(self):
        if self.child is not None or self.sync_button.instate(["disabled"]):
            return
        self.diagnostic = tempfile.TemporaryFile()
        try:
            self.child = subprocess.Popen([str(ROOT / ".venv/Scripts/python.exe"), "-E", "-s", "-m",
                                           "binus_failsafe", "sync", "--read-only"], cwd=ROOT/"src",
                                          stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=self.diagnostic,
                                          creationflags=subprocess.CREATE_NO_WINDOW)
        except OSError:
            self.diagnostic.close()
            self.feedback.configure(text="Could not start the sync. Try again in a moment.")
            return
        self.sync_button.state(["disabled"])
        self.workspace.set_sync_available(False)
        self.feedback.configure(text="Sync started. You can close this window; it keeps running.")
        def finished(code):
            self.child = None
            message = {0:"Sync finished. Everything is up to date.",
                       3:"Sync finished, but some classroom materials could not be updated. Deadlines are current; it will retry automatically."}.get(
                code,"Sync could not finish. Another sync may be running, or BINUS needs you to sign in (Tools → Check sign-in).")
            self.diagnostic.seek(0)
            error = self.diagnostic.read(8192).decode(errors="replace").strip()
            self.diagnostic.close()
            if code and re.fullmatch(r"LMS (cards|roster|sessions) response returned HTTP \d{3}\.|Another session operation is in progress\.",error):
                message = error + " Showing your last saved data."
            self.feedback.configure(text=message)
            self.sync_button.state(["!disabled"])
            self.workspace.set_sync_available(True)
            self.refresh()

        def wait_for_worker(process):
            code = process.wait()
            if not self.closed.is_set():
                try:
                    self.root.after(0,finished,code)
                except (tk.TclError,RuntimeError):
                    pass  # The window closed as the worker was exiting.
        Thread(target=wait_for_worker,args=(self.child,),daemon=True).start()

    def show_cells(self, cells):
        for title, level, headline, detail in cells:
            dot, word, head, text = self.cells[title]
            dot.configure(fg=LEVEL_COLOR[level])
            word.configure(text=LEVEL_WORD[level], fg=LEVEL_COLOR[level])
            head.configure(text=headline)
            text.configure(text=detail)

    def refresh(self,force=True):
        self.cancel_timer()
        if not self.visible or self.closed.is_set():
            return
        if self.reading:
            self.refresh_needed = True
            return
        self.reading = True
        self.refresh_needed = False
        self.button.state(["disabled"])
        self.footer.configure(text="Checking your saved data…")
        job = self.pool.submit(snapshot,self.expanded.get(),self.task_cache,force)
        def finish():
            if not job.done():
                self.root.after(100,finish)
                return
            try:
                view = job.result()
                self.show_cells(view["cells"])
                self.state.configure(text=view["status"] if view["status"] != "Idle" else "")
                self.details.configure(text="BINUS processes   " + view["performance"])
                busy = self.child is not None or view["status"] in ("Running now","Sync running","Queued","Processing study materials")
                self.sync_button.state(["disabled" if busy else "!disabled"])
                self.workspace.set_sync_available(not busy)
                self.workspace.update(view["groups"])
                self.footer.configure(text="Checked " + datetime.now(WIB).strftime("%H:%M") + "  ·  refreshes every 5 minutes  ·  F5 to refresh now")
            except Exception:
                self.state.configure(text="Data unavailable")
                self.footer.configure(text="Your saved data could not be read. Press F5 to try again.")
            self.button.state(["!disabled"])
            self.reading = False
            if self.visible:
                if self.refresh_needed:
                    self.refresh()
                else:
                    self.timer = self.root.after(VISIBLE_REFRESH_MS,lambda:self.refresh(False))
        finish()


if __name__ == "__main__":
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)  # crisp text at 125% and 150% display scaling
    except (AttributeError, OSError):
        pass
    window = tk.Tk()
    def restore():
        window.after(0, lambda: (window.deiconify(), window.lift()))
    with active("Dashboard",restore):
        Dashboard(window)
        # Plays the pause/ready sounds in this interactive session; never starts or resumes processing.
        stop_watch = Event()
        Thread(target=desktop_loop,args=(load_settings().schedule,stop_watch),name="study-watch",daemon=True).start()
        try:
            window.mainloop()
        finally:
            stop_watch.set()
