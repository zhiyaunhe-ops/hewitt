"""Bounded command executor for the existing DSH owner, not a scheduler.

Only in-process, trusted adapters may construct authority/register handlers.
A handler is a short DB-only operation; it receives the same connection used
for its durable acknowledgement. There is no direct or IPC fallback.
"""
from collections import OrderedDict
from contextlib import contextmanager
from dataclasses import dataclass, field
import hashlib
import json
from itertools import count
from queue import Empty, Full, PriorityQueue
import sqlite3
from threading import Event, Lock, Thread, current_thread
import time
from types import MappingProxyType

from ledger_connections import read_snapshot, write_transaction


SCHEMA = """
CREATE TABLE IF NOT EXISTS ledger_command_receipts (
    scope TEXT NOT NULL,
    operation_id TEXT NOT NULL,
    principal TEXT NOT NULL,
    kind TEXT NOT NULL,
    task_id TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    result TEXT NOT NULL,
    committed_at REAL NOT NULL,
    PRIMARY KEY(scope, operation_id)
);
"""

_MAX_DOCUMENT_BYTES = 256 * 1024
_MAX_LOCAL_COMMAND_BYTES = 2 * 1024 * 1024 + 1024


@dataclass(frozen=True)
class CommandAuthority:
    """Server-derived identity; never construct from command/request JSON."""

    principal: str
    scope: str
    task_ids: frozenset[str]

    def __post_init__(self):
        if not _identifier(self.principal) or not _identifier(self.scope):
            raise ValueError("Invalid trusted command identity")
        if not isinstance(self.task_ids, frozenset) or any(
            not _identifier(value) for value in self.task_ids
        ):
            raise ValueError("Trusted task_ids must be a frozenset of bounded identifiers")


@dataclass(frozen=True)
class LedgerCommand:
    kind: str
    operation_id: str
    task_id: str
    item_id: str | None = None
    expected_generation: int | None = None
    request_id: str | None = None
    params: dict = field(default_factory=dict)
    expected_goal_revision: int | None = None
    expected_plan_revision: int | None = None


@dataclass(frozen=True)
class CommandHandler:
    # Both callbacks must be bounded DB-only work. authorize must enforce
    # existing adapter authority against the same transaction. Existing
    # generation/CAS/business checks still belong to the domain operation.
    apply: object
    authorize: object
    max_params_bytes: int = _MAX_DOCUMENT_BYTES
    on_refusal: object = None

    def __post_init__(self):
        if self.on_refusal is not None and not callable(self.on_refusal):
            raise ValueError("Invalid domain refusal handler")
        if not callable(self.apply) or not callable(self.authorize):
            raise ValueError("Both a command mutation and its authorizer are required")
        if type(self.max_params_bytes) is not int or not 1024 <= self.max_params_bytes <= _MAX_LOCAL_COMMAND_BYTES:
            raise ValueError("Invalid trusted parameter budget")


@dataclass(frozen=True)
class CommandResult:
    status: str
    operation_id: str
    value: dict | None = None
    retry_at: float | None = None
    code: str | None = None


@dataclass
class _Pending:
    command: LedgerCommand
    authority: CommandAuthority
    fingerprint: str
    committed: Event = field(default_factory=Event)
    result: CommandResult | None = None


def _identifier(value):
    return (isinstance(value, str) and 0 < len(value) <= 256
            and value == value.strip() and not any(ord(c) < 32 for c in value))


def _encode(value, max_bytes=_MAX_DOCUMENT_BYTES):
    if not isinstance(value, dict):
        raise ValueError("Command parameters/results must be JSON objects")
    raw = json.dumps(value, sort_keys=True, ensure_ascii=False,
                     separators=(",", ":"), allow_nan=False)
    if len(raw.encode("utf-8")) > max_bytes:
        raise ValueError("Ledger command document exceeds size limit")
    return raw


