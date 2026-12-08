"""Child processes that end with us. Closing the console window (or killing Python) gives
run.py no time to stop what it started: the torrent helper notices by itself, but
`tailscale funnel` went on forwarding the friends' link to a closed port, and the next start
could not open its own. On Windows the children go into a job object that kills them when its
last handle closes, and the handle closes with this process however it ends. Elsewhere this
does nothing: Ctrl+C and the tray's Quit stop them as before."""

from __future__ import annotations

import subprocess
import sys

JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000

if sys.platform == "win32":
    import ctypes
    from ctypes import wintypes

    class _IoCounters(ctypes.Structure):
        _fields_ = [(name, ctypes.c_ulonglong) for name in (
            "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
            "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]

    class _BasicLimits(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class _ExtendedLimits(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _BasicLimits),
            ("IoInfo", _IoCounters),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryLimit", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _kernel32.CreateJobObjectW.argtypes = (ctypes.c_void_p, wintypes.LPCWSTR)
    _kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    _kernel32.SetInformationJobObject.argtypes = (wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD)
    _kernel32.SetInformationJobObject.restype = wintypes.BOOL
    _kernel32.AssignProcessToJobObject.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
    _kernel32.AssignProcessToJobObject.restype = wintypes.BOOL


class Job:
    """Kills the processes given to `bind` when this process ends. The handle is never closed
    on purpose (closing it is the kill): run.py keeps one Job for its whole life."""

    def __init__(self) -> None:
        self.handle = None
        if sys.platform != "win32":
            return
        handle = _kernel32.CreateJobObjectW(None, None)
        if not handle:
            return
        info = _ExtendedLimits()
        info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if _kernel32.SetInformationJobObject(handle, JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
                                             ctypes.byref(info), ctypes.sizeof(info)):
            self.handle = handle

    def bind(self, proc: subprocess.Popen | None) -> bool:
        """False if the process could not join (not Windows, already gone, or the call failed;
        it then simply lives on as before)."""
        handle = getattr(proc, "_handle", None)  # Popen's process handle on Windows
        if self.handle is None or handle is None or proc.poll() is not None:
            return False
        return bool(_kernel32.AssignProcessToJobObject(self.handle, int(handle)))
