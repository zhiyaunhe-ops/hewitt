"""Release-gated fence for old binary DML on the main scheduling ledger.

No provider, IPC listener, monitor, schema auto-migration or live activation
is created here. This is one defense beyond the entrypoint audit, not a
security boundary against SQLite file administrators or arbitrary old DDL.
"""
from dataclasses import dataclass
import hashlib
import json
import os
import sqlite3
import uuid

from ledger_commands import LedgerCommandExecutor
from ledger_connections import (LEDGER_SCHEMA_VERSION, read_snapshot, schema_version,
                                write_transaction)
from process_identity import identity_exited, observe_process


_TABLE = "hewitt_writer_fence"
_PREFIX = "hewitt_writer_fence_"
_UDF = "hewitt_writer_epoch"
_PROTOCOL = 1


class WriterFenceError(RuntimeError):
    pass


def _quote(name):
    if not isinstance(name, str) or not name or "\0" in name:
        raise WriterFenceError("bad ledger schema name")
    return '"' + name.replace('"', '""') + '"'


def _schema(con):
    return tuple(tuple(row) for row in con.execute("""SELECT name, sql FROM sqlite_master
        WHERE type='table' AND substr(name,1,7)<>'sqlite_'
        AND name <> ? ORDER BY name""", (_TABLE,)))


def _catalog_sql(table, event):
    name = _PREFIX + hashlib.sha256((table + ":" + event).encode()).hexdigest()[:24]
    sql = (f"CREATE TRIGGER {_quote(name)} BEFORE {event} ON {_quote(table)} "
           f"WHEN {_UDF}() IS NOT (SELECT epoch FROM {_TABLE} WHERE singleton=1) "
           "BEGIN SELECT RAISE(ABORT, 'use authenticated ledger owner'); END")
    return name, sql


def _triggers(schema):
    return dict(_catalog_sql(table, event)
                for table in tuple(name for name, _ in schema) + (_TABLE,)
                for event in ("INSERT", "UPDATE", "DELETE"))


@dataclass(frozen=True)
class Manifest:
    tables: tuple[str, ...]
    fingerprint: str


