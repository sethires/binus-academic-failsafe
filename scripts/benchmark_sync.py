"""Sample the Windows process tree of one live academic sync or study batch."""
from collections import Counter
import json
from pathlib import Path
import subprocess
import sys
import time

import psutil

ROOT = Path(__file__).resolve().parents[1]


def benchmark(*,study=False,slides=False,documents=False,command=None):
    cpus = psutil.cpu_count() or 1
    start = previous = time.monotonic()
    last_cpu = {}
    seen = {}
    peak_ram = peak_processes = samples = denied = 0
    peak_cpu = previous_cpu = 0
    first_sample_delay = None
    if command:
        worker = subprocess.Popen(command,cwd=ROOT/"src")
    elif study:
        sys.path.insert(0,str(ROOT/"src"))
        from binus_failsafe.study_jobs import connection,request
        with connection() as db:
            action = "Process Documents" if documents else "Process Slides" if slides else "Process All"
            worker = request(db,action)
            if worker is None:
                raise RuntimeError("Another batch owns the queue, or no materials are available.")
    else:
        worker = subprocess.Popen([str(ROOT / ".venv/Scripts/python.exe"), "-E", "-s", "-m",
                                   "binus_failsafe", "sync", "--read-only"], cwd=ROOT / "src")
    root = psutil.Process(worker.pid)
    while worker.poll() is None:
        rss = count = 0
        try:
            processes = [root, *root.children(recursive=True)]
        except psutil.NoSuchProcess:
            break
        for p in processes:
            try:
                with p.oneshot():
                    key = (p.pid,p.create_time())
                    times = p.cpu_times()
                    last_cpu[key] = times.user + times.system
                    seen[key] = p.name()
                    rss += p.memory_info().rss
                    count += 1
            except psutil.NoSuchProcess:
                continue
            except psutil.AccessDenied:
                denied += 1
        now = time.monotonic()
        if first_sample_delay is None:
            first_sample_delay = now-start
        total = sum(last_cpu.values())
        if samples and now > previous:
            peak_cpu = max(peak_cpu,100*(total-previous_cpu)/(now-previous)/cpus)
        previous,previous_cpu = now,total
        peak_ram = max(peak_ram,rss)
        peak_processes = max(peak_processes,count)
        samples += 1
        time.sleep(.25)
    code = worker.wait()
    duration = time.monotonic()-start
    time.sleep(1)
    remaining = 0
    for pid, birth in seen:
        try:
            remaining += psutil.Process(pid).create_time()==birth
        except psutil.NoSuchProcess:
            pass
    metrics = dict(exit_code=code,elapsed_s=round(duration,2),cpu_s=round(sum(last_cpu.values()),3),
        mean_machine_cpu_pct=round(100*sum(last_cpu.values())/duration/cpus,2),
        peak_sample_cpu_pct=round(peak_cpu,2),peak_summed_working_set_bytes=peak_ram,
        logical_cpus=cpus,peak_live_processes=peak_processes,samples=samples,denied_samples=denied,
        remaining_observed_processes=remaining,processes=Counter(seen.values()))
    metrics["first_sample_delay_ms"] = round(first_sample_delay * 1000, 1) if first_sample_delay is not None else None
    print(json.dumps(metrics,indent=2))
    if study:
        from binus_failsafe.study_jobs import snapshot
        from binus_failsafe.discovery import WIB
        from datetime import datetime
        with connection() as db:
            status = snapshot(db)
            rows = [dict(r) for r in db.execute("""SELECT k.course_code,s.number,i.title,i.kind,
                r.progress AS binus_status,l.seconds AS catalog_seconds,i.outcome,i.failure FROM study_batch_items i
                LEFT JOIN classes k ON k.id=i.class_id LEFT JOIN sessions s ON (s.class_id,s.id)=(i.class_id,i.session_id)
                LEFT JOIN study_resources r USING(class_id,session_id,resource_id)
                LEFT JOIN study_lengths l USING(class_id,session_id,resource_id) ORDER BY i.rowid""")]
        metrics["seconds_per_checked_material"] = round(duration/status["processed"],3) if status["processed"] else None
        report = dict(measured_at=datetime.now(WIB).isoformat(),metrics=metrics,batch=status,materials=rows)
        from binus_failsafe.state import write_private_json
        dest = write_private_json(ROOT/"data"/"study-reports",datetime.now(WIB).strftime("%Y%m%d-%H%M%S.json"),report)
        print(status["state"],status["total"],"materials,",status["confirmed"],"confirmed,",status["failed"],"failed.",dest)
    return code


if __name__=="__main__":
    sys.exit(benchmark(study=any(arg in sys.argv for arg in ("--study","--slides","--documents")),
                       slides="--slides" in sys.argv,documents="--documents" in sys.argv))
