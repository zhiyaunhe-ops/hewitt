"""Local process identity, separate from provider/business outcomes.

Only an exact PID and creation identity on the same host prove a local
execution ended. Access denied, unsupported platforms and missing identity
are unknown, not evidence of exit. No process is killed by this module.
"""
import hashlib
import os
import subprocess
from pathlib import Path
import sys


def _fingerprint(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _windows_host():
    import winreg
    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                        r"SOFTWARE\Microsoft\Cryptography",0,
                        winreg.KEY_READ | winreg.KEY_WOW64_64KEY) as key:
        machine=winreg.QueryValueEx(key,"MachineGuid")[0]
    if not isinstance(machine,str) or not machine.strip():
        raise ValueError("Machine identity unavailable")
    return _fingerprint("windows:"+machine)


def _windows_api():
    import ctypes
    from ctypes import wintypes
    kernel=ctypes.WinDLL("kernel32",use_last_error=True)
    kernel.OpenProcess.argtypes=(wintypes.DWORD,wintypes.BOOL,wintypes.DWORD)
    kernel.OpenProcess.restype=wintypes.HANDLE
    kernel.CloseHandle.argtypes=(wintypes.HANDLE,)
    kernel.CloseHandle.restype=wintypes.BOOL
    kernel.GetProcessTimes.argtypes=(wintypes.HANDLE,)+(ctypes.POINTER(wintypes.FILETIME),)*4
    kernel.GetProcessTimes.restype=wintypes.BOOL
    kernel.WaitForSingleObject.argtypes=(wintypes.HANDLE,wintypes.DWORD)
    kernel.WaitForSingleObject.restype=wintypes.DWORD
    kernel.GetProcessId.argtypes=(wintypes.HANDLE,)
    kernel.GetProcessId.restype=wintypes.DWORD
    return kernel


def _windows_birth(kernel,handle,pid,host):
    import ctypes
    from ctypes import wintypes
    if kernel.GetProcessId(handle)!=pid:
        return None
    created,exited,kernel_time,user_time=(wintypes.FILETIME() for _ in range(4))
    if not kernel.GetProcessTimes(handle,ctypes.byref(created),ctypes.byref(exited),
                                  ctypes.byref(kernel_time),ctypes.byref(user_time)):
        return None
    birth=(created.dwHighDateTime<<32)|created.dwLowDateTime
    return f"{host}:{pid}:{birth}" if birth else None


def _windows_observe(pid):
    import ctypes
    host=_windows_host()
    kernel=_windows_api()
    handle=kernel.OpenProcess(0x1000 | 0x100000,False,pid)
    if not handle:
        return {"state":"exited" if ctypes.get_last_error()==87 else "unknown",
                "host":host,"identity":None}
    try:
        identity=_windows_birth(kernel,handle,pid,host)
        if not identity:
            return {"state":"unknown","host":host,"identity":None}
        wait=kernel.WaitForSingleObject(handle,0)
        return {"state":"exited" if wait==0 else "live" if wait==258 else "unknown",
                "host":host,"identity":identity}
    finally:
        kernel.CloseHandle(handle)


def _linux_observe(pid):
    try:
        machine = Path("/etc/machine-id").read_text().strip()
        namespace = os.readlink("/proc/self/ns/pid")
        host = _fingerprint("linux:" + machine + ":" + namespace)
        boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
        if not machine or not boot or not Path("/proc/self/stat").is_file():
            raise ValueError("procfs unavailable")
    except (OSError,ValueError):
        return {"state":"unknown","host":None,"identity":None}
    try:
        raw = Path(f"/proc/{pid}/stat").read_text()
        fields = raw[raw.rindex(")")+2:].split()
        birth = int(fields[19])  # proc stat field 22
        return {"state":"exited" if fields[0] in ("Z","X","x") else "live",
                "host":host,"identity":f"{host}:{pid}:{boot}:{birth}"}
    except FileNotFoundError:
        return {"state":"exited","host":host,"identity":None}
    except (OSError,ValueError,IndexError):
        return {"state":"unknown","host":host,"identity":None}


def observe_process(pid):
    if type(pid) is not int or not 0<pid<=0xffffffff:
        return {"state":"unknown","host":None,"identity":None}
    try:
        if sys.platform=="win32":
            return _windows_observe(pid)
        if sys.platform.startswith("linux"):
            return _linux_observe(pid)
    except (OSError,ValueError,AttributeError):
        pass
    return {"state":"unknown","host":None,"identity":None}


def capture_process(process):
    """Read creation identity without polling, waiting or reaping the executor.

    Windows uses the original Popen-owned handle, never a PID re-open which
    could bind a replacement. The handle remains owned by Popen. On Linux,
    hold Popen's waitpid lock during observation so its PID cannot be reaped
    and reused through that object during the capture.
    """
    try:
        if not isinstance(process,subprocess.Popen):
            return None
        pid=process.pid
        if type(pid) is not int or not 0<pid<=0xffffffff:
            return None
        if sys.platform=="win32":
            handle=getattr(process,"_handle",None)
            if handle is None:
                return None
            return _windows_birth(_windows_api(),int(handle),pid,_windows_host())
        if sys.platform.startswith("linux"):
            lock=getattr(process,"_waitpid_lock",None)
            if lock is None:
                return None
            with lock:
                if process.returncode is not None:
                    return None
                seen=observe_process(pid)
                return seen["identity"] if seen["state"]=="live" else None
    except (OSError,AttributeError,ValueError,TypeError):
        pass
    return None


def identity_exited(identity, pid, observation):
    """A different creation identity on the same host means the old PID ended."""
    if (not isinstance(identity,str) or type(pid) is not int
            or observation.get("state") not in ("live","exited")):
        return False
    parts=identity.split(":",2)
    if len(parts)!=3 or parts[0]!=observation.get("host") or parts[1]!=str(pid) or not parts[2]:
        return False
    current=observation.get("identity")
    if observation["state"]=="exited":
        return True
    return isinstance(current,str) and current!=identity


def host_boot_time():
    """Return Unix timestamp of the current OS boot, or None if unavailable.

    Any local process started strictly before boot time cannot still be alive.
    """
    import time
    try:
        if sys.platform == "win32":
            import ctypes
            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel.GetTickCount64.restype = ctypes.c_uint64
            uptime_ms = int(kernel.GetTickCount64())
            if uptime_ms > 0:
                return time.time() - (uptime_ms / 1000.0)
        elif sys.platform.startswith("linux"):
            for line in Path("/proc/stat").read_text(encoding="utf-8").splitlines():
                if line.startswith("btime "):
                    return float(line.split()[1])
    except (OSError, ValueError, AttributeError):
        pass
    return None


def process_exited(identity, pid):
    """Convenience check returning True only when exact local PID+identity exited."""
    if not isinstance(identity, str) or not identity or type(pid) is not int:
        return False
    return identity_exited(identity, pid, observe_process(pid))
