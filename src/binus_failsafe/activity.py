"""Track only this installation's active process trees, including browser children."""
from contextlib import contextmanager
import json
import subprocess
import time
from threading import Event

import psutil
from PIL import Image, ImageDraw
import pystray

from .settings import ROOT
from .state import write_private_json

REGISTRY = ROOT / "data" / "runtime"


def open_dashboard():
    subprocess.Popen([str(ROOT / ".venv/Scripts/pythonw.exe"), str(ROOT / "Dashboard.pyw")], cwd=ROOT)


@contextmanager
def active(label, show=open_dashboard):
    proc = psutil.Process()
    entry = write_private_json(REGISTRY,f"{proc.pid}.json",[proc.create_time(),label])
    icon = None
    stopped = Event()
    sample_requested = Event()
    try:
        picture = Image.new("RGBA", (64,64))
        pen = ImageDraw.Draw(picture)
        pen.rounded_rectangle((2,2,62,62), radius=15, fill="#175859")
        pen.line([(13,34),(23,34),(29,18),(36,46),(42,31),(52,31)], fill="white", width=5)
        def open_view(icon, item):
            show()
        def refresh_usage(icon,item):
            sample_requested.set()
        icon = pystray.Icon("BINUS", picture, "BINUS · " + label,
                            menu=pystray.Menu(pystray.MenuItem("Open dashboard", open_view, default=True),
                                              pystray.MenuItem("Refresh CPU and RAM",refresh_usage)))
        ready = Event()
        def setup(tray):
            try:
                tray.visible = True
            finally:
                ready.set()
            sample_requested.set()
            while not stopped.is_set():
                sample_requested.wait()
                sample_requested.clear()
                if stopped.is_set():
                    break
                try:
                    _, title = usage(tray=True)
                    if not stopped.is_set():
                        tray.title = f"BINUS · {label} · {time.strftime('%H:%M:%S')}\n{title}"
                except (OSError, psutil.Error):
                    if not stopped.is_set():
                        tray.title = f"BINUS · {label} · counters unavailable"
        icon.run_detached(setup)
        ready.wait(timeout=2)
    except Exception:
        icon = None  # Explorer may be unavailable during login. The worker can still run.
    try:
        yield icon
    finally:
        stopped.set()
        sample_requested.set()
        entry.unlink(missing_ok=True)
        if icon:
            icon.stop()


def counters(*, labels_only=False):
    totals = {}
    labels = set()
    incomplete = False
    for entry in REGISTRY.glob("*.json"):
        try:
            birth, label = json.loads(entry.read_text(encoding="utf8"))
            root = psutil.Process(int(entry.stem))
            if root.create_time() != birth:
                continue
            labels.add(label)
            if labels_only:
                continue
            for p in [root, *root.children(recursive=True)]:
                try:
                    with p.oneshot():
                        times = p.cpu_times()
                        totals[(p.pid,p.create_time())] = (times.user + times.system, p.memory_info().rss)
                except psutil.NoSuchProcess:
                    continue
        except (FileNotFoundError,psutil.NoSuchProcess):
            continue
        except (psutil.AccessDenied,OSError,ValueError):
            incomplete = True
    return totals, labels, incomplete


def usage(tray=False):
    start = time.monotonic()
    first, _, partial = counters()
    if tray:
        psutil.cpu_percent()
    time.sleep(0.5)
    last, labels, skipped = counters()
    elapsed = time.monotonic() - start
    seconds = sum(max(0,last[k][0]-first[k][0]) for k in first.keys() & last.keys())
    cpu = 100 * seconds / (elapsed * (psutil.cpu_count() or 1))
    ram = sum(v[1] for v in last.values())
    if tray:
        marker = "~" if partial or skipped else ""
        return labels, (f"App {marker}{cpu:.2f}% CPU · {ram/1048576:.1f} MiB · {len(last)} processes\n"
                        f"System {psutil.cpu_percent():.1f}% CPU · {psutil.virtual_memory().percent:.1f}% RAM")
    text = f"CPU {cpu:.2f}% of laptop   ·   RAM {ram:,} bytes ({ram/1048576:.1f} MiB)   ·   {len(last)} processes"
    if partial or skipped:
        text += "   ·   partial sample"
    return labels, text
