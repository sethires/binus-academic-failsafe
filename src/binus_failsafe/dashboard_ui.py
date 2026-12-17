"""Navigation and owner-initiated controls for the Windows dashboard."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import re
import sqlite3
import subprocess
import tkinter as tk
from tkinter import messagebox, ttk
from tkinter.scrolledtext import ScrolledText
import webbrowser

from .dashboard_data import COLUMNS
from .telegram import COMMANDS
from .settings import ROOT
from .telegram_api import Bot, credential

RUNTIME = [str(ROOT / ".venv/Scripts/python.exe"), "-E", "-s", "-X", "utf8", "-m", "binus_failsafe"]
HINT = {
    "Upcoming": "Select a deadline to see instructions or open BINUS.",
    "Overdue & missed": "Open a row for dated LMS evidence. A completed entry alone cannot tell us whether you submitted late.",
    "All assignments": "Every assessment in the latest verified snapshot, including completed work and undated items.",
    "Courses": "Open a class component to visit its verified BINUS course page.",
    "Sync history": "The latest 100 sync attempts and earlier saved snapshots. Open a row for its result, transfers and material errors.",
}
EMPTY = {
    "Upcoming": "No upcoming unfinished assignments in the latest snapshot.",
    "Overdue & missed": "No overdue or potentially missed work in the available records.",
}


def bot_link():
    path = ROOT / "data/database/academic.sqlite3"
    with closing(sqlite3.connect(path.as_uri()+"?mode=ro",uri=True)) as db:
        paired = db.execute("SELECT bot FROM telegram_account WHERE id=1").fetchone()
    if not paired:
        raise ValueError("Use Pair Telegram first.")
    bot = Bot(credential())
    if bot.id != paired[0]:
        raise ValueError("The stored credential does not match the paired bot.")
    me = bot.call("getMe")
    name = me.get("username","")
    if me.get("id") != paired[0] or not re.fullmatch(r"[A-Za-z0-9_]{5,32}",name):
        raise ValueError("Telegram could not verify the paired bot.")
    return "https://t.me/"+name


def command_output(args):
    result = subprocess.run([*RUNTIME,*args],cwd=ROOT/"src",stdin=subprocess.DEVNULL,
        capture_output=True,encoding="utf-8",errors="replace",creationflags=subprocess.CREATE_NO_WINDOW,
        timeout=1200)
    return ("Finished" if result.returncode == 0 else f"Action stopped (exit {result.returncode})") + "\n\n" + (result.stdout+result.stderr).strip()


THEME = dict(canvas="#f3f5f4", surface="#ffffff", ink="#17282a", muted="#586b6e", rule="#d3dcda",
             accent="#1b5456", accent_dark="#133f41", accent_soft="#d6e7e5",
             overdue="#f8dcd8", urgent="#fde6cf", soon="#fdf3cc",
             ok="#2e7d4f", warn="#9a6200", bad="#b3261e")
BASE_SCALING = 96 / 72  # Tk scaling at 100% Windows display scale


def display_scale(widget):
    return float(widget.tk.call("tk", "scaling")) / BASE_SCALING


def apply_style(root):
    """One set of fonts and colours for the whole dashboard. Returns the display scale (1.0 at 100%)."""
    from tkinter import font as tkfont
    scale = display_scale(root)
    style = ttk.Style(root)
    style.theme_use("clam")
    for name in ("TkDefaultFont", "TkTextFont", "TkMenuFont", "TkHeadingFont", "TkCaptionFont"):
        tkfont.nametofont(name).configure(family="Segoe UI", size=10)
    base, semi = ("Segoe UI", 10), ("Segoe UI Semibold", 10)
    root.configure(bg=THEME["canvas"])
    style.configure(".", background=THEME["canvas"], foreground=THEME["ink"], font=base,
                    bordercolor=THEME["rule"], focuscolor=THEME["accent"], lightcolor=THEME["rule"],
                    darkcolor=THEME["rule"], troughcolor=THEME["rule"])
    style.configure("TLabel", background=THEME["canvas"])
    style.configure("Muted.TLabel", foreground=THEME["muted"])
    style.configure("Small.TLabel", foreground=THEME["muted"], font=("Segoe UI", 9))
    style.configure("Card.TFrame", background=THEME["surface"], bordercolor=THEME["rule"], relief="solid", borderwidth=1)
    style.configure("TButton", padding=(12, 5), background=THEME["surface"], relief="flat", borderwidth=1,
                    bordercolor="#9fb1af")
    style.map("TButton", background=[("disabled", THEME["canvas"]), ("pressed", THEME["accent_soft"]),
                                      ("active", "#e9efee")],
              foreground=[("disabled", "#8a9a9c")])
    style.configure("Quiet.TButton", padding=(8, 2), background="#eaf0ef", bordercolor="#c3d0ce")
    style.map("Quiet.TButton", background=[("active", "#dde8e6"), ("pressed", THEME["accent_soft"])])
    style.configure("TNotebook", background=THEME["canvas"], bordercolor=THEME["rule"])
    style.configure("TNotebook.Tab", padding=(14, 6), background="#e3eae9", font=base)
    style.map("TNotebook.Tab", background=[("selected", THEME["surface"])], font=[("selected", semi)])
    style.configure("Accent.TButton", background=THEME["accent"], foreground="white", font=semi)
    style.map("Accent.TButton", background=[("disabled", "#a9c0bf"), ("pressed", THEME["accent_dark"]),
                                             ("active", THEME["accent_dark"])],
              foreground=[("disabled", "white")])
    for name, pad, font in (("Tab.Toolbutton", (16, 7), semi), ("Sub.Toolbutton", (10, 4), base)):
        style.configure(name, padding=pad, font=font, background=THEME["canvas"], foreground=THEME["muted"],
                        relief="flat", borderwidth=0)
        style.map(name, background=[("selected", THEME["accent"] if name.startswith("Tab") else THEME["accent_soft"]),
                                    ("active", "#e3eae9")],
                  foreground=[("selected", "white" if name.startswith("Tab") else THEME["accent"]),
                              ("active", THEME["ink"])])
    style.configure("Treeview", rowheight=int(28 * scale), background=THEME["surface"],
                    fieldbackground=THEME["surface"], bordercolor=THEME["rule"], borderwidth=1)
    style.map("Treeview", background=[("selected", "#bcd7d4")], foreground=[("selected", THEME["ink"])])
    style.configure("Treeview.Heading", background="#e6edec", font=semi, padding=(8, 5), relief="flat")
    style.configure("Horizontal.TProgressbar", background=THEME["accent"], troughcolor=THEME["rule"],
                    bordercolor=THEME["rule"], lightcolor=THEME["accent"], darkcolor=THEME["accent"])
    style.configure("TEntry", fieldbackground=THEME["surface"], padding=4)
    style.configure("TCombobox", fieldbackground=THEME["surface"], padding=4, bordercolor="#9fb1af")
    style.map("TCombobox", fieldbackground=[("readonly", THEME["surface"])], foreground=[("readonly", THEME["ink"])],
              background=[("readonly", THEME["surface"])])
    style.configure("TCheckbutton", background=THEME["canvas"])
    return scale


NAVIGATION = {
    "Deadlines": ("Upcoming", "Overdue & missed", "All assignments"),
    "Study": ("Study Materials",),
    "Courses": ("Courses",),
    "Activity": ("Sync history",),
    "Tools": ("Tools & Telegram",),
}
LABELS = {"Upcoming": "To do", "Overdue & missed": "Overdue history", "All assignments": "All items",
          "Study Materials": "Process materials"}
HINT.update({
    "Upcoming": "Rows are shaded by urgency. Virtual classes are scheduled attendance; the rest are deadlines. "
                "'Assignment page' is a verified direct link; 'Classroom' or 'Class list (no direct link)' is the fallback.",
    "Overdue & missed": "Past deadlines that were not completed when last seen. Open a row for the dated LMS evidence.",
    "All assignments": "Every assessment in the latest verified snapshot, including completed work.",
    "Study Materials": "BINUS status = completion recorded by the LMS. "
                       "Processing = whether Process All can handle it now.",
})
EMPTY["Study Materials"] = "No matching study materials in the saved classroom records."
STUDY_FILTERS = {"All materials":None,"Lecture notes":"Lecture Notes","Slides":"Slide","Videos":"Video",
                 "Supplementary materials":"Supporting Material","Other resources":""}
TIER_TAGS = {"overdue": THEME["overdue"], "urgent": THEME["urgent"], "soon": THEME["soon"]}
WIDE = ("Item", "Resource", "Material", "Course", "Title")


class Workspace:
    def __init__(self, parent, feedback, sync_study=None, refresh_batch=None):
        self.parent, self.feedback = parent, feedback
        self.scale = display_scale(parent)
        self.actions = ThreadPoolExecutor(max_workers=1)
        self.busy = False
        self.groups = {name: [] for name in COLUMNS}
        self.section = ""
        self.loaded = False
        self.buttons = {}
        self.sections = {}
        self.filters = {}
        self.shown = {}
        self.chips = {}
        self.include_completed = tk.BooleanVar(master=parent)
        self.study_filter = tk.StringVar(master=parent,value="All materials")
        self.tier_filter = tk.StringVar(master=parent,value="")
        self.group_var = tk.StringVar(master=parent)
        self.sync_study = sync_study
        self.refresh_batch = refresh_batch
        self.batch = None
        self.sync_available = False
        self.study_button = None
        self.menu = tk.Menu(parent,tearoff=False)
        nav = ttk.Frame(parent)
        nav.pack(fill="x",pady=(0,8))
        for name in NAVIGATION:
            button = ttk.Radiobutton(nav,text=name,style="Tab.Toolbutton",variable=self.group_var,value=name,
                takefocus=True,command=lambda n=name:self.show(self.sections.get(n,NAVIGATION[n][0])))
            button.pack(side="left",padx=(0,4))
            button.bind("<Left>",lambda _:self.move_tab(-1))
            button.bind("<Right>",lambda _:self.move_tab(1))
            self.buttons[name] = button
        self.content = ttk.Frame(parent)
        self.content.pack(fill="both",expand=True)
        top = parent.winfo_toplevel()
        top.bind("<Control-f>",self.focus_search)
        for number,name in enumerate(NAVIGATION,1):
            top.bind(f"<Control-Key-{number}>",lambda _,n=name:self.go(n))
        self.show("Upcoming")

    def px(self,value):
        return int(value*self.scale)

    def go(self,group):
        self.show(self.sections.get(group,NAVIGATION[group][0]))
        return "break"

    def move_tab(self,step):
        names = list(NAVIGATION)
        target = names[(names.index(self.group_var.get())+step)%len(names)]
        self.go(target)
        self.buttons[target].focus_set()
        return "break"

    def focus_search(self,event=None):
        if self.section in COLUMNS:
            self.search_box.focus_set()
            self.search_box.selection_range(0,"end")
        return "break"

    def counts(self):
        upcoming = self.groups["Upcoming"]
        return dict(overdue=sum(e.tier=="overdue" for e in upcoming),
                    urgent=sum(e.tier=="urgent" for e in upcoming),
                    soon=sum(e.tier=="soon" for e in upcoming),
                    later=len(upcoming))

    def filter_tier(self,tier):
        self.tier_filter.set(tier)
        if self.section!="Upcoming":
            self.show("Upcoming")
        else:
            self.draw()

    def build_chips(self,parent):
        row = ttk.Frame(parent)
        row.pack(fill="x",pady=(0,8))
        self.chips = {}
        for key,label,color,action in (
                ("overdue","Overdue",THEME["overdue"],lambda:self.filter_tier("overdue")),
                ("urgent","Due within 24 h",THEME["urgent"],lambda:self.filter_tier("urgent")),
                ("soon","Due within 72 h",THEME["soon"],lambda:self.filter_tier("soon")),
                ("later","All to do",THEME["surface"],lambda:self.filter_tier(""))):
            chip = tk.Button(row,anchor="w",justify="left",relief="solid",borderwidth=1,bg=color,
                activebackground=color,fg=THEME["ink"],cursor="hand2",takefocus=True,
                padx=self.px(12),pady=self.px(6),font=("Segoe UI Semibold",10),command=action)
            chip.pack(side="left",padx=(0,8))
            self.chips[key] = (chip,label)

    def show(self, name):
        if self.section in COLUMNS:
            self.filters[self.section] = self.search.get()
        group = next(key for key,sections in NAVIGATION.items() if name in sections)
        self.sections[group] = name
        self.section = name
        self.group_var.set(group)
        for child in self.content.winfo_children():
            child.destroy()
        self.batch = None
        self.study_button = None
        self.chips = {}
        self.tabs = {}
        if len(NAVIGATION[group])>1:
            strip = ttk.Frame(self.content)
            strip.pack(fill="x",pady=(0,6))
            self.tab_choice = tk.StringVar(value=name)
            for page in NAVIGATION[group]:
                tab = ttk.Radiobutton(strip,text=LABELS.get(page,page),style="Sub.Toolbutton",
                    variable=self.tab_choice,value=page,command=lambda n=page:self.show(n))
                tab.pack(side="left",padx=(0,4))
                self.tabs[page] = tab
        if name=="Tools & Telegram":
            self.tools()
            return
        if group=="Deadlines":
            if name!="Upcoming":
                self.tier_filter.set("")
            self.build_chips(self.content)
        hint = ttk.Label(self.content,text=HINT[name],style="Muted.TLabel",wraplength=self.px(780),justify="left")
        hint.pack(fill="x",anchor="w",pady=(0,6))
        hint.bind("<Configure>",lambda e:hint.configure(wraplength=max(200,e.width-4)))
        if name=="Study Materials" and self.refresh_batch:
            from .study_panel import BatchPanel
            self.batch = BatchPanel(self.content,self.refresh_batch)
            self.batch.pack(fill="x",pady=(0,6))
            self.batch.enable_controls()
        bar = ttk.Frame(self.content)
        bar.pack(fill="x",pady=(0,6))
        ttk.Label(bar,text="Search").pack(side="left")
        self.search = tk.StringVar(value=self.filters.get(name,""))
        self.search_box = ttk.Entry(bar,textvariable=self.search,width=24)
        self.search_box.pack(side="left",padx=6)
        self.search.trace_add("write",lambda *_:self.draw())
        self.search_box.bind("<Escape>",lambda _:(self.search.set(""),self.table.focus_set(),"break")[2])
        if name=="Study Materials":
            ttk.Checkbutton(bar,text="Include completed",variable=self.include_completed,command=self.draw).pack(side="left")
            categories = ttk.Combobox(bar,textvariable=self.study_filter,values=tuple(STUDY_FILTERS),state="readonly",width=22)
            categories.pack(side="left",padx=6)
            categories.bind("<<ComboboxSelected>>",lambda _:self.draw())
            ttk.Button(bar,text="Review & complete…",command=self.review_materials).pack(side="left",padx=4)
        self.count = ttk.Label(bar,style="Muted.TLabel")
        self.count.pack(side="right")
        if name=="Study Materials":
            self.study_totals = ttk.Label(self.content,style="Muted.TLabel")
            self.study_totals.pack(anchor="w",pady=(0,5))
        actions = ttk.Frame(self.content)
        actions.pack(side="bottom",fill="x",pady=(8,0))
        self.primary_button = ttk.Button(actions,style="Accent.TButton",command=self.activate)
        self.primary_button.pack(side="left")
        self.details_button = ttk.Button(actions,text="Details",command=self.open_selected)
        if name!="Sync history":
            self.details_button.pack(side="left",padx=6)
        if name=="Study Materials" and self.sync_study is not None:
            self.study_button = ttk.Button(actions,text="Refresh BINUS progress",command=self.sync_study)
            self.study_button.pack(side="right")
            self.set_sync_available(self.sync_available)
        frame = ttk.Frame(self.content)
        frame.pack(expand=True,fill="both")
        cols = COLUMNS[name]
        self.table = ttk.Treeview(frame,columns=cols,show="headings",selectmode="browse")
        for col in cols:
            wide = col in WIDE
            width = (280 if col in ("Item","Resource","Material") else 220 if col=="Course" else
                     240 if col=="Due (Jakarta)" else 190 if col in ("Deadline","Evidence","Opens","Started / snapshot") else
                     150 if col in ("Type","Kind") else 110)
            self.table.heading(col,text=col,anchor="w")
            self.table.column(col,width=self.px(width),minwidth=self.px(70),stretch=wide)
        for tier,color in TIER_TAGS.items():
            self.table.tag_configure(tier,background=color)
        y = ttk.Scrollbar(frame,orient="vertical",command=self.table.yview)
        x = ttk.Scrollbar(frame,orient="horizontal",command=self.table.xview)
        self.table.configure(yscrollcommand=y.set,xscrollcommand=x.set)
        frame.columnconfigure(0,weight=1)
        frame.rowconfigure(0,weight=1)
        self.table.grid(row=0,column=0,sticky="nsew")
        y.grid(row=0,column=1,sticky="ns")
        x.grid(row=1,column=0,sticky="ew")
        self.table.bind("<Double-1>",self.double_click)
        self.table.bind("<Return>",lambda _:self.activate())
        self.table.bind("<Button-3>",self.context_menu)
        self.table.bind("<Shift-F10>",self.context_menu)
        self.table.bind("<<TreeviewSelect>>",lambda _:self.update_actions())
        self.shown = {}
        self.draw()
        self.table.focus_set()

    def update(self, groups):
        self.groups, self.loaded = groups, True
        if self.batch:
            self.batch.read()
        self.set_sync_available(self.sync_available)
        if self.section in COLUMNS:
            self.draw()

    def set_sync_available(self,available):
        self.sync_available = available
        if self.study_button:
            self.study_button.state(["!disabled" if available else "disabled"])

    def pick_filters(self,entries):
        if self.section=="Upcoming" and self.tier_filter.get():
            wanted = self.tier_filter.get()
            return [r for r in entries if r.tier==wanted]
        return entries

    def draw(self):
        needle = self.search.get().casefold().strip()
        entries = [r for r in self.groups[self.section]
                   if (not r.study_complete or self.include_completed.get())
                   and (not needle or any(needle in str(v).casefold() for v in r.values)
                        or needle in r.course.casefold())]
        entries = self.pick_filters(entries)
        if self.section=="Study Materials":
            category = STUDY_FILTERS[self.study_filter.get()]
            if category is not None:
                entries = [r for r in entries if (r.values[1]==category if category else
                           r.values[1] not in STUDY_FILTERS.values())]
        shown = {r.key:r for r in entries}
        if tuple(shown)!=tuple(self.shown) or shown!=self.shown:
            selected = self.table.selection()
            scroll = self.table.yview()[0]
            self.table.delete(*self.table.get_children())
            for r in entries:
                self.table.insert("","end",iid=r.key,values=r.values,tags=(r.tier,) if r.tier else ())
            if selected and selected[0] in shown:
                self.table.selection_set(selected[0])
            self.table.yview_moveto(scroll)
        self.shown = shown
        if entries and not self.table.selection():
            first = self.table.get_children()[0]
            self.table.selection_set(first)
            self.table.focus(first)
        for name,tab in self.tabs.items():
            tab.configure(text=f"{LABELS.get(name,name)}  {len(self.groups[name])}" if self.loaded else LABELS.get(name,name))
        if self.chips:
            counts = self.counts()
            for key,(chip,label) in self.chips.items():
                active = self.section=="Upcoming" and key==(self.tier_filter.get() or "later")
                chip.configure(text=f"{counts[key]}   {label}" if self.loaded else label,
                               relief="solid" if active else "flat",borderwidth=2 if active else 1)
        self.count.configure(text=f"{len(entries)} shown" if entries else "No matches" if needle else
                             EMPTY.get(self.section,"No records") if self.loaded else "Loading…",wraplength=self.px(300))
        if self.loaded and self.section=="Study Materials" and self.groups[self.section]:
            rows = self.groups[self.section]
            self.study_totals.configure(text=f"{sum(r.study_available and r.study_session_available and r.study_time_eligible and not r.study_complete and not r.study_optional for r in rows)} ready to process   ·   "
                f"{sum(r.study_complete for r in rows)} completed in BINUS   ·   "
                f"{sum(r.study_optional for r in rows)} optional   ·   "
                f"{sum(r.study_unavailable for r in rows)} not open yet   ·   "
                f"{sum(r.study_unverified for r in rows)} unverified")
        self.update_actions()

    def selected(self):
        selection = self.table.selection()
        return self.shown.get(selection[0]) if selection else None

    def primary_label(self,entry):
        if entry and entry.destination:
            return entry.destination
        if self.section=="Courses":
            return "Open course"
        return "Open in BINUS" if self.section in ("Upcoming","Overdue & missed","All assignments","Study Materials") else "View record"

    def update_actions(self):
        entry = self.selected()
        self.primary_button.configure(text=self.primary_label(entry))
        self.primary_button.state(["!disabled" if entry else "disabled"])
        self.details_button.state(["!disabled" if entry else "disabled"])

    def activate(self):
        entry = self.selected()
        if entry:
            if entry.url:
                webbrowser.open(entry.url)
            else:
                self.open_selected()
        return "break"

    def double_click(self,event):
        row = self.table.identify_row(event.y)
        if row and self.table.identify_region(event.x,event.y) in ("tree","cell"):
            self.table.selection_set(row)
            return self.activate()
        return "break"

    def context_menu(self,event):
        if event.num==3:
            row = self.table.identify_row(event.y)
            if not row:
                return "break"
            self.table.selection_set(row)
            self.table.focus(row)
            x,y = event.x_root,event.y_root
        else:
            entry = self.selected()
            if not entry:
                return "break"
            self.table.see(entry.key)
            box = self.table.bbox(entry.key)
            if not box:
                return "break"
            x,y = self.table.winfo_rootx()+20,self.table.winfo_rooty()+box[1]+box[3]
        entry = self.selected()
        self.menu.delete(0,"end")
        self.menu.add_command(label=self.primary_label(entry),command=self.activate)
        if entry.list_url and entry.list_url!=entry.url:
            self.menu.add_command(label="Open class list",command=lambda:webbrowser.open(entry.list_url))
        self.menu.add_command(label="Details",command=self.open_selected)
        if (self.section=="Study Materials" and entry.url and entry.study_available
                and entry.study_session_available
                and entry.study_time_eligible and not entry.study_optional):
            self.menu.add_command(label="Review completion…",command=lambda:self.review_study(entry))
        try:
            self.menu.tk_popup(x,y)
        finally:
            self.menu.grab_release()
        return "break"

    def review_study(self,entry):
        if entry.values[1] in ("Lecture Notes","Supporting Material") and not entry.study_complete:
            self.review_materials(entry)
            return
        actions = self.dialog("Review completion",
            f"{entry.values[0]}\n{entry.values[2]} · Session {entry.values[3]}\n\n"
            "Open the classroom and select this material. After reviewing it, you can use "
            "BINUS’s Mark as complete control here when the classroom offers it for this exact row.")
        ttk.Button(actions,text="Open classroom",command=lambda:webbrowser.open(entry.url)).pack(side="left")
        def checked(result):
            self.dialog("BINUS completion status",result)
            if self.refresh_batch:
                self.refresh_batch()
        ttk.Button(actions,text="Verify this material",command=lambda:self.work("Checking BINUS status",
            lambda:command_output(("study-check","--material",entry.key)),checked)).pack(side="left",padx=4)
        def mark_reviewed():
            if messagebox.askyesno("Confirm reviewed",f"Have you reviewed {entry.values[0]} and want to "
                                   "use BINUS’s Mark as complete control for it?",parent=actions,default="no"):
                self.work("Marking reviewed material",lambda:command_output(
                    ("study-check","--material",entry.key,"--mark-reviewed")),checked)
        if not entry.study_complete:
            ttk.Button(actions,text="Mark reviewed in BINUS",command=mark_reviewed).pack(side="left",padx=4)

    def review_materials(self,selected=None):
        entries = [r for r in self.groups["Study Materials"] if r.study_available
                   and r.study_session_available and r.study_time_eligible
                   and not r.study_complete and not r.study_optional
                   and r.values[1] in ("Lecture Notes","Supporting Material") and r.url]
        window = tk.Toplevel(self.parent)
        window.title("Review & complete study materials")
        window.geometry(f"{self.px(775)}x{self.px(435)}")
        window.bind("<Escape>",lambda _:window.destroy())
        ttk.Label(window,text="Select only the materials you have reviewed. BINUS will verify each result.",
                  padding=10).pack(anchor="w")
        box = tk.Listbox(window,selectmode="extended",exportselection=False)
        box.pack(fill="both",expand=True,padx=10)
        for i,entry in enumerate(entries):
            title,kind,course,session,*_ = entry.values
            box.insert("end",f"{title}  ·  {kind}  ·  {course}  ·  Session {session}")
            if selected and entry.key==selected.key:
                box.selection_set(i)
                box.see(i)
        def submit():
            indices = box.curselection()
            if not indices or self.busy:
                return
            args = [value for i in indices for value in ("--reviewed-material",entries[i].key)]
            window.destroy()
            def done(result):
                self.dialog("BINUS completion results",result)
                if self.refresh_batch:
                    self.refresh_batch()
            self.work("Confirming reviewed materials",lambda:command_output(("study-reviewed",*args)),done)
        footer = ttk.Frame(window,padding=10)
        footer.pack(fill="x")
        ttk.Button(footer,text="Cancel",command=window.destroy).pack(side="right")
        button = ttk.Button(footer,text="Confirm selected as reviewed in BINUS",command=submit)
        button.pack(side="left")
        def update_selection(_=None):
            button.state(["!disabled" if box.curselection() else "disabled"])
        box.bind("<<ListboxSelect>>",update_selection)
        update_selection()

    def dialog(self,title,detail):
        window = tk.Toplevel(self.parent)
        window.title(title)
        window.geometry(f"{self.px(720)}x{self.px(450)}")
        window.bind("<Escape>",lambda _:window.destroy())
        target = ScrolledText(window,wrap="word",font=("Segoe UI",10),padx=14,pady=12)
        target.pack(expand=True,fill="both")
        target.insert("1.0",detail)
        target.configure(state="disabled")
        actions = ttk.Frame(window,padding=7)
        actions.pack(fill="x")
        ttk.Button(actions,text="Close",command=window.destroy).pack(side="right")
        return actions

    def open_selected(self):
        selected = self.table.selection()
        if not selected:
            self.feedback.configure(text="Select a row first.")
            return
        entry = self.shown[selected[0]]
        actions = self.dialog(self.section,entry.detail)
        def add(label,fn):
            ttk.Button(actions,text=label,command=fn).pack(side="left",padx=2)
        if entry.url:
            add(entry.destination or "Open BINUS",lambda:webbrowser.open(entry.url))
        if self.section=="Study Materials" and entry.recording_url:
            add("Open recording",lambda:webbrowser.open(entry.recording_url))
        if self.section=="Study Materials" and entry.url and entry.study_available \
                and entry.study_session_available and entry.study_time_eligible \
                and not entry.study_complete and not entry.study_optional:
            add("Review completion…",lambda:self.review_study(entry))
        if entry.course:
            def course_items(section):
                actions.winfo_toplevel().destroy()
                self.show(section)
                self.search.set(entry.course)
            add("Course assignments",lambda:course_items("All assignments"))

    def work(self,title,fn,success):
        if self.busy:
            self.feedback.configure(text="An action is running. Wait for its result.")
            return
        self.busy = True
        self.feedback.configure(text=title+"…")
        task = self.actions.submit(fn)
        def finish():
            if not task.done():
                self.parent.after(150,finish)
                return
            self.busy = False
            try:
                success(task.result())
                self.feedback.configure(text=title+" · finished")
            except Exception as exc:
                self.dialog(title,str(exc))
                self.feedback.configure(text=title+" · needs attention")
        finish()

    def run(self,title,*args):
        self.work(title,lambda:command_output(args),lambda result:self.dialog(title,result))

    def confirm(self,title,prompt,*args):
        if messagebox.askyesno(title,prompt,parent=self.parent,default="no"):
            self.run(title,*args)

    def telegram(self):
        self.work("Opening your Telegram bot",bot_link,webbrowser.open)

    def interactive(self,command):
        try:
            subprocess.Popen([*RUNTIME,command],cwd=ROOT/"src",creationflags=subprocess.CREATE_NEW_CONSOLE)
            self.feedback.configure(text="Follow the prompts in the new window.")
        except OSError as exc:
            self.dialog("Could not open setup",str(exc))

    def tools(self):
        tabs = ttk.Notebook(self.content)
        tabs.pack(fill="both",expand=True,pady=5)
        def page(title):
            frame = ttk.Frame(tabs,padding=8)
            tabs.add(frame,text=title)
            return frame
        chat = page("Telegram")
        bar = ttk.Frame(chat)
        bar.pack(fill="x")
        for label,fn in (("Open my bot",self.telegram),("Pair Telegram",lambda:self.interactive("telegram-setup")),
                         ("Pairing status",lambda:self.run("Telegram status","telegram-status"))):
            ttk.Button(bar,text=label,command=fn).pack(side="left",padx=2)
        ttk.Label(chat,text="Select a command and copy it into your private bot chat.").pack(anchor="w",pady=5)
        cmds = ttk.Treeview(chat,columns=("Command","Meaning"),show="headings",height=5,selectmode="browse")
        cmds.heading("Command",text="Command")
        cmds.heading("Meaning",text="What it does")
        cmds.column("Command",width=125)
        cmds.column("Meaning",width=395)
        for key, val in COMMANDS.items():
            cmds.insert("","end",iid=key,values=(key,val))
        def copy():
            if cmds.selection():
                self.parent.clipboard_clear()
                self.parent.clipboard_append(cmds.selection()[0])
                self.feedback.configure(text="Command copied. Paste it into your private bot chat.")
        ttk.Button(chat,text="Copy selected command",command=copy).pack(side="bottom",anchor="w")
        sc = ttk.Scrollbar(chat,command=cmds.yview)
        sc.pack(side="right",fill="y")
        cmds.configure(yscrollcommand=sc.set)
        cmds.pack(fill="both",expand=True)
        cmds.bind("<Double-1>",lambda _:copy())
        service = page("Monitoring")
        storage = page("Storage")
        def buttons(panel,items):
            for i,(label,fn) in enumerate(items):
                ttk.Button(panel,text=label,command=fn).grid(row=i//2,column=i%2,sticky="ew",padx=4,pady=4)
            panel.columnconfigure((0,1),weight=1)
        buttons(service,[
            ("Check sign-in",lambda:self.run("Check sign-in","auth-check")),("Sign in to BINUS",lambda:self.interactive("auth")),
            ("Schedule details",lambda:self.run("Schedule details","schedule-status")),("System diagnostics",lambda:self.run("System diagnostics","doctor")),
            ("Enable scheduling",lambda:self.run("Enable scheduling","schedule-install")),("Disable scheduling",lambda:self.confirm("Disable scheduling","Stop scheduled academic and Telegram checks?","schedule-remove")),
            ("Deadline priorities",lambda:self.run("Deadline priorities","priorities")),("Process Telegram updates",lambda:self.run("Process Telegram updates","telegram-poll"))])
        buttons(storage,[("Disk usage",lambda:self.run("Disk usage","storage"))])
