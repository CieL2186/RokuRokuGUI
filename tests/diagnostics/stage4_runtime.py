"""Windows process sampling for the stage 4 engine diagnostics."""

import ctypes as c
from ctypes import wintypes as w


kernel = c.WinDLL("kernel32", use_last_error=True)
psapi = c.WinDLL("psapi", use_last_error=True)


class Counters(c.Structure):
    _fields_ = [("size", w.DWORD), ("faults", w.DWORD)] + [
        (name, c.c_size_t) for name in (
            "peak_working_set", "working_set", "peak_paged_pool", "paged_pool",
            "peak_nonpaged_pool", "nonpaged_pool", "pagefile", "peak_pagefile", "private",
        )
    ]


class ThreadEntry(c.Structure):
    _fields_ = [
        ("size", w.DWORD), ("usage", w.DWORD), ("tid", w.DWORD), ("pid", w.DWORD),
        ("priority", w.LONG), ("delta", w.LONG), ("flags", w.DWORD),
    ]


kernel.OpenProcess.argtypes = [w.DWORD, w.BOOL, w.DWORD]
kernel.OpenProcess.restype = w.HANDLE
kernel.CloseHandle.argtypes = [w.HANDLE]
kernel.WaitForSingleObject.argtypes = [w.HANDLE, w.DWORD]
kernel.WaitForSingleObject.restype = w.DWORD
kernel.GetProcessHandleCount.argtypes = [w.HANDLE, c.POINTER(w.DWORD)]
kernel.GetProcessHandleCount.restype = w.BOOL
kernel.GetProcessTimes.argtypes = [w.HANDLE] + [c.POINTER(w.FILETIME)] * 4
kernel.GetProcessTimes.restype = w.BOOL
kernel.CreateToolhelp32Snapshot.argtypes = [w.DWORD, w.DWORD]
kernel.CreateToolhelp32Snapshot.restype = w.HANDLE
for function in (kernel.Thread32First, kernel.Thread32Next):
    function.argtypes = [w.HANDLE, c.POINTER(ThreadEntry)]
    function.restype = w.BOOL
psapi.GetProcessMemoryInfo.argtypes = [w.HANDLE, c.POINTER(Counters), w.DWORD]
psapi.GetProcessMemoryInfo.restype = w.BOOL


def process_memory(pid):
    handle = kernel.OpenProcess(0x00100410, False, pid)
    if not handle:
        return None
    try:
        if kernel.WaitForSingleObject(handle, 0) != 0x102:
            return None
        creation, exit_time, kernel_time, user_time = (w.FILETIME() for _ in range(4))
        if not kernel.GetProcessTimes(handle, c.byref(creation), c.byref(exit_time),
                                      c.byref(kernel_time), c.byref(user_time)):
            return None
        counters = Counters(size=c.sizeof(Counters))
        if psapi.GetProcessMemoryInfo(handle, c.byref(counters), counters.size):
            handles = w.DWORD()
            handle_count = handles.value if kernel.GetProcessHandleCount(handle, c.byref(handles)) else None
            return {"rss_bytes": counters.working_set, "private_bytes": counters.private,
                    "peak_rss_bytes": counters.peak_working_set, "peak_commit_bytes": counters.peak_pagefile,
                    "handles": handle_count,
                    "cpu_100ns": sum((value.dwHighDateTime << 32) | value.dwLowDateTime
                                     for value in (kernel_time, user_time)),
                    "created_100ns": (creation.dwHighDateTime << 32) | creation.dwLowDateTime}
        return None
    finally:
        kernel.CloseHandle(handle)


def same_process(pid, created_100ns):
    sample = process_memory(pid)
    return sample if sample is not None and sample["created_100ns"] == created_100ns else None


def thread_counts(pids):
    counts = dict.fromkeys(pids, 0)
    handle = kernel.CreateToolhelp32Snapshot(4, 0)
    if handle == c.c_void_p(-1).value:
        return None
    try:
        entry = ThreadEntry(size=c.sizeof(ThreadEntry))
        found = kernel.Thread32First(handle, c.byref(entry))
        while found:
            if entry.pid in counts:
                counts[entry.pid] += 1
            entry.size = c.sizeof(ThreadEntry)
            found = kernel.Thread32Next(handle, c.byref(entry))
        return counts
    finally:
        kernel.CloseHandle(handle)
