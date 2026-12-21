"""One Windows dispatch handoff. Wait for native children; never interrupt a worker."""
from contextlib import closing
import ctypes
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time
import threading

import psutil

from release_from_git import verify


def workers(owner):
    return [p for p in owner.children() if p.name().lower() != "conhost.exe"]


def busy(con, db):
    # A historical unconfirmed seat is not proof of a running process. Keep
    # that seat intact; never discount it if invocation is even possible.
    if con.execute("SELECT 1 FROM items WHERE state='running' LIMIT 1").fetchone():
        return True
    if con.execute("SELECT 1 FROM attempts WHERE status='running' LIMIT 1").fetchone():
        return True
    if con.execute("""SELECT 1 FROM provider_slots s
        LEFT JOIN provider_execution_identity e ON e.request_id=s.request_id
        LEFT JOIN attempts a ON a.id=s.request_id
        WHERE s.released_at IS NULL AND (s.state!='unknown' OR a.finished IS NULL
        OR e.invocation_possible IS NOT 0 OR e.conflict IS NOT 0
        OR e.process_id IS NOT NULL OR e.session_id IS NOT NULL) LIMIT 1""").fetchone():
        return True
    return any((db.parent / "dsh-attempts" / ".terminal-returns-v1").glob("*.pending"))


def interrupt_isolated_owner(owner, *, detached_server=None, legacy_ignore=False):
    # Either signal is console-wide. Refuse unless the old owner and this helper
    # are the only attached processes. No TerminateProcess fallback.
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.FreeConsole()
    if not kernel.AttachConsole(owner.pid):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        pids = (ctypes.c_ulong * 3)()
        if (kernel.GetConsoleProcessList(pids, 3) != 2
                or set(pids[:2]) != {os.getpid(), owner.pid}
                or not owner.is_running() or
                workers(owner) != ([detached_server] if detached_server else [])):
            raise RuntimeError("No isolated idle owner console")
        # Filter the helper's own copy. Unlike an inheritable CTRL_C ignore
        # flag, this callback does not disable normal shutdown in successors.
        delivered = threading.Event()

        @ctypes.WINFUNCTYPE(ctypes.c_int, ctypes.c_ulong)
        def receive(event):
            if event in (0, 1):
                delivered.set()
                return 1
            return 0

        if (not kernel.SetConsoleCtrlHandler(None, False)
                or not kernel.SetConsoleCtrlHandler(receive, True)
                or not kernel.GenerateConsoleCtrlEvent(1 if legacy_ignore else 0, 0)):
            raise ctypes.WinError(ctypes.get_last_error())
        if not delivered.wait(5):
            raise RuntimeError("Isolated console signal not observed")
    finally:
        kernel.FreeConsole()


def register(*args):
    script = Path.home() / ".agents/skills/background-register/scripts/register.ps1"
    output = subprocess.check_output(["pwsh.exe", "-NoProfile", "-File", str(script), *args],
                                     stdin=subprocess.DEVNULL, stderr=subprocess.PIPE,
                                     creationflags=subprocess.CREATE_NO_WINDOW)
    return output.decode("utf8", errors="replace")


def launch(root, binding, log, mode="serve"):
    # Start-Process or an older console handoff can pass on the ignore bit.
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    if not kernel.SetConsoleCtrlHandler(None, False):
        raise ctypes.WinError(ctypes.get_last_error())
    entry = root / "dsh/bridge.py"
    info = subprocess.STARTUPINFO()
    info.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    info.wShowWindow = subprocess.SW_HIDE
    with log.open("ab") as stream:
        child = subprocess.Popen([sys.executable, "-B", "-X", "utf8", "-u", str(entry),
                                  str(binding), mode], cwd=root, stdin=subprocess.DEVNULL, stdout=stream, stderr=stream,
                                 creationflags=subprocess.CREATE_NEW_CONSOLE, startupinfo=info)
    try:
        child.wait(timeout=6)
    except subprocess.TimeoutExpired:
        print(mode, entry, child.pid, flush=True)
        return psutil.Process(child.pid)
    raise RuntimeError(f"Dispatcher exited during startup: {child.returncode}")


def main(previous, prepared, created):
    before, after = [json.loads(Path(path).read_text(encoding="utf-8-sig")) for path in (previous, prepared)]
    old, new = Path(before["release"]), Path(after["release"])
    binding, db = Path(after["binding"]), Path(after["db"])
    owner = psutil.Process(before["pid"])
    if (owner.create_time() != float(created) or Path(owner.exe()) != Path(sys.executable)
            or owner.cmdline()[5:] != [str(old / "dsh/bridge.py"), str(binding), "serve"]
            or before["db"] != after["db"] or before["binding"] != after["binding"]):
        raise RuntimeError("Dispatcher identity or binding changed")
    log = Path(prepared).with_suffix(".serve.log")
    initial = binding.stat().st_mtime_ns
    while owner.is_running():
        active = workers(owner)
        if active:
            print("Waiting for existing children:", [p.pid for p in active], flush=True)
            psutil.wait_procs(active)
            continue
        with closing(sqlite3.connect(db.as_uri()+"?mode=ro", uri=True, timeout=60)) as con:
            if busy(con, db):
                time.sleep(10)
                continue
        verify(new, after["commit"], after["manifest_sha256"])
        if binding.stat().st_mtime_ns != initial or not owner.is_running():
            raise RuntimeError("Binding or owner changed while waiting")
        # Exclude a simultaneous claim only for the time of the final checks
        # and signal. No ledger data, pauses or claims are modified here.
        with closing(sqlite3.connect(db.as_uri()+"?mode=rw", uri=True, timeout=60)) as con:
            con.execute("BEGIN IMMEDIATE")
            if busy(con, db) or workers(owner):
                continue
            interrupt_isolated_owner(owner)
        # The closing owner may still need the ledger to settle its writer.
        owner.wait()
        try:
            launch(new, binding, log)
        except Exception:
            launch(old, binding, log)
            raise
        task = ["-Id", "toolkit-yoncode-dispatch"]
        register(*task, "-Name", "Hewitt · YonCode 任务派发", "-Harness", "Codex", "-Kind", "常驻",
                 "-Purpose", "单调度器领取和回传；对确定未启动的内存暂缓按原项退避。",
                 "-Workspace", str(new), "-Entry", str(new / "dsh/bridge.py"), "-Log", str(log),
                 "-Schedule", "单实例 serve；退出与回执触发补位；空闲 2 秒复查。",
                 "-StopHint", "待执行和回传均结束后再切换唯一调度器。")
        report = register("-List", *task)
        if str(new / "dsh/bridge.py") not in report or "serve" not in report:
            raise RuntimeError("Dispatch registration readback mismatch")
        print(report, flush=True)
        return
    raise RuntimeError("Original dispatcher changed before handoff")


if __name__ == "__main__":
    main(*sys.argv[1:])
    register("-Remove", "-Id", "hewitt-idle-handoff")
    if "hewitt-idle-handoff" in register("-List"):
        raise RuntimeError("Handoff registration still present")
    print("Handoff complete", flush=True)