def _canonical(command, max_params_bytes):
    fields = vars(command)
    for field_name in ("kind", "operation_id", "task_id", "item_id", "request_id"):
        value = fields[field_name]
        if value is None and field_name in ("item_id", "request_id"):
            continue
        if not _identifier(value):
            raise ValueError("Invalid command identity")
    for field_name in ("expected_generation", "expected_goal_revision", "expected_plan_revision"):
        value = fields[field_name]
        if value is not None and (type(value) is not int or value < 0):
            raise ValueError("Invalid command generation/revision")
    if command.item_id is not None and command.expected_generation is None:
        raise ValueError("Item commands require an exact expected generation")
    if command.request_id is not None and command.item_id is None:
        raise ValueError("Request commands require item and generation")
    _encode(command.params, max_params_bytes)
    serial = _encode(fields, max_params_bytes + 4096)
    return LedgerCommand(**json.loads(serial)), hashlib.sha256(serial.encode("utf-8")).hexdigest()


def _sqlite_kind(exc):
    code = getattr(exc, "sqlite_errorcode", None)
    if not isinstance(code, int):
        return "unknown_sqlite_error"
    primary = code & 0xff
    if primary == sqlite3.SQLITE_BUSY:
        return "sqlite_busy"
    if primary in (sqlite3.SQLITE_IOERR, sqlite3.SQLITE_FULL, sqlite3.SQLITE_CANTOPEN,
                   sqlite3.SQLITE_READONLY, sqlite3.SQLITE_PERM):
        return "sqlite_unavailable"
    if primary == sqlite3.SQLITE_LOCKED:
        return "sqlite_locked"
    if primary in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB):
        return "sqlite_corrupt"
    return "sqlite_error"


class _OwnerChanged(RuntimeError):
    pass


@contextmanager
def _bounded_sql(con, *, mutation=False):
    # An authorizer's read-and-decide path cannot accidentally mutate. An
    # apply callback cannot commit, attach/reconfigure another DB, or do DDL;
    # the executor owns the transaction and durable receipt.
    allowed = {sqlite3.SQLITE_READ, sqlite3.SQLITE_SELECT, sqlite3.SQLITE_FUNCTION,
               sqlite3.SQLITE_RECURSIVE}
    if mutation:
        allowed |= {sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE}

    def authorize(action, _arg1, _arg2, db, _source):
        if action in allowed and db in (None, "main"):
            return sqlite3.SQLITE_OK
        return sqlite3.SQLITE_DENY

    con.set_authorizer(authorize)
    try:
        yield
    finally:
        con.set_authorizer(None)


