"""Cancel only the synchronous pipe I/O of a still-running transport thread."""
from __future__ import annotations

import sys
from threading import Lock, Thread, get_native_id

if sys.platform == "win32":
    import ctypes
    from ctypes import wintypes

    _kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    _kernel.OpenThread.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    _kernel.OpenThread.restype = wintypes.HANDLE
    _kernel.CancelSynchronousIo.argtypes = (wintypes.HANDLE,)
    _kernel.CancelSynchronousIo.restype = wintypes.BOOL
    _kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    _kernel.CloseHandle.restype = wintypes.BOOL
    _THREAD_TERMINATE = 0x0001  # Access required by CancelSynchronousIo.
    _ERROR_NOT_FOUND = 1168


class PipeThread(Thread):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self._lifetime = Lock()
        self._running_id: int | None = None

    def run(self):
        with self._lifetime:
            self._running_id = get_native_id()
        try:
            super().run()
        finally:
            with self._lifetime:
                self._running_id = None

    def cancel_io(self) -> None:
        if sys.platform != "win32":
            return
        # The thread cannot exit and have its ID reused while this lock is held.
        with self._lifetime:
            if self._running_id is None:
                return
            handle = _kernel.OpenThread(_THREAD_TERMINATE, False, self._running_id)
            if not handle:
                raise ctypes.WinError(ctypes.get_last_error())
            try:
                if not _kernel.CancelSynchronousIo(handle):
                    code = ctypes.get_last_error()
                    if code != _ERROR_NOT_FOUND:
                        raise ctypes.WinError(code)
            finally:
                _kernel.CloseHandle(handle)
