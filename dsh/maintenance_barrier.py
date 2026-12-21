"""Owner-only fenced maintenance control. No SQLite task pauses or scheduler.

The existing singleton owner is the only writer of this control file. A
restart with an unresolved record holds new admissions until trusted owner
recovery resolves the record; it does not silently reopen business work.
"""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import tempfile
from threading import RLock
import time

from receipt_spool import ReceiptSpool, _safe_type, _win_protect, canonical_id

SCHEMA = "hewitt.maintenance-drain.v1"


class DrainRefused(RuntimeError):
    pass


def _replace(source, destination):
    if os.name == "nt":
        import ctypes as c
        from ctypes import wintypes as w
        kernel = c.WinDLL("kernel32", use_last_error=True)
        kernel.MoveFileExW.argtypes, kernel.MoveFileExW.restype = (w.LPCWSTR, w.LPCWSTR, w.DWORD), w.BOOL
        if not kernel.MoveFileExW(str(source), str(destination), 0x9):  # REPLACE_EXISTING | WRITE_THROUGH
            raise c.WinError(c.get_last_error())
    else:
        os.replace(source, destination)
        fd = os.open(destination.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


class MaintenanceBarrier:
    def __init__(self, db, owner, *, clock=time.time):
        if (not isinstance(owner, dict) or set(owner) != {"instance", "pid", "creation"}
                or type(owner["pid"]) is not int or not 0 < owner["pid"] <= 0xffffffff
                or not isinstance(owner["creation"], str) or not owner["creation"]):
            raise ValueError("The existing owner must supply its process identity")
        canonical_id(owner["instance"])
        self._owner = dict(owner)
        self._storage = ReceiptSpool(db)
        self._path = self._storage.path / "maintenance-drain.v1"
        self._clock, self._guard, self._active = clock, RLock(), 0
        self._record = None
        self._fault = False
        self._load()

    def _load(self):
        try:
            if not self._path.exists():
                return
            self._storage._guard_spool()
            _safe_type(self._path)
            with self._path.open("rb") as stream:
                data = stream.read(16385)
            if os.name == "nt":
                data = _win_protect(data, decrypt=True)
            if len(data) > 16384:
                raise ValueError("Invalid drain journal")
            record = json.loads(data)
            required = {"schema", "request_id", "owner", "release", "phase", "created", "updated"}
            if (not isinstance(record, dict) or set(record) != required or record["schema"] != SCHEMA
                    or record["phase"] not in ("requested", "cutover", "aborted")
                    or not re.fullmatch(r"[0-9a-f]{40}", record["release"])
                    or not isinstance(record["owner"], dict)):
                raise ValueError("Invalid drain journal")
            canonical_id(record["request_id"])
            self._record = record
        except (OSError, TypeError, ValueError, RecursionError):
            # Do not make a process restart an implicit maintenance abort.
            self._fault = True

    def _save(self, record):
        self._storage.ensure_private()
        data = json.dumps(record, allow_nan=False, sort_keys=True, separators=(",", ":")).encode()
        if os.name == "nt":
            data = _win_protect(data)
        descriptor, name = tempfile.mkstemp(dir=self._storage.path, prefix=".maint-")
        temporary = Path(name)
        try:
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            _replace(temporary, self._path)
        finally:
            temporary.unlink(missing_ok=True)

    def _transition(self, record):
        try:
            self._save(record)
        except (OSError, ValueError):
            # A caller timeout/error is not proof that an atomic replace did
            # not land (e.g., success then parent-directory fsync error).
            self._fault = True
            raise
        self._record = record

    def status(self):
        with self._guard:
            previous = self._record or {}
            phase = previous.get("phase")
            fenced = self._fault or phase in ("requested", "cutover")
            return {"fenced": fenced, "fault": self._fault, "request_id": previous.get("request_id"),
                    "release": previous.get("release"), "phase": phase or "open",
                    "owner_current": bool(self._record and previous.get("owner") == self._owner),
                    "admission_boundaries": self._active}

    @contextmanager
    def admission(self):
        with self._guard:
            if self.status()["fenced"]:
                raise DrainRefused("This owner has fenced new admissions for maintenance")
            self._active += 1
        try:
            yield
        finally:
            with self._guard:
                self._active -= 1

    def request(self, *, request_id, release, expected_owner):
        canonical_id(request_id)
        if not isinstance(release, str) or not re.fullmatch(r"[0-9a-f]{40}", release):
            raise ValueError("Expected an exact release commit")
        with self._guard:
            if self._fault or expected_owner != self._owner:
                raise DrainRefused("The drain request does not have the current proven owner")
            if self._record and self._record["request_id"] == request_id:
                if self._record["owner"] != self._owner or self._record["release"] != release:
                    raise DrainRefused("The drain request conflicts with its durable owner or release")
                return self.status()
            if self.status()["fenced"]:
                raise DrainRefused("A durable drain must be reconciled before requesting another")
            now = self._clock()
            self._transition({"schema": SCHEMA, "request_id": request_id, "owner": self._owner,
                              "release": release, "phase": "requested", "created": now, "updated": now})
            return self.status()

    def abort(self, *, request_id, expected_owner):
        """Only the same live owner can explicitly abort its pre-cutover barrier."""
        with self._guard:
            if (self._fault or not self._record or expected_owner != self._owner
                    or self._record["owner"] != self._owner or self._record["request_id"] != request_id
                    or self._record["phase"] not in ("requested", "aborted")):
                raise DrainRefused("Cannot abort an unresolved or different owner's drain")
            if self._record["phase"] == "requested":
                self._transition({**self._record, "phase": "aborted", "updated": self._clock()})
            return self.status()

    def mark_cutover(self, *, request_id, expected_owner, verify_safe):
        """No activation side effect; require original owner and a fresh external safety check."""
        with self._guard:
            if (self._fault or not self._record or expected_owner != self._owner
                    or self._record["owner"] != self._owner or self._record["request_id"] != request_id
                    or self._record["phase"] != "requested" or self._active != 0):
                raise DrainRefused("Cutover requires the exact owner and a settled admission barrier")
            # Future integration supplies authoritative in-flight/generation/
            # callback/manifest checks. A drained admission count alone is
            # deliberately insufficient.
            if not callable(verify_safe) or verify_safe() is not True:
                raise DrainRefused("Unsafe executor/callback state is not disproven")
            self._transition({**self._record, "phase": "cutover", "updated": self._clock()})
            return self.status()

    def recover_dead_owner(self, *, expected_owner):
        """Explicitly recover an orphaned maintenance barrier whose persisted owner process has exited."""
        from process_identity import process_exited
        with self._guard:
            if expected_owner != self._owner:
                raise DrainRefused("Dead-owner recovery requires the current proven owner")
            if not self._record or self._record["phase"] not in ("requested", "cutover"):
                return self.status()
            prior = self._record.get("owner") or {}
            if prior == self._owner:
                raise DrainRefused("Current live owner must use abort() instead of dead-owner recovery")
            pid = prior.get("pid")
            creation = prior.get("creation")
            if type(pid) is not int or not isinstance(creation, str) or not process_exited(creation, pid):
                raise DrainRefused("Previous maintenance owner is not proven exited")
            self._fault = False
            self._transition({**self._record, "phase": "aborted", "owner": self._owner, "updated": self._clock()})
            return self.status()
