"""Connection roles for the existing SQLite ledger.

Only an explicit bootstrap path may create a database. Snapshot callers never
perform DDL or repair state. Online command writes use their own short budget.
"""
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from pathlib import Path
import sqlite3
import time


LEDGER_SCHEMA_VERSION = 2
_polling = ContextVar("ledger_dispatch_poll", default=False)


@contextmanager
def dispatch_poll():
    """Bound lock waits only until a synchronous poll has acquired work."""
    token = _polling.set(True)
    try:
        yield
    finally:
        _polling.reset(token)


def _connect(db, mode, timeout):
    uri = Path(db).resolve().as_uri() + "?mode=" + mode
    con = sqlite3.connect(uri, uri=True, timeout=timeout, isolation_level=None)
    con.row_factory = sqlite3.Row
    try:
        con.execute("PRAGMA foreign_keys=ON")
        con.execute("PRAGMA query_only=" + ("ON" if mode == "ro" else "OFF"))
        if mode != "ro":
            con.execute("PRAGMA synchronous=FULL")
        return con
    except BaseException:
        con.close()
        raise


@contextmanager
def read_snapshot(db, *, timeout=0.25):
    """A short, enforced read-only snapshot of an existing database."""
    con = _connect(db, "ro", timeout)
    try:
        con.execute("BEGIN DEFERRED")
        yield con
    finally:
        try:
            if con.in_transaction:
                con.rollback()
        finally:
            con.close()


@contextmanager
def write_transaction(db, *, timeout, create=False, preflight=None):
    """The caller owns the write authority; this function never retries."""
    if _polling.get():
        timeout = min(timeout, 0.15)
    con = _connect(db, "rwc" if create else "rw", timeout)
    try:
        if preflight is not None:
            preflight(con)
        con.execute("BEGIN IMMEDIATE")
        yield con
        con.commit()
    except BaseException:
        if con.in_transaction:
            con.rollback()
        raise
    finally:
        con.close()


@contextmanager
def intake_transaction(db, *, preflight, timeout=45.0):
    """Serialize local intake across MCP processes; never replay a transaction body."""
    from hud_wake import file_lock
    path = Path(db).resolve()
    gate = path.with_name(path.name + ".intake.lock")
    if _polling.get():
        timeout = min(timeout, 0.15)
    deadline = time.monotonic() + timeout

    def remaining():
        budget = deadline - time.monotonic()
        if budget <= 0:
            raise TimeoutError("intake_busy: timed out before starting the task write")
        return budget

    with ExitStack() as stack:
        while not stack.enter_context(file_lock(gate, blocking=False)):
            stack.close()
            time.sleep(min(0.05, remaining()))
        # Other writers do not use the gate. Retry only setup and BEGIN;
        # the body and commit run once, outside the retry loop.
        while True:
            try:
                con = stack.enter_context(write_transaction(
                    db, timeout=min(remaining(), 5), preflight=preflight))
                break
            except sqlite3.OperationalError as exc:
                if (getattr(exc, "sqlite_errorcode", 0) & 255) != sqlite3.SQLITE_BUSY:
                    raise
                time.sleep(min(0.05, remaining()))
        if not _polling.get():
            con.execute("PRAGMA busy_timeout=15000")
        yield con


def schema_version(con):
    return con.execute("PRAGMA user_version").fetchone()[0]


def apply_schema_sql(con, script):
    """Apply fixed, checked-in DDL without sqlite3.executescript's implicit COMMIT."""
    if not con.in_transaction:
        raise RuntimeError("Schema statements require an enclosing migration transaction")
    buf = []
    for char in script:
        buf.append(char)
        if char == ";":
            statement = "".join(buf)
            # complete_statement keeps semicolons in strings, comments, and
            # compound CREATE TRIGGER bodies inside the same statement.
            if sqlite3.complete_statement(statement):
                con.execute(statement)
                buf.clear()
    if "".join(buf).strip():
        raise ValueError("Incomplete ledger schema statement")
