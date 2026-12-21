"""A local return hint; the journal and the original ledger still decide all work."""
from contextlib import contextmanager
import os
from pathlib import Path
import time
from uuid import NAMESPACE_URL, uuid5


def _name(cursor):
    identity = os.path.normcase(str(Path(cursor).resolve()))
    return "Local\\HewittReturn-" + str(uuid5(NAMESPACE_URL, identity))


if os.name == "nt":
    import ctypes as C
    from ctypes import wintypes as W

    _kernel = C.WinDLL("kernel32", use_last_error=True)
    for _function, _args, _result in (
        ("CreateEventW", [W.LPVOID, W.BOOL, W.BOOL, W.LPCWSTR], W.HANDLE),
        ("OpenEventW", [W.DWORD, W.BOOL, W.LPCWSTR], W.HANDLE),
        ("SetEvent", [W.HANDLE], W.BOOL),
        ("WaitForSingleObject", [W.HANDLE, W.DWORD], W.DWORD),
        ("CloseHandle", [W.HANDLE], W.BOOL),
    ):
        _fn = getattr(_kernel, _function)
        _fn.argtypes, _fn.restype = _args, _result


def notify(cursor):
    """Return true only when a listening watcher received the coalesced hint."""
    if os.name != "nt":
        return False
    handle = _kernel.OpenEventW(2, False, _name(cursor))  # EVENT_MODIFY_STATE
    if not handle:
        error = C.get_last_error()
        if error == 2:  # No watcher has opened this cursor yet.
            return False
        raise C.WinError(error)
    try:
        if not _kernel.SetEvent(handle):
            raise C.WinError(C.get_last_error())
        return True
    finally:
        _kernel.CloseHandle(handle)


@contextmanager
def listener(cursor):
    if os.name != "nt":
        yield time.sleep
        return
    handle = _kernel.CreateEventW(None, False, False, _name(cursor))
    if not handle:
        raise C.WinError(C.get_last_error())
    def wait(seconds):
        result = _kernel.WaitForSingleObject(handle, round(seconds * 1000))
        if result not in (0, 258):  # Signaled or periodic rescan due.
            raise C.WinError(C.get_last_error())
        return result == 0
    try:
        yield wait
    finally:
        _kernel.CloseHandle(handle)
