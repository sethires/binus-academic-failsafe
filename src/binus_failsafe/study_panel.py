"""Controls for the local dashboard's finite study worker."""
import sqlite3
import tkinter as tk
from tkinter import messagebox, ttk
from tkinter.scrolledtext import ScrolledText

from . import study_jobs as jobs


class BatchPanel(ttk.Frame):
    def __init__(self,parent,refresh):
        super().__init__(parent)
        self.refresh_records = refresh
        self.timer = None
        self.token = None
        self.previous = None
        self.failures = []
        self.data = {}
        head = ttk.Frame(self)
        head.pack(fill="x")
        head.columnconfigure(0,weight=1)
        self.summary = ttk.Label(head,style="Muted.TLabel",justify="left")
        self.summary.grid(row=0,column=0,sticky="w")
        head.bind("<Configure>",lambda e:self.summary.configure(wraplength=max(240,e.width-330)))
        self.automatic = tk.BooleanVar(master=self)
        ttk.Checkbutton(head,text="Process new materials automatically",
                        variable=self.automatic,command=lambda:self.change("Setting")).grid(row=0,column=1,sticky="e")
        self.progress = ttk.Progressbar(self,maximum=100)
        self.progress.pack(fill="x",pady=(4,2))
        self.current = ttk.Label(self,wraplength=660,style="Muted.TLabel")
        self.current.pack(anchor="w")
        controls = ttk.Frame(self)
        controls.pack(anchor="w",pady=3,fill="x")
        self.buttons = {}
        for action in jobs.PROCESS_SCOPES:
            button = ttk.Button(controls,text=action,command=lambda a=action:self.change(a))
            button.pack(side="left",padx=(0,4))
            self.buttons[action] = button
        self.secondary = ttk.Frame(controls)
        self.secondary.pack(side="left",padx=(12,0))
        for column,action in enumerate(("Pause","Resume","Cancel","Retry Failed")):
            button = ttk.Button(self.secondary,text=action,command=lambda a=action:self.change(a))
            button.grid(row=0,column=column,padx=(0,4))
            self.buttons[action] = button
        self.errors = ttk.Button(self.secondary,text="See reasons",command=self.show_failures)
        self.errors.grid(row=0,column=4)
        self.bind("<Map>",lambda _:self.read())
        self.bind("<Unmap>",lambda _:self.stop_timer())
        self.bind("<Destroy>",lambda _:self.stop_timer())
        self.read()

    def stop_timer(self):
        if self.timer is not None:
            self.after_cancel(self.timer)
            self.timer = None

    def schedule(self):
        """Poll while visible: fast during a batch, slowly otherwise, so a command from Telegram appears unprompted."""
        if self.timer is None and self.winfo_viewable():
            busy = self.data.get("state") in jobs.ACTIVE or self.data.get("pid")
            self.timer = self.after(2000 if busy else 5000,self.poll)

    def poll(self):
        self.timer = None
        try:
            with jobs.connection() as db:
                token = jobs.change_token(db)
        except (sqlite3.Error,OSError):
            token = None
        if token is not None and token==self.token and self.data.get("state")!="Running":
            self.schedule()  # Nothing changed: one cheap query, no redraw. A running batch redraws for its countdown.
        else:
            self.read()

    def change(self,action):
        try:
            with jobs.connection() as db:
                if action=="Setting":
                    jobs.set_automatic(db,self.automatic.get())
                else:
                    jobs.request(db,action)
        except (OSError,sqlite3.Error):
            messagebox.showerror("Study materials","The local queue is busy or unavailable. Try again.",parent=self)
        self.read()

    def read(self):
        self.stop_timer()
        try:
            with jobs.connection() as db:
                token = jobs.change_token(db)
                data = jobs.snapshot(db)
        except (sqlite3.Error,OSError):
            self.current.configure(text="Study progress could not be read. Refresh to try again.")
            self.token = None
            self.schedule()
            return
        self.data,self.token = data,token
        state,total,done = data["state"],data["total"],data["processed"]
        percent = round(100*done/total) if total else 0
        remaining = total-data["confirmed"]-data["optional"]-data["not_available"]
        parts = [state if total or state != "Idle" else "Ready",
                 f"{data['confirmed']} of {total} complete" if total else "Nothing processed yet"]
        for count,label in ((remaining,"left to do"),(data["not_available"],"not open yet"),(data["unsupported"],"unsupported"),
                            (data["review"]-data["unsupported"],"need your review"),(data["failed"],"failed")):
            if total and count > 0:
                parts.append(f"{count} {label}")
        self.summary.configure(text="   ·   ".join(parts))
        self.progress.configure(value=percent)
        active = state=="Running"
        detail = " · ".join(filter(None,(data["course"],data["current_title"],data["stage"]))) if active else data["detail"]
        eta = data["eta"]
        estimate = ""
        if active:
            estimate = "Estimating time…"
            if eta is not None:
                estimate = f"About {round(eta)} s remaining" if eta<60 else f"About {round(eta/60)} min remaining"
        line = "   ·   ".join(filter(None,(f"{done} of {total} checked ({percent}%)",detail,estimate)))
        self.current.configure(text=line)
        if state in ("Running","Queued","Paused","Deferred") or data["pid"]:
            self.current.pack(anchor="w",after=self.progress)
        else:
            self.current.pack_forget()
            self.summary.configure(text=self.summary.cget("text")+(f"   ·   {done} of {total} checked" if total else ""))
        self.automatic.set(bool(data["automatic"]))
        self.failures = data["failures"]+data["review_reasons"]
        self.errors.state(["!disabled" if self.failures else "disabled"])
        self.enable_controls()
        marker = (data["confirmed"],bool(data["pid"]))
        if self.previous and self.previous!=marker:
            self.after_idle(self.refresh_records)
        self.previous = marker
        self.schedule()

    def enable_controls(self):
        state = self.data.get("state","Idle")
        pid = self.data.get("pid")
        idle = state not in jobs.ACTIVE and not pid
        enabled = {name:idle for name in jobs.PROCESS_SCOPES}
        enabled.update({"Pause":state in ("Running","Queued","Deferred"),
                   "Resume":state in ("Paused","Deferred") and not pid,
                   "Cancel":state in jobs.ACTIVE,
                   "Retry Failed":idle and self.data.get("retryable",0)>0})
        for name,button in self.buttons.items():
            button.state(["!disabled" if enabled[name] else "disabled"])
            if name not in jobs.PROCESS_SCOPES:
                # Controls that cannot apply right now are hidden instead of greyed out.
                button.grid() if enabled[name] else button.grid_remove()
        if self.failures:
            self.errors.grid()
        else:
            self.errors.grid_remove()

    def show_failures(self):
        window = tk.Toplevel(self)
        window.title("Failures and unresolved requirements")
        content = ScrolledText(window,width=80,height=20,wrap="word",padx=10,pady=8)
        content.pack(fill="both",expand=True)
        content.insert("1.0","\n\n".join(self.failures))
        content.configure(state="disabled")
