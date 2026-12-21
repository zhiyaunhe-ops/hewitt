"""Persistent routing/fencing for the first online mutation: queue pause.

Activation is explicit, after a compatible owner is listening under the
existing DSH lock. Owner outage never clears the route or enables a fallback.
The SQLite fence prevents older supported binaries taking the old UPDATE path;
it is not a sandbox for an operator with arbitrary database-file access.
"""
from dataclasses import dataclass
import sqlite3
import uuid

from ledger_connections import read_snapshot, schema_version, write_transaction, LEDGER_SCHEMA_VERSION

PROTOCOL = 1
_ROUTE = "hewitt_online_pause"
_FENCE = "hewitt_online_pause_fence"
_FN = "hewitt_online_pause_authority"


class PauseRouteError(RuntimeError):
    def __init__(self, code, operation_id=None):
        self.code = code
        self.operation_id = operation_id
        super().__init__(code + (f" (operation {operation_id}; read back before retry)" if operation_id else ""))


def operation_uuid(text):
    try:
        return isinstance(text, str) and str(uuid.UUID(text)) == text
    except ValueError:
        return False


@dataclass(frozen=True)
class Route:
    protocol: int
    epoch: str
    pid: int
    process_identity: str

    @property
    def pipe_name(self):
        return r"\\.\pipe\hewitt-online-pause-" + self.epoch


def read_route(con):
    rows = con.execute("""SELECT name, type FROM sqlite_master
                          WHERE name IN (?,?)""", (_ROUTE, _FENCE)).fetchall()
    if not rows:
        return None
    if {tuple(row) for row in rows} != {(_ROUTE, "table"), (_FENCE, "trigger")}:
        raise PauseRouteError("owner_route_incomplete")
    row = con.execute("SELECT protocol,epoch,pid,process_identity FROM hewitt_online_pause WHERE singleton=1").fetchone()
    if row is None:
        raise PauseRouteError("owner_route_incomplete")
    route = Route(*row)
    if route.protocol != PROTOCOL:
        raise PauseRouteError("owner_protocol_incompatible")
    if not operation_uuid(route.epoch) or type(route.pid) is not int or not 0 < route.pid <= 0xffffffff:
        raise PauseRouteError("owner_route_invalid")
    if not isinstance(route.process_identity, str) or not route.process_identity:
        raise PauseRouteError("owner_route_invalid")
    return route


def existing_route(db):
    try:
        with read_snapshot(db) as con:
            return read_route(con)
    except sqlite3.Error as exc:
        raise PauseRouteError("owner_route_unreadable") from exc


def install_route(db, route, *, owner_guard, permit_first_fence=False, require_previous, connection_setup=None):
    """Only the existing singleton under rollout/maintenance authorization."""
    if not owner_guard():
        raise PauseRouteError("owner_not_current")
    with write_transaction(db, timeout=0.15) as con:
        if connection_setup is not None:
            connection_setup(con)
        if schema_version(con) != LEDGER_SCHEMA_VERSION:
            raise PauseRouteError("owner_schema_incompatible")
        previous = read_route(con)
        if previous is None:
            if not permit_first_fence:
                raise PauseRouteError("owner_activation_not_authorized")
            con.execute("""CREATE TABLE hewitt_online_pause (
                singleton INTEGER NOT NULL PRIMARY KEY CHECK(singleton=1),
                protocol INTEGER NOT NULL, epoch TEXT NOT NULL, pid INTEGER NOT NULL,
                process_identity TEXT NOT NULL)""")
            con.execute("""CREATE TRIGGER hewitt_online_pause_fence
                BEFORE UPDATE OF paused ON tasks
                WHEN hewitt_online_pause_authority() IS NOT
                     (SELECT epoch FROM hewitt_online_pause WHERE singleton=1)
                BEGIN SELECT RAISE(ABORT, 'use authenticated pause owner'); END""")
        elif not require_previous(previous):
            raise PauseRouteError("owner_route_already_active")
        if not owner_guard():
            raise PauseRouteError("owner_not_current")
        con.execute("""INSERT INTO hewitt_online_pause VALUES(1,?,?,?,?)
                     ON CONFLICT(singleton) DO UPDATE SET protocol=excluded.protocol,
                     epoch=excluded.epoch,pid=excluded.pid,
                     process_identity=excluded.process_identity""",
                    (route.protocol, route.epoch, route.pid, route.process_identity))


def pause_connection_setup(con, epoch):
    # Registered only on connections owned by the guarded typed writer.
    con.create_function(_FN, 0, lambda: epoch, deterministic=True)
