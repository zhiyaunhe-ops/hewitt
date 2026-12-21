"""Keep the two singleton DSH owners with their explicitly bound Windows HUD."""
import errno
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time


def owned(path):
    # Test the same byte as bridge.worker_lock / sample_return_wake.watch.
    # A leftover file on disk is not a live owner. Never truncate or write it.
    import msvcrt
    try:
        stream = path.open("r+b")
    except FileNotFoundError:
        return False
    with stream:
        try:
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            if exc.errno == errno.EACCES:
                return True
            raise
        msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
    return False


def launch(root, binding, mode):
    info = subprocess.STARTUPINFO()
    info.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    info.wShowWindow = subprocess.SW_HIDE
    with (binding.parent / f"workspace-{mode}.log").open("ab") as log:
        return subprocess.Popen(
            [sys.executable, "-B", "-X", "utf8", "-u", str(root / "dsh" / "bridge.py"),
             str(binding), mode],
            cwd=root, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
            creationflags=subprocess.CREATE_NEW_CONSOLE, startupinfo=info)


class Worker:
    def __init__(self, mode):
        self.mode = mode
        self.child = None
        self.retry_at = 0
        self.delay = 5
        self.stable_since = None

    def check(self, path, root, binding):
        now = time.monotonic()
        if self.child is not None and self.child.poll() is not None:
            print(f"Hewitt {self.mode} exited: {self.child.returncode}", file=sys.stderr, flush=True)
            self.child = None
        if owned(path):
            if self.stable_since is None:
                self.stable_since = now
            if now - self.stable_since >= 60:
                self.delay = 5
                self.retry_at = 0
            return "owned"
        self.stable_since = None
        if self.child is not None:
            return "starting"
        if now < self.retry_at:
            return "backoff"
        self.retry_at = now + self.delay
        self.delay = min(self.delay * 2, 60)
        self.child = launch(root, binding, self.mode)
        print(f"Hewitt started {self.mode} PID {self.child.pid}", file=sys.stderr, flush=True)
        return "starting"


class ManagedWorkers:
    def __init__(self, binding, db, port):
        self.binding = Path(binding).resolve()
        self.db = Path(db).resolve()
        self.port = port
        self.workers = [Worker("serve"), Worker("sample_return_wake")]
        self.state = {w.mode: "checking" for w in self.workers}

    def check(self):
        cfg = json.loads(self.binding.read_text(encoding="utf-8-sig"))
        host = cfg.get("hewitt_host") or {}
        if host.get("port") != self.port:
            return {}
        root = Path(host["root"])
        if (not root.is_absolute() or root.resolve() != Path(__file__).resolve().parents[1]
                or not (root / "dsh" / "bridge.py").is_file()
                or Path(cfg["db"]).resolve() != self.db or not self.db.is_file()
                or Path(cfg["python"]).resolve() != Path(sys.executable).resolve()
                or cfg.get("resident_terminal_recovery") is not True):
            raise ValueError("Hewitt host, interpreter or resident ledger binding changed")
        locks = {"serve": self.db.with_suffix(".dsh-worker.lock")}
        if cfg.get("sample_return_wake"):
            cursor = Path(cfg["sample_return_wake"]["cursor"])
            if not cursor.is_absolute():
                raise ValueError("Expected an absolute SAMPLE cursor")
            locks["sample_return_wake"] = cursor.resolve().with_suffix(".watch.lock")
        status = {}
        for worker in self.workers:
            if worker.mode not in locks:
                continue
            try:
                status[worker.mode] = worker.check(locks[worker.mode], root, self.binding)
            except OSError as exc:
                status[worker.mode] = f"unavailable: {exc}"
        return status

    def run(self, stop):
        while not stop.is_set():
            try:
                status = self.check()
            except (OSError, ValueError, KeyError, TypeError) as exc:
                status = {"binding": f"unavailable: {exc}"}
            if status != self.state:
                self.state = status
                print(f"Hewitt workers: {status}", file=sys.stderr, flush=True)
            stop.wait(5)

    def start(self, stop):
        threading.Thread(target=self.run, args=(stop,), name="hewitt-workers", daemon=True).start()