class LedgerCommandExecutor:
    """One serial DB-only worker created by the already fenced DSH owner.

    owner_guard must check the holder of the original singleton, not merely
    process liveness. Only verified caller adapters should be wired to this
    object. It accepts no SQL from callers and starts no business executor.
    """

    def __init__(self, store, handlers, *, owner_guard, max_pending=16, busy_timeout=0.15,
                 connection_setup=None):
        if not callable(owner_guard):
            raise ValueError("Existing singleton owner guard is required")
        conn_setups = (connection_setup if isinstance(connection_setup, tuple)
                       else () if connection_setup is None else (connection_setup,))
        if not all(callable(setup) for setup in conn_setups):
            raise ValueError("Trusted writer connection setup must be callable")
        if type(max_pending) is not int or not 1 <= max_pending <= 256:
            raise ValueError("Invalid writer queue capacity")
        if not 0.01 <= busy_timeout <= 0.25:
            raise ValueError("Use bounded SQLite write contention waits")
        if any(not _identifier(kind) or not isinstance(fn, CommandHandler)
               for kind, fn in handlers.items()):
            raise ValueError("Invalid trusted command registration")
        self._db = store.db
        self._handlers = MappingProxyType(dict(handlers))
        self._owner_guard = owner_guard
        self._connection_setups = conn_setups
        self._busy_timeout = busy_timeout
        # The queue includes no copy of an unvalidated command from the wire.
        self._queue = PriorityQueue(maxsize=max_pending)
        self._sequence = count()
        self._lock = Lock()
        self._open = True
        self._pending = {}
        self._recent_uncommitted = OrderedDict()
        self._active = None
        self._counts = {}
        self._recent_result = None
        self._worker = Thread(target=self._run, name="ledger-command-owner", daemon=True)
        self._worker.start()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def close(self, timeout=2.0):
        with self._lock:
            self._open = False
        if current_thread() is not self._worker:
            self._worker.join(timeout=timeout)
        return not self._worker.is_alive()

    def health(self):
        """Process-local telemetry only; contains no task/receipt/identity data."""
        with self._lock:
            active = self._active
            return {
                "open": self._open,
                "queue_depth": self._queue.qsize(),
                "active_kind": active[0] if active else None,
                "active_age_seconds": round(time.monotonic()-active[1], 6) if active else None,
                "results_by_status": dict(self._counts),
                "last_result": dict(self._recent_result) if self._recent_result else None,
            }

    def owns_handler(self, db, kind, handler, setup, owner_guard):
        """Trusted bootstrap check; not callable by an IPC/network peer."""
        return (db == self._db and self._handlers.get(kind) is handler
                and self.has_owner_setup(db, setup, owner_guard))

    def has_owner_setup(self, db, setup, owner_guard):
        return (db == self._db and self._owner_guard is owner_guard
                and any(hook is setup for hook in self._connection_setups))

    def setup_owner_connection(self, con):
        """Trusted administrative/bootstrap caller only; no transport dispatch."""
        if not self._owner_guard():
            raise _OwnerChanged()
        for setup in self._connection_setups:
            setup(con)

    def submit(self, command, authority, *, wait=0.0):
        if current_thread() is self._worker:
            raise RuntimeError("A ledger command handler cannot enqueue another command")
        if not isinstance(command, LedgerCommand) or not isinstance(authority, CommandAuthority):
            raise ValueError("Typed command and trusted authority are required")
        if type(wait) not in (float, int) or not 0 <= wait <= 5:
            raise ValueError("Invalid wait budget")
        op = command.operation_id
        if not _identifier(command.kind) or not _identifier(command.task_id):
            return CommandResult("rejected", op, code="invalid_command")
        if command.kind not in self._handlers or command.task_id not in authority.task_ids:
            return CommandResult("rejected", op, code="command_not_authorized")
        try:
            command, fingerprint = _canonical(command, self._handlers[command.kind].max_params_bytes)
        except (TypeError, ValueError, RecursionError, UnicodeError):
            return CommandResult("rejected", op, code="invalid_command")
        key = authority.scope, op
        with self._lock:
            if not self._open:
                return CommandResult("unavailable", op, code="writer_closed")
            pending = self._pending.get(key)
            if pending is not None:
                if pending.authority.principal != authority.principal or pending.fingerprint != fingerprint:
                    return CommandResult("conflict", op, code="operation_identity_conflict")
                # Do not use a queued/admitted call to widen a caller's scope.
                if pending.authority != authority:
                    return CommandResult("rejected", op, code="authority_scope_changed")
            else:
                pending = _Pending(command, authority, fingerprint)
                try:
                    # FIFO within a class; renewals precede queued maintenance.
                    priority = 0 if command.kind in ("task_heartbeat", "reserved_heartbeat") else 1
                    self._queue.put_nowait((priority, next(self._sequence), pending))
                except Full:
                    return CommandResult("backpressure", op, retry_at=time.time()+self._busy_timeout,
                                         code="writer_queue_full")
                self._pending[key] = pending
                self._recent_uncommitted.pop(key, None)
        if pending.committed.wait(wait):
            return pending.result
        return CommandResult("pending", op, code="check_operation_receipt")

    def status(self, operation_id, authority):
        """No queued read, DDL, or unscoped disclosure; absent is not a rollback."""
        if not isinstance(authority, CommandAuthority) or not _identifier(operation_id):
            raise ValueError("Operation identity and trusted authority are required")
        key = authority.scope, operation_id
        with self._lock:
            pending = self._pending.get(key)
            if pending is not None and (pending.authority.principal != authority.principal
                                        or pending.command.task_id not in authority.task_ids):
                return CommandResult("rejected", operation_id, code="receipt_not_authorized")
        try:
            with read_snapshot(self._db) as con:
                prior = self._receipt(con, authority.scope, operation_id)
        except sqlite3.Error as exc:
            return CommandResult("unavailable", operation_id, code=_sqlite_kind(exc))
        if prior is None:
            # Durable success outranks transient observations. The bounded
            # cache exposes actual asynchronous BUSY/rejection, not an ack;
            # once this expires a missing receipt is still merely unknown.
            with self._lock:
                previous = self._recent_uncommitted.get(key) if key not in self._pending else None
                if previous is not None:
                    principal, task_id, expires, result = previous
                    if expires > time.monotonic():
                        if principal != authority.principal or task_id not in authority.task_ids:
                            return CommandResult("rejected", operation_id, code="receipt_not_authorized")
                        return result
                    self._recent_uncommitted.pop(key)
            return CommandResult("pending", operation_id, code="receipt_not_observed")
        if prior["principal"] != authority.principal or prior["task_id"] not in authority.task_ids:
            return CommandResult("rejected", operation_id, code="receipt_not_authorized")
        return CommandResult("committed", operation_id, value=json.loads(prior["result"]))

    @staticmethod
    def _receipt(con, scope, op):
        return con.execute("""SELECT * FROM ledger_command_receipts
                              WHERE scope=? AND operation_id=?""", (scope, op)).fetchone()

    @staticmethod
    def _current_fence(con, command):
        if con.execute("SELECT 1 FROM tasks WHERE id=?", (command.task_id,)).fetchone() is None:
            return False
        if command.item_id is not None:
            item = con.execute("SELECT task_id,attempt FROM items WHERE id=?",
                               (command.item_id,)).fetchone()
            if not item or (item["task_id"], item["attempt"]) != (command.task_id, command.expected_generation):
                return False
        if command.request_id is not None:
            request = con.execute("SELECT task_id,item_id,generation FROM attempts WHERE id=?",
                                  (command.request_id,)).fetchone()
            if not request or tuple(request) != (command.task_id, command.item_id, command.expected_generation):
                return False
        if command.expected_goal_revision is not None or command.expected_plan_revision is not None:
            row = con.execute("""SELECT goal_revision,plan_revision FROM task_versions
                                WHERE task_id=?""", (command.task_id,)).fetchone()
            goal, plan = tuple(row) if row else (1, 0)
            if (command.expected_goal_revision is not None and goal != command.expected_goal_revision
                or command.expected_plan_revision is not None and plan != command.expected_plan_revision):
                return False
        return True

    def _apply_one(self, con, pending):
        command, auth = pending.command, pending.authority
        op = command.operation_id
        handler = self._handlers[command.kind]
        with _bounded_sql(con):
            authorized = handler.authorize(con, auth, command)
        if authorized is not True:
            return CommandResult("rejected", op, code="command_not_authorized")
        prior = self._receipt(con, auth.scope, op)
        if prior:
            if prior["principal"] != auth.principal or prior["fingerprint"] != pending.fingerprint:
                return CommandResult("conflict", op, code="operation_identity_conflict")
            return CommandResult("committed", op, value=json.loads(prior["result"]))
        if not self._current_fence(con, command):
            return CommandResult("rejected", op, code="stale_command_fence")
        if handler.on_refusal is not None:
            con.execute("SAVEPOINT domain_action")
        try:
            with _bounded_sql(con, mutation=True):
                applied = handler.apply(con, auth, command)
        except ValueError as error:
            if handler.on_refusal is None:
                raise
            # Undo even a late admission failure before recording its disposition.
            con.execute("ROLLBACK TO domain_action")
            with _bounded_sql(con, mutation=True):
                applied = handler.on_refusal(con, auth, command, error)
        if handler.on_refusal is not None:
            con.execute("RELEASE domain_action")
        value = _encode(applied)
        if not self._owner_guard():
            raise _OwnerChanged()
        con.execute("INSERT INTO ledger_command_receipts VALUES(?,?,?,?,?,?,?,?)",
                    (auth.scope, op, auth.principal, command.kind, command.task_id,
                     pending.fingerprint, value, time.time()))
        return CommandResult("committed", op, value=json.loads(value))

    def _apply_batch(self, batch):
        """Drain already waiting operations, never wait to form a batch.

        Each command keeps its own authority, rollback boundary and receipt.
        No caller sees a successful acknowledgement before the shared commit.
        """
        def all_results(status, code):
            return [CommandResult(status, p.command.operation_id, code=code) for p in batch]

        if not self._owner_guard():
            return all_results("unavailable", "owner_not_current")
        committing = False
        try:
            with write_transaction(self._db, timeout=self._busy_timeout) as con:
                self.setup_owner_connection(con)
                results = []
                for pending in batch:
                    if not self._owner_guard():
                        raise _OwnerChanged()
                    con.execute("SAVEPOINT operation")
                    try:
                        result = self._apply_one(con, pending)
                    except ValueError:
                        con.execute("ROLLBACK TO operation")
                        result = CommandResult("rejected", pending.command.operation_id,
                                               code="domain_validation_failed")
                    except _OwnerChanged:
                        raise
                    except sqlite3.Error as exc:
                        if not con.in_transaction or _sqlite_kind(exc) != "sqlite_error":
                            raise
                        con.execute("ROLLBACK TO operation")
                        result = CommandResult("error", pending.command.operation_id, code="sqlite_error")
                    except Exception:
                        con.execute("ROLLBACK TO operation")
                        result = CommandResult("error", pending.command.operation_id,
                                               code="unhandled_command_error")
                    con.execute("RELEASE operation")
                    results.append(result)
                if not self._owner_guard():
                    raise _OwnerChanged()
                committing = True
            return results
        except _OwnerChanged:
            return all_results("unavailable", "owner_not_current")
        except sqlite3.Error as exc:
            if committing:
                return all_results("pending", "commit_ack_unknown")
            kind = _sqlite_kind(exc)
            if kind == "sqlite_busy":
                return [CommandResult("contended", p.command.operation_id,
                                      retry_at=time.time()+self._busy_timeout, code=kind) for p in batch]
            if kind == "sqlite_unavailable":
                return all_results("unavailable", kind)
            return all_results("error", kind)

    def _run(self):
        while True:
            try:
                _, _, pending = self._queue.get(timeout=0.025)
            except Empty:
                with self._lock:
                    if not self._open and self._queue.empty():
                        return
                continue
            batch = [pending]
            while len(batch) < 10:
                try:
                    batch.append(self._queue.get_nowait()[2])
                except Empty:
                    break
            started = time.monotonic()
            with self._lock:
                self._active = (pending.command.kind, started)
            try:
                results = self._apply_batch(batch)
            except Exception:
                results = [CommandResult("error", p.command.operation_id,
                                         code="unhandled_command_error") for p in batch]
            with self._lock:
                self._active = None
                for pending, result in zip(batch, results):
                    self._counts[result.status] = self._counts.get(result.status, 0) + 1
                    self._recent_result = {"status": result.status, "code": result.code,
                                           "observed_at": time.time(),
                                           "duration_ms": round((time.monotonic()-started)*1000, 3)}
                    key = pending.authority.scope, pending.command.operation_id
                    self._pending.pop(key, None)
                    if result.status != "committed":
                        self._recent_uncommitted[key] = (pending.authority.principal, pending.command.task_id,
                                                         time.monotonic()+15.0, result)
                        if len(self._recent_uncommitted) > 256:
                            self._recent_uncommitted.popitem(last=False)
                    pending.result = result
                    pending.committed.set()
                    self._queue.task_done()