def _manifest(con, schema):
    digest = hashlib.sha256(
        json.dumps((schema_version(con), schema), ensure_ascii=False,
                   separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return Manifest(tuple(name for name, _ in schema), digest)


def snapshot_manifest(db):
    """Input to external write-adapter audit; no migration or verdict."""
    with read_snapshot(db) as con:
        return _manifest(con, _schema(con))


def writer_fence_present(con):
    """Any durable marker, including an incomplete epoch, fences old writers."""
    return con.execute("SELECT 1 FROM sqlite_master WHERE name=? OR "
                       "(type='trigger' AND substr(name,1,?)=?) LIMIT 1",
                       (_TABLE, len(_PREFIX), _PREFIX)).fetchone() is not None


def reject_legacy_connection(con):
    """Fast backward-compatible preflight before BEGIN IMMEDIATE."""
    if writer_fence_present(con):
        raise WriterFenceError("single_owner_required_for_legacy_mutation")


def require_standalone_dispatch(db):
    """Reject unported dispatchers before they prepare work or call a harness.

    This is a read-only early refusal, not a lease and not authority to start
    a provider. The existing Store.tx/DML checks still guard the actual claim.
    Activation continues to require that already-running workers are drained.
    A pause-only route is not the global writer fence.
    """
    try:
        with read_snapshot(db) as con:
            reject_legacy_connection(con)
    except sqlite3.Error as exc:
        raise WriterFenceError("standalone_dispatch_fence_unreadable") from exc


def _state(con):
    names = {row[0]: row[1] for row in con.execute("""SELECT name, sql FROM sqlite_master
               WHERE type='trigger' AND substr(name,1,?)=?""", (len(_PREFIX), _PREFIX))}
    marker = con.execute("SELECT type FROM sqlite_master WHERE name=?", (_TABLE,)).fetchone()
    if marker is None:
        if names:
            raise WriterFenceError("ledger_writer_fence_incomplete")
        return None
    if marker[0] != "table":
        raise WriterFenceError("ledger_writer_fence_incomplete")
    expected = _triggers(_schema(con))
    if names != expected:
        raise WriterFenceError("ledger_writer_fence_schema_changed")
    row = con.execute(f"SELECT protocol,epoch,pid,process_identity,manifest FROM {_TABLE} "
                      "WHERE singleton=1").fetchone()
    if row is None or row["protocol"] != _PROTOCOL:
        raise WriterFenceError("ledger_writer_fence_protocol_changed")
    try:
        if str(uuid.UUID(row["epoch"])) != row["epoch"]:
            raise ValueError
    except (ValueError, TypeError, AttributeError) as exc:
        raise WriterFenceError("ledger_writer_fence_epoch_invalid") from exc
    return dict(row)


class WriterFence:
    def __init__(self, store, owner_guard):
        self._db = store.db
        self._guard = owner_guard
        self._epoch = str(uuid.uuid4())
        self._pid = os.getpid()
        seen = observe_process(self._pid)
        self._process_identity = seen["identity"]
        if not callable(self._guard) or not self._guard() or not self._process_identity or seen["state"] != "live":
            raise WriterFenceError("ledger_writer_owner_not_current")
        # Stable callback object for the single existing executor binding.
        self.setup = self._setup

    def _setup(self, con):
        if not self._guard():
            raise WriterFenceError("ledger_writer_owner_not_current")
        con.create_function(_UDF, 0, lambda: self._epoch, deterministic=True)

    def activate(self, writer, *, expected_manifest, permit_first_fence=False):
        """Explicit release call under the original singleton and drained old owners.

        Caller must first attest all listed writer entrances have been ported
        or stopped. A recorded schema fingerprint is necessary, not proof of
        that external preflight. Mixed old readers can still take DB locks.
        """
        if (not isinstance(writer, LedgerCommandExecutor) or not isinstance(expected_manifest, Manifest)
                or type(permit_first_fence) is not bool
                or not writer.has_owner_setup(self._db, self.setup, self._guard) or not self._guard()):
            raise WriterFenceError("ledger_writer_binding_invalid")
        with write_transaction(self._db, timeout=0.15) as con:
            schema = _schema(con)
            current = _manifest(con, schema)
            if (current != expected_manifest or schema_version(con) != LEDGER_SCHEMA_VERSION
                    or not {"tasks", "items", "attempts", "ledger_command_receipts"} <= set(current.tables)):
                raise WriterFenceError("ledger_writer_fence_schema_changed")
            prior = _state(con)
            if prior is None:
                if not permit_first_fence:
                    raise WriterFenceError("ledger_writer_fence_not_authorized")
                con.execute(f"""CREATE TABLE {_TABLE} (
                    singleton INT PRIMARY KEY CHECK(singleton=1),
                    protocol INT NOT NULL, epoch TEXT NOT NULL, pid INT NOT NULL,
                    process_identity TEXT NOT NULL, manifest TEXT NOT NULL)""")
                con.execute(f"INSERT INTO {_TABLE} VALUES(1,?,?,?,?,?)",
                            (_PROTOCOL, self._epoch, self._pid, self._process_identity, current.fingerprint))
                for sql in _triggers(schema).values():
                    con.execute(sql)
            else:
                if prior["manifest"] != current.fingerprint:
                    raise WriterFenceError("ledger_writer_fence_schema_changed")
                same = (prior["pid"] == self._pid and prior["process_identity"] == self._process_identity
                        and prior["epoch"] == self._epoch)
                exited = identity_exited(prior["process_identity"], prior["pid"], observe_process(prior["pid"]))
                if not same and not exited:
                    raise WriterFenceError("ledger_writer_prior_owner_not_resolved")
                # Under the original owner lock, only this bootstrap transaction
                # can replace the prior persistent epoch after crash/release.
                con.create_function(_UDF, 0, lambda: prior["epoch"], deterministic=True)
                con.execute(f"UPDATE {_TABLE} SET epoch=?,pid=?,process_identity=? WHERE singleton=1",
                            (self._epoch, self._pid, self._process_identity))
            if not self._guard():
                raise WriterFenceError("ledger_writer_owner_not_current")
