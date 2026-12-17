"""Read-only production preflight. Run it before any deployment, rollback or restart.

    .venv\\Scripts\\python.exe scripts\\preflight.py [--production PATH] [--expect-head SHA]

It changes nothing: it reads Git state, Task Scheduler definitions, process command lines and the SQLite
database (opened read-only). Exit code 0 means every hard check passed; 1 means at least one FAIL. REVIEW lines
need a human decision (for example the state of synchronization) and never change the exit code.
"""
import argparse
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import time

PRODUCTION = Path(__file__).resolve().parents[1]


def norm(text):
    return str(text or "").replace("\\", "/").lower()


def related(text):
    return "binus" in norm(text)


def violations(production, tasks, processes):
    """Entries that belong to BINUS but do not run from the production checkout.

    tasks: (name, executable, working directory); processes: (name, command line, executable path)."""
    root = norm(production).rstrip("/") + "/"
    found = []
    for name, executable, workdir in tasks:
        if not norm(executable).startswith(root) or (workdir and not (norm(workdir) + "/").startswith(root)):
            found.append(f"task {name}: {executable} (working directory {workdir or 'unset'})")
    for name, command, executable in processes:
        text = norm(command) + " " + norm(executable)
        if related(text) and root not in text + "/":
            found.append(f"process {name}: {command}")
    return found


def git(root, *args):
    return subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, timeout=30).stdout.strip()


def checkout_state(root):
    return git(root, "rev-parse", "HEAD"), git(root, "branch", "--show-current"), git(root, "status", "--porcelain")


def scheduled_tasks():
    script = ("Get-ScheduledTask | Where-Object TaskName -like 'BINUS*' | ForEach-Object { $i=$_ | Get-ScheduledTaskInfo; "
              "[pscustomobject]@{name=$_.TaskName;state=[string]$_.State;exe=$_.Actions[0].Execute;"
              "dir=$_.Actions[0].WorkingDirectory;result=$i.LastTaskResult;missed=$i.NumberOfMissedRuns} } | ConvertTo-Json -Compress")
    out = subprocess.run(["powershell", "-NoProfile", "-Command", script], capture_output=True, text=True, timeout=60).stdout
    data = json.loads(out or "[]")
    return data if isinstance(data, list) else [data]


def processes():
    import psutil
    found = []
    for p in psutil.process_iter(["name", "cmdline", "exe"]):
        try:
            if (p.info["name"] or "").lower() in ("python.exe", "pythonw.exe"):
                found.append((f"{p.info['name']}[{p.pid}]", " ".join(p.info["cmdline"] or []), p.info["exe"] or ""))
        except (psutil.Error, OSError):
            continue
    return found


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--production", default=str(PRODUCTION))
    parser.add_argument("--expect-head", help="commit the production checkout must be on (full or abbreviated)")
    args = parser.parse_args(argv)
    root = Path(args.production).resolve()
    results = []

    def record(level, label, detail=""):
        results.append(level)
        print(f"{level:<7} {label}" + (f": {detail}" if detail else ""))

    head, branch, dirty = checkout_state(root)
    record("PASS" if branch == "master" else "FAIL", "production branch", branch or "detached")
    record("PASS" if not dirty else "FAIL", "production tree clean", "clean" if not dirty else f"{len(dirty.splitlines())} change(s)")
    if args.expect_head:
        record("PASS" if head.startswith(args.expect_head) else "FAIL", "production revision", head[:12])
    else:
        print(f"INFO    production revision: {head[:12]}")
    tasks = scheduled_tasks()
    procs = processes()
    stray = violations(root, [(t["name"], t["exe"], t["dir"]) for t in tasks], procs)
    record("PASS" if tasks and not stray else "FAIL", "tasks and processes run from production only",
           "; ".join(stray) or f"{len(tasks)} task(s), {len(procs)} Python process(es) checked")
    for t in tasks:
        print(f"INFO    task {t['name']}: {t['state']}, last result 0x{int(t['result']) & 0xFFFFFFFF:X}, missed {t['missed']}")
    db = root / "data" / "database" / "academic.sqlite3"
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True, timeout=5)) as con:
        con.row_factory = sqlite3.Row
        check = con.execute("PRAGMA quick_check").fetchone()[0]
        record("PASS" if check == "ok" and not con.execute("PRAGMA foreign_key_check").fetchall() else "FAIL",
               "database integrity", check)
        batch = con.execute("SELECT state FROM study_batch WHERE id=1").fetchone()
        busy_tasks = [t["name"] for t in tasks if t["state"] == "Running" and "Listener" not in t["name"]]
        working = [p for _, c, _ in procs for p in ("study-batch", " scheduled", " sync") if p in c]
        jobs = con.execute("SELECT count(*) FROM calendar_jobs WHERE state IN ('pending','running')").fetchone()[0]
        idle = not busy_tasks and not working and not jobs and (not batch or batch["state"] not in ("Running", "Paused"))
        record("PASS" if idle else "FAIL", "no sync, Study or Calendar work active",
               "idle" if idle else f"tasks {busy_tasks}, processes {working}, calendar jobs {jobs}, study {batch and batch['state']}")
        attempt = con.execute("SELECT started,outcome FROM sync_attempt_log ORDER BY id DESC LIMIT 1").fetchone()
        control = con.execute("SELECT enabled,failures,retry_at,last_result FROM scheduler_state WHERE id=1").fetchone()
        run = con.execute("SELECT id,observed_at,material_status FROM sync_runs ORDER BY id DESC LIMIT 1").fetchone()
        record("REVIEW", "synchronization state",
               f"last attempt {attempt and attempt['outcome']} at {attempt and attempt['started']}; scheduler failures "
               f"{control['failures']}, retry {control['retry_at']}; latest verified run {run and run['id']} {run and run['observed_at']} "
               f"({run and run['material_status']})")
        beat = con.execute("SELECT pid,beat FROM telegram_listener WHERE id=1").fetchone()
        age = round(time.time() - beat["beat"]) if beat and beat["beat"] else None
        print(f"INFO    listener pid {beat and beat['pid']}, heartbeat {age} s old")
    backups = Path.home() / "AppData" / "Local" / "BinusAcademicFailSafe" / "backups"
    newest = max(backups.glob("*/*"), key=lambda p: p.stat().st_mtime, default=None) if backups.is_dir() else None
    record("REVIEW", "rollback material", f"source rollback target is the current HEAD {head[:12]}; newest database backup "
           f"{newest.parent.name if newest else 'none found'}")
    return 1 if "FAIL" in results else 0


if __name__ == "__main__":
    sys.exit(main())
