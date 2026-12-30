"""Own only the diagnostic worker and its descendants in a Windows job."""
import ctypes as c
from ctypes import wintypes as w

from stage4_runtime import kernel


class BasicLimits(c.Structure):
    _fields_ = [
        ("process_time", c.c_longlong), ("job_time", c.c_longlong), ("flags", w.DWORD),
        ("working_min", c.c_size_t), ("working_max", c.c_size_t), ("processes", w.DWORD),
        ("affinity", c.c_size_t), ("priority", w.DWORD), ("scheduling", w.DWORD),
    ]


class Limits(c.Structure):
    _fields_ = [("basic", BasicLimits), ("io", c.c_ulonglong * 6), ("memory", c.c_size_t * 4)]


class Accounting(c.Structure):
    _fields_ = [("times", c.c_longlong * 4), ("faults", w.DWORD), ("total", w.DWORD),
                ("active", w.DWORD), ("terminated", w.DWORD)]


kernel.CreateJobObjectW.argtypes = [c.c_void_p, w.LPCWSTR]
kernel.CreateJobObjectW.restype = w.HANDLE
kernel.SetInformationJobObject.argtypes = [w.HANDLE, c.c_int, c.c_void_p, w.DWORD]
kernel.QueryInformationJobObject.argtypes = [w.HANDLE, c.c_int, c.c_void_p, w.DWORD, c.c_void_p]
kernel.AssignProcessToJobObject.argtypes = [w.HANDLE, w.HANDLE]


def check(result):
    if not result:
        raise c.WinError(c.get_last_error())


class OwnedJob:
    def __enter__(self):
        self.handle = kernel.CreateJobObjectW(None, None)
        check(self.handle)
        limits = Limits()
        limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not kernel.SetInformationJobObject(self.handle, 9, c.byref(limits), c.sizeof(limits)):
            error = c.WinError(c.get_last_error())
            kernel.CloseHandle(self.handle)
            raise error
        return self

    def attach(self, process):
        # The worker waits for its start byte before it can import tests or launch anything.
        check(kernel.AssignProcessToJobObject(self.handle, process._handle))

    def counts(self):
        info = Accounting()
        check(kernel.QueryInformationJobObject(self.handle, 1, c.byref(info), c.sizeof(info), None))
        return {"started": info.total, "active": info.active, "terminated": info.terminated}

    def __exit__(self, *args):
        check(kernel.CloseHandle(self.handle))
