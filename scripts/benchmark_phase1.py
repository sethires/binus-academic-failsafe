"""Measure the local doctor command (Python process only) on Windows."""

import ctypes
from ctypes import wintypes
from pathlib import Path
import sys
import time


class ProcessMemoryCounters(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD), ("page_faults", wintypes.DWORD),
        ("peak_working_set", ctypes.c_size_t), ("working_set", ctypes.c_size_t),
        ("peak_paged_pool", ctypes.c_size_t), ("paged_pool", ctypes.c_size_t),
        ("peak_nonpaged_pool", ctypes.c_size_t), ("nonpaged_pool", ctypes.c_size_t),
        ("pagefile", ctypes.c_size_t), ("peak_pagefile", ctypes.c_size_t),
    ]


def benchmark():
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
    sys.argv[1:] = ["doctor"]
    start = time.perf_counter()
    cpu = time.process_time()
    from binus_failsafe.__main__ import main

    result = main()
    elapsed = time.perf_counter() - start
    cpu_used = time.process_time() - cpu
    counters = ProcessMemoryCounters()
    counters.cb = ctypes.sizeof(counters)
    query = ctypes.WinDLL("psapi", use_last_error=True).GetProcessMemoryInfo
    query.argtypes = [wintypes.HANDLE, ctypes.POINTER(ProcessMemoryCounters), wintypes.DWORD]
    query.restype = wintypes.BOOL
    if not query(wintypes.HANDLE(-1), ctypes.byref(counters), counters.cb):
        raise ctypes.WinError(ctypes.get_last_error())
    print(f"Doctor import and execution: {elapsed:.3f} s wall, {cpu_used:.3f} s process CPU")
    print(f"Python lifetime peak working set: {counters.peak_working_set:,} bytes")
    return result


if __name__ == "__main__":
    sys.exit(benchmark())
