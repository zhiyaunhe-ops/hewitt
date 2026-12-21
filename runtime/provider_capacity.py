"""One durable execution budget shared by every managed YonCode launch.

Capacity belongs to an executor lifetime, not to business acceptance. An item
may still await review after its finished executor has released capacity.
The item/attempt triggers also cover clients that still use the old Python code.
All helpers taking a connection must run inside the Store write transaction.
"""
import hashlib
import json
import math
import sqlite3
import time
from pathlib import Path
from process_identity import observe_process, identity_exited


# Fixed mode remains available to installations that have not opted in.
MEMORY_FLOOR_MIB = 3072
COMMIT_FLOOR_MIB = 16384
_MEMORY_MIGRATION = 'yoncode-memory-admission-v1'
_MEMORY_SQL = f"""EXISTS (SELECT 1 FROM provider_capacity_migrations
    WHERE version='{_MEMORY_MIGRATION}' AND json_extract(diagnostics,'$.mode')='memory')"""
DEFAULT_LIMIT = 10
MAX_LIMIT = 15
ACTIVE_STATES = ("reserved", "starting", "running", "unknown")


def _value(detail,key):
    return f"CASE WHEN json_valid({detail}) THEN json_extract({detail}, '$.{key}') END"


def _json_kind(detail,key):
    return f"CASE WHEN json_valid({detail}) THEN json_type({detail}, '$.{key}') END"


def _identity_values(row):
    """SQL expressions for sticky execution identity, including legacy detail SID."""
    d=f"{row}.detail"
    raw_pid=_value(d,"process_id")
    raw_sid=_value(d,"provider_session_id")
    raw_identity=_value(d,"process_identity")
    pid=f"CASE WHEN {_json_kind(d,'process_id')}='integer' AND {raw_pid}>0 THEN {raw_pid} END"
    sid=f"CASE WHEN typeof({raw_sid})='text' AND length({raw_sid})>0 THEN {raw_sid} END"
    ident=f"CASE WHEN typeof({raw_identity})='text' AND length({raw_identity})>0 THEN {raw_identity} END"
    col=f"{row}.provider_session_id"
    conflict=(f"CASE WHEN ({raw_pid} IS NOT NULL AND ({pid}) IS NULL)"
              f" OR ({raw_sid} IS NOT NULL AND ({sid}) IS NULL)"
              f" OR ({raw_identity} IS NOT NULL AND ({ident}) IS NULL)"
              f" OR ({col} IS NOT NULL AND ({sid}) IS NOT NULL AND {col} IS NOT ({sid}))"
              " THEN 1 ELSE 0 END")
    invoked=(f"CASE WHEN {_json_kind(d,'provider_invoked')}='true'"
             f" OR {_value(d,'launch_stage')}='invoke_committed'"
             f" OR {_value(d,'status')} IN ('starting','running')"
             f" OR ({pid}) IS NOT NULL OR ({ident}) IS NOT NULL"
             f" OR COALESCE({col},({sid})) IS NOT NULL THEN 1 ELSE 0 END")
    return pid,ident,f"COALESCE({col},({sid}))",invoked,conflict


def _sticky_insert(row, *, select=False):
    pid,ident,sid,invoked,conflict=_identity_values(row)
    values=f"{row}.id,{pid},{ident},{sid},{invoked},{conflict}"
    source=(f"SELECT {values} FROM attempts {row} WHERE lower({row}.provider)='yoncode'"
            if select else f"VALUES({values})")
    return f"""INSERT INTO provider_execution_identity
        (request_id,process_id,process_identity,session_id,invocation_possible,conflict)
        {source} ON CONFLICT(request_id) DO UPDATE SET
        conflict=MAX(provider_execution_identity.conflict,excluded.conflict,
          CASE WHEN (provider_execution_identity.process_id IS NOT NULL AND excluded.process_id IS NOT NULL
                     AND provider_execution_identity.process_id IS NOT excluded.process_id)
                 OR (provider_execution_identity.process_identity IS NOT NULL AND excluded.process_identity IS NOT NULL
                     AND provider_execution_identity.process_identity IS NOT excluded.process_identity)
                 OR (provider_execution_identity.session_id IS NOT NULL AND excluded.session_id IS NOT NULL
                     AND provider_execution_identity.session_id IS NOT excluded.session_id)
               THEN 1 ELSE 0 END),
        process_id=COALESCE(provider_execution_identity.process_id,excluded.process_id),
        process_identity=COALESCE(provider_execution_identity.process_identity,excluded.process_identity),
        session_id=COALESCE(provider_execution_identity.session_id,excluded.session_id),
        invocation_possible=MAX(provider_execution_identity.invocation_possible,excluded.invocation_possible)"""


def _terminal_sql(detail, attempt):
    # Legacy terminal updates with no previously observed execution identity
    # retain their existing compatibility. A no-start receipt never does:
    # it must carry affirmative exact-bound no-invocation evidence.
    identity = ""
    exact = ""
    for key, column, kind in (("request_id","id","text"),("item_id","item_id","text"),
                              ("generation","generation","integer")):
        match=f"({_json_kind(detail,key)}='{kind}' AND {_value(detail,key)} IS {attempt}.{column})"
        identity+=f" AND ({_json_kind(detail,key)} IS NULL OR {match})"
        exact+=f" AND {match}"
    pid,ident,sid=(_value(detail,k) for k in ("process_id","process_identity","provider_session_id"))
    status,code=(_value(detail,k) for k in ("status","returncode"))
    return f"""CASE WHEN json_valid({detail}) THEN (
        EXISTS(SELECT 1 FROM provider_execution_identity e WHERE e.request_id={attempt}.id
          AND e.conflict=0 AND (
          ({status} IN ('finished','failed') AND {_json_kind(detail,'returncode')}='integer'
           AND (({status}='finished' AND {code}=0) OR ({status}='failed' AND {code}<>0))
           AND (e.process_id IS NULL OR ({_json_kind(detail,'process_id')}='integer' AND {pid} IS e.process_id))
           AND (e.process_identity IS NULL OR {ident} IS e.process_identity)
           AND (e.session_id IS NULL OR {sid} IS e.session_id))
          OR ({status}='not_started' AND {_json_kind(detail,'provider_invoked')}='false'
           AND {_value(detail,'launch_stage')}='prelaunch_no_invoke'
           AND {_value(detail,'provider')}='yoncode' {exact}
           AND {pid} IS NULL AND {ident} IS NULL AND {sid} IS NULL AND {code} IS NULL
           AND e.invocation_possible=0 AND e.process_id IS NULL AND e.process_identity IS NULL
           AND e.session_id IS NULL)
        )) {identity}) ELSE 0 END"""


def terminal_detail(detail, *, request_id=None, item_id=None, generation=None):
    """Recognize terminal receipt shape; bound callers must also check sticky identity."""
    if isinstance(detail,str):
        try:
            detail=json.loads(detail)
        except (TypeError,ValueError):
            return False
    if not isinstance(detail,dict):
        return False
    keys=(("request_id",request_id),("item_id",item_id),("generation",generation))
    for key,expected in keys:
        if expected is not None and key in detail:
            if type(detail[key]) is not type(expected) or detail[key]!=expected:
                return False
    status=detail.get("status")
    code=detail.get("returncode")
    if status in ("finished","failed"):
        return type(code) is int and ((status=="finished")== (code==0))
    return (status=="not_started" and detail.get("provider")=="yoncode"
            and detail.get("provider_invoked") is False
            and detail.get("launch_stage")=="prelaunch_no_invoke"
            and all(expected is not None and type(detail.get(key)) is type(expected)
                    and detail.get(key)==expected for key,expected in keys)
            and all(detail.get(key) is None for key in
                    ("process_id","process_identity","provider_session_id","returncode")))


def _sticky_identity(con, row):
    # Also works when inspecting a newly migrated legacy row. The durable table
    # is authoritative even if later callbacks overwrite attempts.detail.
    current=con.execute("SELECT * FROM provider_execution_identity WHERE request_id=?",
                        (row["id"],)).fetchone()
    return dict(current) if current else None


def _identity_matches(sticky, run):
    if not sticky or sticky["conflict"]:
        return False
    for stored,key in (("process_id","process_id"),("process_identity","process_identity"),
                       ("session_id","provider_session_id")):
        expected=sticky[stored]
        if expected is not None and (type(run.get(key)) is not type(expected) or run[key]!=expected):
            return False
    if run.get("status")=="not_started":
        return (not sticky["invocation_possible"] and all(sticky[k] is None for k in
                    ("process_id","process_identity","session_id")))
    return True


_SLOT_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS provider_limits (
    provider TEXT PRIMARY KEY,
    max_active INTEGER NOT NULL CHECK(max_active BETWEEN 1 AND {MAX_LIMIT})
);
INSERT OR IGNORE INTO provider_limits(provider,max_active) VALUES('yoncode',{DEFAULT_LIMIT});
CREATE TABLE IF NOT EXISTS provider_slots (
    provider TEXT NOT NULL,
    item_id TEXT NOT NULL REFERENCES items(id),
    generation INTEGER NOT NULL,
    claim_token TEXT NOT NULL,
    request_id TEXT UNIQUE,
    state TEXT NOT NULL CHECK(state IN ('reserved','starting','running','unknown','released')),
    reserved_at REAL NOT NULL,
    released_at REAL,
    terminal_detail TEXT,
    PRIMARY KEY(provider,item_id,generation)
);
CREATE INDEX IF NOT EXISTS provider_slots_active ON provider_slots(provider,state);
CREATE TABLE IF NOT EXISTS provider_capacity_migrations (
    version TEXT PRIMARY KEY, applied_at REAL NOT NULL, diagnostics TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS provider_execution_identity (
    request_id TEXT PRIMARY KEY REFERENCES attempts(id),
    process_id INTEGER,
    process_identity TEXT,
    session_id TEXT,
    invocation_possible INTEGER NOT NULL DEFAULT 0 CHECK(invocation_possible IN (0,1)),
    conflict INTEGER NOT NULL DEFAULT 0 CHECK(conflict IN (0,1))
);
CREATE TABLE IF NOT EXISTS provider_external_processes (
    identity TEXT PRIMARY KEY,
    pid INTEGER NOT NULL,
    label TEXT NOT NULL,
    registered_at REAL NOT NULL,
    released_at REAL,
    terminal_detail TEXT
);
CREATE TABLE IF NOT EXISTS provider_managed_prelaunch (
    item_id TEXT NOT NULL REFERENCES items(id),
    generation INTEGER NOT NULL,
    claim_token TEXT NOT NULL,
    route TEXT NOT NULL,
    PRIMARY KEY(item_id,generation)
);
CREATE TABLE IF NOT EXISTS provider_internal_steps (
    item_id TEXT NOT NULL REFERENCES items(id),
    generation INTEGER NOT NULL,
    claim_token TEXT NOT NULL,
    parent_item_id TEXT NOT NULL REFERENCES items(id),
    parent_generation INTEGER NOT NULL,
    parent_claim_token TEXT NOT NULL,
    parent_request_id TEXT NOT NULL REFERENCES attempts(id),
    created REAL NOT NULL,
    PRIMARY KEY(item_id,generation)
);
"""


def _external_active_sql():
    # A direct launch recorded under the same exact process identity as a
    # managed request consumes one seat, never two.
    return """SELECT e.* FROM provider_external_processes e
        WHERE e.released_at IS NULL AND NOT EXISTS(
          SELECT 1 FROM provider_slots s JOIN provider_execution_identity a ON a.request_id=s.request_id
          WHERE s.provider='yoncode' AND s.state<>'released'
            AND a.conflict=0 AND a.process_identity=e.identity)"""


def _trigger_statements():
    occupied = ("((SELECT COUNT(*) FROM provider_slots WHERE provider='yoncode' AND state<>'released')"
                + " + (SELECT COUNT(*) FROM (" + _external_active_sql() + ")))")
    limit = "(SELECT max_active FROM provider_limits WHERE provider='yoncode')"
    transition = """NEW.state='running' AND (OLD.state<>'running'
        OR OLD.attempt<>NEW.attempt OR OLD.claim_token IS NOT NEW.claim_token)"""
    internal = """EXISTS(SELECT 1 FROM provider_internal_steps b
        WHERE b.item_id=NEW.id AND b.generation=NEW.attempt AND b.claim_token=NEW.claim_token)"""
    claim = f"""{transition} AND instr(lower(COALESCE(NEW.worker,'')),'yoncode')>0
        AND NOT {internal}"""
    exact_claim = """provider='yoncode' AND item_id=NEW.id AND generation=NEW.attempt
        AND claim_token=NEW.claim_token AND state<>'released'"""
    exact_attempt = """provider='yoncode' AND item_id=NEW.item_id AND generation=NEW.generation
        AND claim_token=NEW.claim_token AND state<>'released'"""
    terminal = _terminal_sql("NEW.detail", "NEW")
    return [
        f"""CREATE TRIGGER IF NOT EXISTS yoncode_internal_step_claim_guard
        BEFORE UPDATE OF state,attempt,worker,claim_token ON items
        WHEN {transition} AND {internal}
        BEGIN
          SELECT CASE WHEN NOT EXISTS(
            SELECT 1 FROM provider_internal_steps b
            JOIN items p ON p.id=b.parent_item_id
            JOIN attempts a ON a.id=b.parent_request_id
            JOIN provider_slots s ON s.request_id=a.id AND s.provider='yoncode'
            WHERE b.item_id=NEW.id AND b.generation=NEW.attempt AND b.claim_token=NEW.claim_token
              AND p.state='running' AND p.attempt=b.parent_generation
              AND p.claim_token=b.parent_claim_token
              AND p.lease_until>(julianday('now')-2440587.5)*86400.0
              AND a.item_id=p.id AND a.generation=p.attempt AND a.claim_token=p.claim_token
              AND a.provider='yoncode' AND a.status='running'
              AND s.item_id=p.id AND s.generation=p.attempt AND s.claim_token=p.claim_token
              AND s.state='running')
            THEN RAISE(ABORT,'Internal plan step requires its live parent executor') END;
        END""",
        """CREATE TRIGGER IF NOT EXISTS yoncode_internal_step_attempt_guard
        BEFORE INSERT ON attempts
        WHEN EXISTS(SELECT 1 FROM provider_internal_steps
          WHERE item_id=NEW.item_id AND generation=NEW.generation)
        BEGIN SELECT RAISE(ABORT,'Internal plan steps cannot start an independent provider attempt'); END""",
        """CREATE TRIGGER IF NOT EXISTS yoncode_internal_step_identity
        BEFORE UPDATE ON provider_internal_steps
        BEGIN SELECT RAISE(ABORT,'Internal plan step execution ownership is immutable'); END""",
        """CREATE TRIGGER IF NOT EXISTS yoncode_internal_step_parent_lease
        AFTER UPDATE OF lease_until ON items
        WHEN OLD.state='running' AND NEW.state='running'
          AND OLD.attempt=NEW.attempt AND OLD.claim_token IS NEW.claim_token
          AND OLD.lease_until>(julianday('now')-2440587.5)*86400.0
          AND NEW.lease_until>(julianday('now')-2440587.5)*86400.0
        BEGIN
          UPDATE items SET lease_until=NEW.lease_until
          WHERE id<>NEW.id AND state='running'
            AND lease_until>(julianday('now')-2440587.5)*86400.0
            AND EXISTS(SELECT 1 FROM provider_internal_steps b
              JOIN attempts a ON a.id=b.parent_request_id
              JOIN provider_slots s ON s.request_id=a.id AND s.provider='yoncode'
              WHERE b.item_id=items.id AND b.generation=items.attempt
                AND b.claim_token=items.claim_token AND b.parent_item_id=NEW.id
                AND b.parent_generation=NEW.attempt AND b.parent_claim_token=NEW.claim_token
                AND a.item_id=NEW.id AND a.generation=NEW.attempt
                AND a.claim_token=NEW.claim_token AND a.provider='yoncode' AND a.status='running'
                AND s.item_id=NEW.id AND s.generation=NEW.attempt
                AND s.claim_token=NEW.claim_token AND s.state='running');
        END""",
        f"""CREATE TRIGGER IF NOT EXISTS yoncode_capacity_claim_guard
        BEFORE UPDATE OF state,attempt,worker,claim_token ON items WHEN {claim}
        BEGIN
          SELECT CASE WHEN NEW.claim_token IS NULL OR NEW.attempt<1
            THEN RAISE(ABORT,'YonCode capacity requires a current generation and claim token') END;
          SELECT CASE WHEN EXISTS(SELECT 1 FROM provider_slots
            WHERE provider='yoncode' AND item_id=NEW.id AND generation=NEW.attempt)
            AND NOT EXISTS(SELECT 1 FROM provider_slots WHERE {exact_claim})
            THEN RAISE(ABORT,'YonCode capacity claim identity changed') END;
          SELECT CASE WHEN NOT EXISTS(SELECT 1 FROM provider_slots WHERE {exact_claim})
            AND NOT {_MEMORY_SQL} AND {occupied}>={limit} THEN RAISE(ABORT,'YonCode capacity is full') END;
        END""",
        f"""CREATE TRIGGER IF NOT EXISTS yoncode_capacity_claim_reserve
        AFTER UPDATE OF state,attempt,worker,claim_token ON items WHEN {claim}
        BEGIN
          INSERT OR IGNORE INTO provider_slots
            (provider,item_id,generation,claim_token,state,reserved_at)
          VALUES('yoncode',NEW.id,NEW.attempt,NEW.claim_token,'reserved',
            (julianday('now')-2440587.5)*86400.0);
        END""",
        f"""CREATE TRIGGER IF NOT EXISTS yoncode_capacity_attempt_guard
        BEFORE INSERT ON attempts WHEN lower(NEW.provider)='yoncode'
        BEGIN
          SELECT CASE WHEN NOT EXISTS(SELECT 1 FROM items WHERE id=NEW.item_id
            AND attempt=NEW.generation AND claim_token=NEW.claim_token AND state='running')
            THEN RAISE(ABORT,'YonCode capacity requires the original current claim') END;
          SELECT CASE WHEN EXISTS(SELECT 1 FROM provider_slots WHERE provider='yoncode'
            AND item_id=NEW.item_id AND generation=NEW.generation
            AND (claim_token<>NEW.claim_token OR state='released'
                 OR (request_id IS NOT NULL AND request_id<>NEW.id)))
            THEN RAISE(ABORT,'YonCode capacity request identity changed') END;
          SELECT CASE WHEN NOT EXISTS(SELECT 1 FROM provider_slots WHERE {exact_attempt})
            AND NOT {_MEMORY_SQL} AND {occupied}>={limit} THEN RAISE(ABORT,'YonCode capacity is full') END;
        END""",
        f"""CREATE TRIGGER IF NOT EXISTS yoncode_capacity_attempt_bind
        AFTER INSERT ON attempts WHEN lower(NEW.provider)='yoncode'
        BEGIN
          {_sticky_insert("NEW")};
          INSERT OR IGNORE INTO provider_slots
            (provider,item_id,generation,claim_token,request_id,state,reserved_at)
          VALUES('yoncode',NEW.item_id,NEW.generation,NEW.claim_token,NEW.id,'starting',NEW.started);
          UPDATE provider_slots SET request_id=NEW.id,state='starting'
            WHERE provider='yoncode' AND item_id=NEW.item_id AND generation=NEW.generation
              AND claim_token=NEW.claim_token AND state<>'released';
        END""",
        f"""CREATE TRIGGER IF NOT EXISTS yoncode_capacity_attempt_observe
        AFTER UPDATE OF detail,status,provider_session_id ON attempts WHEN lower(NEW.provider)='yoncode'
        BEGIN
          {_sticky_insert("OLD")};
          {_sticky_insert("NEW")};
          UPDATE provider_slots SET
            state=CASE WHEN {terminal} THEN 'released'
              WHEN NEW.status<>'running' THEN 'unknown'
              WHEN json_valid(NEW.detail) THEN CASE json_extract(NEW.detail,'$.status')
                WHEN 'running' THEN 'running' WHEN 'unknown' THEN 'unknown' ELSE 'starting' END
              ELSE 'unknown' END,
            released_at=CASE WHEN {terminal} THEN (julianday('now')-2440587.5)*86400.0 ELSE NULL END,
            terminal_detail=CASE WHEN {terminal} THEN NEW.detail ELSE NULL END
          WHERE provider='yoncode' AND item_id=NEW.item_id AND generation=NEW.generation
            AND claim_token=NEW.claim_token AND request_id=NEW.id AND state<>'released';
        END""",
        """CREATE TRIGGER IF NOT EXISTS yoncode_capacity_slot_identity
        BEFORE UPDATE OF provider,item_id,generation,claim_token,request_id,state ON provider_slots
        WHEN OLD.provider<>NEW.provider OR OLD.item_id<>NEW.item_id
          OR OLD.generation<>NEW.generation OR OLD.claim_token<>NEW.claim_token
          OR (OLD.request_id IS NOT NULL AND OLD.request_id IS NOT NEW.request_id)
          OR (OLD.state='released' AND NEW.state<>'released')
        BEGIN SELECT RAISE(ABORT,'YonCode capacity reservation is immutable'); END""",
    ]


def _migrate_limit_ceiling(con):
    """Widen the CHECK constraint without touching limits or executor state."""
    version = 'yoncode-capacity-ceiling-v2'
    if con.execute("SELECT 1 FROM provider_capacity_migrations WHERE version=?", (version,)).fetchone():
        return
    # These two triggers reference provider_limits from other tables. Recreate
    # them in this write transaction; ALTER TABLE validates trigger references.
    con.execute("DROP TRIGGER IF EXISTS yoncode_capacity_claim_guard")
    con.execute("DROP TRIGGER IF EXISTS yoncode_capacity_attempt_guard")
    con.execute(f"""CREATE TABLE provider_limits_v2 (
        provider TEXT PRIMARY KEY,
        max_active INTEGER NOT NULL CHECK(max_active BETWEEN 1 AND {MAX_LIMIT})
    )""")
    con.execute("INSERT INTO provider_limits_v2 SELECT provider, max_active FROM provider_limits")
    con.execute("DROP TABLE provider_limits")
    con.execute("ALTER TABLE provider_limits_v2 RENAME TO provider_limits")
    con.execute("INSERT INTO provider_capacity_migrations VALUES(?,?,?)",
                (version, time.time(), json.dumps({"max_supported": MAX_LIMIT})))


def schema(con):
    """Install and reconcile old recorded executors without touching item state.

Use individual statements: sqlite3.executescript commits an existing transaction,
which would break Store's atomic claim and migration boundaries.
"""
    if not con.in_transaction:
        con.execute("BEGIN IMMEDIATE")
    for statement in _SLOT_SCHEMA.split(";"):
        if statement.strip():
            con.execute(statement)
    _migrate_limit_ceiling(con)
    # Seed sticky identity before importing historical executor reservations.
    # This is idempotent and never drops earlier identity evidence.
    if not con.execute("SELECT 1 FROM provider_capacity_migrations WHERE version='sticky-executor-identity-v1'").fetchone():
        con.execute(_sticky_insert("a",select=True))
    migrated=con.execute("SELECT 1 FROM provider_capacity_migrations WHERE version='yoncode-lifetime-v1'").fetchone()
    if not migrated:
        _migrate_recorded_executors(con)
    # Replace changed admission triggers in the same transaction.
    # Do not infer termination or reclaim any existing capacity reservations.
    if not con.execute("SELECT 1 FROM provider_capacity_migrations WHERE version='internal-plan-steps-v1'").fetchone():
        con.execute("DROP TRIGGER IF EXISTS yoncode_capacity_claim_guard")
        con.execute("DROP TRIGGER IF EXISTS yoncode_capacity_claim_reserve")
        con.execute("INSERT INTO provider_capacity_migrations VALUES('internal-plan-steps-v1',?,?)",
                    (time.time(), '{}'))
    if not con.execute("SELECT 1 FROM provider_capacity_migrations WHERE version='external-process-budget-v1'").fetchone():
        con.execute("DROP TRIGGER IF EXISTS yoncode_capacity_claim_guard")
        con.execute("DROP TRIGGER IF EXISTS yoncode_capacity_attempt_guard")
        con.execute("INSERT INTO provider_capacity_migrations VALUES('external-process-budget-v1',?,?)",
                    (time.time(), '{}'))
    # Seed existing identities before any terminal observer can run. Never
    # recompute away an identity already observed by an earlier callback.
    if not con.execute("SELECT 1 FROM provider_capacity_migrations WHERE version='sticky-executor-identity-v1'").fetchone():
        for name in ("yoncode_capacity_attempt_bind","yoncode_capacity_attempt_observe",
                     "yoncode_capacity_claim_guard","yoncode_capacity_attempt_guard"):
            con.execute("DROP TRIGGER IF EXISTS "+name)
        con.execute("INSERT INTO provider_capacity_migrations VALUES('sticky-executor-identity-v1',?,?)",
                    (time.time(), '{}'))
    for statement in _trigger_statements():
        con.execute(statement)


def internal_parent(con, parent_item_id):
    """Identify the current live YonCode executor, never a worker-name hint."""
    row = con.execute("""SELECT p.id AS item_id,p.attempt AS generation,p.claim_token,
        p.lease_until,a.id AS request_id FROM items p
        JOIN attempts a ON a.item_id=p.id AND a.generation=p.attempt AND a.claim_token=p.claim_token
        JOIN provider_slots s ON s.request_id=a.id AND s.provider='yoncode'
        WHERE p.id=? AND p.state='running' AND p.lease_until>?
          AND a.provider='yoncode' AND a.status='running'
          AND s.item_id=p.id AND s.generation=p.attempt AND s.claim_token=p.claim_token
          AND s.state='running'""", (parent_item_id,time.time())).fetchone()
    if not row:
        raise ValueError('Internal plan step requires its current live parent YonCode executor')
    return dict(row)


def plan_session_parent(con, task_id, session_id):
    """A generic claim can name the provider SID or its DSH request ID."""
    if not con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='dsh_item_plans'").fetchone():
        return None
    matches = con.execute("""SELECT a.item_id,a.id FROM dsh_item_plans p
        JOIN attempts a ON a.item_id=p.item_id AND a.provider='yoncode'
        WHERE p.plan_id=? AND (a.id=? OR a.provider_session_id=?) LIMIT 2""",
        (task_id, session_id, session_id)).fetchall()
    if not matches:
        return None
    if len(matches) != 1:
        raise ValueError("Ambiguous plan execution identity")
    parent = internal_parent(con, matches[0]['item_id'])
    if parent['request_id'] != matches[0]['id']:
        raise ValueError("Stale plan execution identity; use the current parent plan step")
    return parent


def bind_internal_step(con, item, generation, claim_token, parent):
    """Bind one internal claim before its item transition, inside the same tx."""
    if internal_parent(con,parent['item_id']) != parent:
        raise ValueError('Internal plan step parent changed before claiming')
    if not con.execute("SELECT 1 FROM dsh_item_plans WHERE item_id=? AND plan_id=?",
                       (parent['item_id'],item['task_id'])).fetchone():
        raise ValueError('Internal plan step is outside this parent delivery plan')
    con.execute("""INSERT INTO provider_internal_steps VALUES(?,?,?,?,?,?,?,?)""",
                (item['id'],generation,claim_token,parent['item_id'],parent['generation'],
                 parent['claim_token'],parent['request_id'],time.time()))


def require_internal_parent(con, item):
    binding = con.execute("""SELECT * FROM provider_internal_steps
        WHERE item_id=? AND generation=? AND claim_token=?""",
        (item['id'],item['attempt'],item['claim_token'])).fetchone()
    if binding:
        parent = internal_parent(con,binding['parent_item_id'])
        if any(parent[key] != binding['parent_'+key]
               for key in ('generation','claim_token','request_id')):
            raise ValueError('Internal plan step parent execution changed; inspect the original claim')
        return parent
    return None


def internal_lease_limit(con, item, requested_until):
    parent = require_internal_parent(con,item)
    return min(requested_until,parent['lease_until']) if parent else requested_until


def _migrate_recorded_executors(con):
    # Historical business ledgers are not a process inventory. Count only
    # unresolved current executions; list archived ambiguities separately.
    # After migration, all newly admitted unknown lifetimes remain held even
    # if their business item becomes completed or changes generation.
    historical=[]
    imported=0
    rows=con.execute("""SELECT a.*,i.state AS item_state,i.attempt AS current_generation
        FROM attempts a JOIN items i ON i.id=a.item_id
        WHERE lower(a.provider)='yoncode' ORDER BY a.started""").fetchall()
    for row in rows:
        detail = row["detail"]
        terminal = terminal_detail(detail,request_id=row["id"],item_id=row["item_id"],generation=row["generation"])
        if terminal:
            terminal = _identity_matches(_sticky_identity(con,row),json.loads(detail))
        relevant=(row["generation"]==row["current_generation"]
                  and row["item_state"] in ("running","needs_verification")
                  and row["status"] in ("running","unknown"))
        if not relevant:
            if not terminal:
                historical.append({"item_id":row["item_id"],"generation":row["generation"],
                                   "request_id":row["id"],"item_state":row["item_state"],
                                   "attempt_status":row["status"]})
            continue
        try:
            mode = json.loads(detail).get("status")
        except (TypeError, ValueError, AttributeError):
            mode = None
        state = ("released" if terminal else
                 "running" if row["status"] == "running" and mode == "running" else
                 "starting" if row["status"] == "running" else "unknown")
        con.execute("""INSERT OR IGNORE INTO provider_slots
            (provider,item_id,generation,claim_token,request_id,state,reserved_at,released_at,terminal_detail)
            VALUES('yoncode',?,?,?,?,?,?,?,?)""",
            (row["item_id"],row["generation"],row["claim_token"],row["id"],state,row["started"],
             row["finished"] or time.time() if terminal else None,detail if terminal else None))
        imported+=not terminal
    for row in con.execute("""SELECT * FROM items WHERE state='running'
        AND instr(lower(COALESCE(worker,'')),'yoncode')>0 AND claim_token IS NOT NULL""").fetchall():
        con.execute("""INSERT OR IGNORE INTO provider_slots
            (provider,item_id,generation,claim_token,state,reserved_at)
            VALUES('yoncode',?,?,?,'reserved',?)""",
            (row["id"],row["attempt"],row["claim_token"],time.time()))
    con.execute("INSERT INTO provider_capacity_migrations VALUES('yoncode-lifetime-v1',?,?)",
                (time.time(),json.dumps({"imported_current_unresolved":imported,
                    "historical_unconfirmed_count":len(historical),"historical_unconfirmed":historical},sort_keys=True)))


def memory_mode(con):
    """Only an explicit operator migration changes the effective policy."""
    return bool(con.execute("SELECT " + _MEMORY_SQL).fetchone()[0])


def set_policy(con, mode, expected_limit):
    """Activate/revert under the dispatcher maintenance lock and Store.tx().

    Preserve the legacy integer for rollback, and do not touch any slot, task,
    attempt, identity or lease. Refuse to replace an unfamiliar claim fence.
    """
    if not con.in_transaction or mode not in ('memory', 'fixed'):
        raise ValueError("Policy change requires a write transaction and an explicit mode")
    stored = con.execute("SELECT max_active FROM provider_limits WHERE provider='yoncode'").fetchone()
    if type(expected_limit) is not int or not stored or stored[0] != expected_limit:
        raise ValueError("Stored YonCode limit changed; check the bound ledger")
    for name in ("yoncode_capacity_claim_guard", "yoncode_capacity_attempt_guard"):
        statement = next(sql for sql in _trigger_statements() if "EXISTS " + name in sql)
        installed = con.execute("SELECT sql FROM sqlite_master WHERE type='trigger' AND name=?", (name,)).fetchone()
        current = " ".join(statement.replace("IF NOT EXISTS ", "", 1).split())
        previous = " ".join(statement.replace("IF NOT EXISTS ", "", 1)
                            .replace("NOT " + _MEMORY_SQL + " AND ", "").split())
        actual = " ".join(installed[0].split()) if installed else ""
        if actual == previous:
            con.execute("DROP TRIGGER " + name)
            con.execute(statement)
        elif actual != current:
            raise ValueError("Cannot migrate unrecognized provider guard: " + name)
    if memory_mode(con) != (mode == "memory"):
        state = json.dumps({"mode": mode, "legacy_limit": stored[0], "floor_mib": MEMORY_FLOOR_MIB})
        con.execute("""INSERT INTO provider_capacity_migrations VALUES(?,?,?)
                    ON CONFLICT(version) DO UPDATE SET applied_at=excluded.applied_at,
                      diagnostics=excluded.diagnostics""", (_MEMORY_MIGRATION, time.time(), state))
    return status(con)


def memory_admission(observation=None):
    """Physical memory is a dispatch signal, not proof of OS or provider capacity."""
    if observation is None:
        from scheduler_pool import _memory_observation, probe_memory
        observation = _memory_observation(probe_memory)
    available = observation.get("available_mb")
    if type(available) not in (int, float) or not math.isfinite(available) or available < 0:
        return None, "memory_unavailable"
    if available < MEMORY_FLOOR_MIB:
        return available, "low_physical_memory"
    if "commit_free_mb" in observation or observation.get("source") == "win32_GlobalMemoryStatusEx":
        free = observation.get("commit_free_mb")
        if type(free) not in (int, float) or not math.isfinite(free):
            return available, "commit_unavailable"
        if free < COMMIT_FLOOR_MIB:
            return available, "low_commit_memory"
    return available, None


def capacity_text(capacity):
    if capacity.get("mode") == "memory":
        avail = capacity.get("available_mib")
        value = "unknown" if avail is None else f"{avail:g}"
        free = capacity.get("commit_free_mib")
        commit = f"; commit free {free:g} MiB, minimum {COMMIT_FLOOR_MIB} MiB" if type(free) in (float, int) else ""
        return (f"{capacity['occupied']} tracked; memory {value} MiB, minimum "
                f"{MEMORY_FLOOR_MIB} MiB{commit}; no fixed slot cap")
    return f"{capacity['occupied']}/{capacity['limit']}"


def waiting_reason(capacity):
    info = {"code": "provider_capacity", "next_owner": "yoncode_dispatcher"}
    if capacity.get("mode") == "memory":
        if capacity.get("reason") in ("low_commit_memory", "commit_unavailable"):
            return dict(info, resource="commit_memory", minimum_mib=COMMIT_FLOOR_MIB,
                        message=f"Waiting for Windows commit headroom ({capacity_text(capacity)}).")
        return dict(info, resource="physical_memory", minimum_mib=MEMORY_FLOOR_MIB,
                    message=f"YonCode awaiting a fresh physical-memory check ({capacity_text(capacity)}).")
    return dict(info, message=f"YonCode execution slots are occupied ({capacity_text(capacity)}); retry when an executor exits.")


def status(con, provider="yoncode", *, memory=None):
    if provider != "yoncode":
        raise ValueError("Only the YonCode execution pool is managed here")
    maximum = con.execute("SELECT max_active FROM provider_limits WHERE provider=?",(provider,)).fetchone()[0]
    counts = {state: 0 for state in ACTIVE_STATES}
    for row in con.execute("""SELECT state,COUNT(*) AS count FROM provider_slots
        WHERE provider=? AND state<>'released' GROUP BY state""",(provider,)):
        counts[row["state"]] = row["count"]
    managed = sum(counts.values())
    external = [dict(row) for row in con.execute(_external_active_sql() + " ORDER BY registered_at")]
    occupied = managed + len(external)
    holders=[dict(row) for row in con.execute("""SELECT item_id,generation,request_id,state,reserved_at
        FROM provider_slots WHERE provider=? AND state<>'released'
        ORDER BY reserved_at,item_id,generation""",(provider,))]
    migration=con.execute("SELECT diagnostics FROM provider_capacity_migrations WHERE version='yoncode-lifetime-v1'").fetchone()
    diagnostics=json.loads(migration["diagnostics"]) if migration else {}
    dynamic = memory_mode(con)
    if dynamic:
        if memory is None:
            from scheduler_pool import _memory_observation, probe_memory
            memory = _memory_observation(probe_memory)
        available_mib, reason = memory_admission(memory)
        # Null means no numeric bound, not a fabricated number of free seats.
        available = 0 if reason else None
    else:
        available_mib = None
        reason = "capacity_full" if occupied >= maximum else None
        available = max(0, maximum - occupied)
    return {"provider":provider,"limit":None if dynamic else maximum,"occupied":occupied,
            "mode":"memory" if dynamic else "fixed", "legacy_limit":maximum,
            "min_available_mib":MEMORY_FLOOR_MIB if dynamic else None,
            "commit_free_mib":memory.get("commit_free_mb") if dynamic else None,
            "min_commit_free_mib":COMMIT_FLOOR_MIB if dynamic and "commit_free_mb" in memory else None,
            "available_mib":available_mib, "can_start":reason is None,
            "managed_occupied":managed,"external_occupied":len(external),
            "external_holders":external,
            "available":available,"states":counts,
            "holders":holders,"historical_unconfirmed_count":diagnostics.get("historical_unconfirmed_count",0),
            "reason":reason}


def can_reserve(con, item_id=None, generation=None, claim_token=None, provider="yoncode"):
    if item_id is not None and generation is not None:
        row = con.execute("""SELECT claim_token,state FROM provider_slots
            WHERE provider=? AND item_id=? AND generation=?""",(provider,item_id,generation)).fetchone()
        if row:
            return row["state"] != "released" and (claim_token is None or row["claim_token"] == claim_token)
    return status(con,provider)["can_start"]


def reserve(con, item_id, generation, claim_token, provider="yoncode"):
    if type(generation) is not int or generation<1 or not isinstance(claim_token,str) or not claim_token:
        raise ValueError("Capacity reservation requires a positive generation and claim token")
    if not can_reserve(con,item_id,generation,claim_token,provider):
        return False
    con.execute("""INSERT OR IGNORE INTO provider_slots
        (provider,item_id,generation,claim_token,state,reserved_at) VALUES(?,?,?,?,'reserved',?)""",
        (provider,item_id,generation,claim_token,time.time()))
    return True


def mark_managed_prelaunch(con, claim, route):
    """The owning DSH route records its register-before-launch contract atomically."""
    if route not in ("normal", "one_shot", "recovery"):
        raise ValueError("Unknown managed prelaunch route")
    item_id, generation, token = claim["id"], claim["attempt"], claim["claim_token"]
    slot = con.execute("""SELECT 1 FROM provider_slots WHERE provider='yoncode'
        AND item_id=? AND generation=? AND claim_token=?
        AND state='reserved' AND request_id IS NULL""", (item_id,generation,token)).fetchone()
    if not slot:
        raise ValueError("Managed claim lacks its exact unstarted capacity reservation")
    con.execute("""INSERT INTO provider_managed_prelaunch(item_id,generation,claim_token,route)
        VALUES(?,?,?,?)""", (item_id,generation,token,route))


def _prelaunch_failure_marker(store, slot):
    """Recognize the historical DSH local no-invoke artifact, not a missing log."""
    # All production item IDs are UUIDs; reject path/glob metacharacters.
    item_id = slot["item_id"]
    if not item_id or any(ch not in "0123456789abcdef-" for ch in item_id.lower()):
        return None
    directory = Path(store.db).resolve().parent / "dsh-preattempt-failures"
    for path in sorted(directory.glob(f"{item_id}-g{slot['generation']}-*.json")):
        try:
            receipt = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, UnicodeError):
            continue
        if (isinstance(receipt,dict) and receipt.get("item_id")==item_id
                and type(receipt.get("generation")) is int
                and receipt["generation"]==slot["generation"]
                and receipt.get("provider_invoked") is False
                and receipt.get("stage") in ("instructions_context","attempt_start")
                and receipt.get("attempt_recording")=="not_confirmed"
                and receipt.get("reservation_release")=="unconfirmed"
                and isinstance(receipt.get("cleanup_error"),dict)
                and receipt["cleanup_error"].get("operation")=="cancel_unstarted"
                and type(receipt.get("observed_at")) in (int,float)
                and math.isfinite(receipt["observed_at"])
                and receipt["observed_at"]>=slot["reserved_at"]):
            return str(path)
    return None


def reconcile_unbound(store, limit):
    """Settle abandoned register-before-launch claims; never guess from age alone."""
    with store.read_snapshot() as con:
        slots = [dict(row) for row in con.execute("""SELECT s.*,
            i.state='running' AND i.attempt=s.generation AND i.claim_token=s.claim_token AS _currently_owned,
            i.id IS NOT NULL AS _owner_present,
            p.route IS NOT NULL AS _known_provenance,
            EXISTS (SELECT 1 FROM attempts a WHERE a.item_id=s.item_id
                    AND (a.generation=s.generation OR a.claim_token=s.claim_token)) AS _has_attempt
            FROM provider_slots s LEFT JOIN items i ON i.id=s.item_id
            LEFT JOIN provider_managed_prelaunch p ON p.item_id=s.item_id AND p.generation=s.generation
                AND p.claim_token=s.claim_token
            WHERE s.provider='yoncode' AND s.state='reserved' AND s.request_id IS NULL
            ORDER BY s.reserved_at LIMIT ?""", (limit,))]
    results=[]
    for slot in slots:
        item, gen, token = slot["item_id"], slot["generation"], slot["claim_token"]
        result = {"item_id":item,"generation":gen,"request_id":None,"released":False}
        owner_present = slot.pop('_owner_present')
        known_provenance = slot.pop('_known_provenance')
        has_attempt = slot.pop('_has_attempt')
        # No release can be justified for a currently owned claim. If it
        # exits just after this snapshot, the next owner tick may inspect it.
        if slot.pop('_currently_owned'):
            results.append({**result,'reason':'current_claim_still_owned'})
            continue
        if not owner_present:
            results.append({**result,'reason':'reservation_or_owner_changed'})
            continue
        marker = _prelaunch_failure_marker(store, slot)
        from process_identity import host_boot_time
        boot = host_boot_time()
        with store.read_snapshot() as con:
            owner_snap = con.execute("SELECT state, attempt FROM items WHERE id=?", (item,)).fetchone()
        superseded_or_terminal = bool(
            owner_snap and not has_attempt and (
                owner_snap["state"] in ("completed", "superseded")
                or owner_snap["attempt"] > gen
                or (boot is not None and slot["reserved_at"] < boot - 5)
            )
        )
        if not known_provenance and not marker and not superseded_or_terminal:
            # No candidate for release. Use the observation only for this tick;
            # a subsequently registered provenance or new exact file witness is
            # inspected by the next tick, never cached as a permanent absence.
            reason = 'attempt_exists_or_ambiguous' if has_attempt else 'historical_prelaunch_provenance_missing'
            results.append({**result,'reason':reason})
            continue
        with store.tx() as con:
            latest = con.execute("""SELECT * FROM provider_slots WHERE provider='yoncode'
                AND item_id=? AND generation=?""", (item,gen)).fetchone()
            owner = con.execute("SELECT * FROM items WHERE id=?", (item,)).fetchone()
            provenance = con.execute("""SELECT route FROM provider_managed_prelaunch
                WHERE item_id=? AND generation=? AND claim_token=?""", (item,gen,token)).fetchone()
            # The old client must not be able to race a late attempt registration.
            # The transaction and the existing attempt guard fence the exact claim.
            if not latest or dict(latest)!=slot or not owner:
                result["reason"]="reservation_or_owner_changed"
            elif owner["state"]=="running" and owner["attempt"]==gen and owner["claim_token"]==token:
                result["reason"]="current_claim_still_owned"
            elif con.execute("""SELECT 1 FROM attempts WHERE item_id=?
                AND (generation=? OR claim_token=?)""", (item,gen,token)).fetchone():
                result["reason"]="attempt_exists_or_ambiguous"
            elif not provenance and not marker and not (
                owner["state"] in ("completed", "superseded")
                or owner["attempt"] > gen
                or (boot is not None and slot["reserved_at"] < boot - 5)
            ):
                result["reason"]="historical_prelaunch_provenance_missing"
            else:
                reason = ("managed_register_before_launch:" + provenance["route"] if provenance
                          else "exact_dsh_preattempt_failure:" + marker if marker
                          else "item_terminal_unbound" if owner["state"] in ("completed", "superseded")
                          else "superseded_generation_unbound" if owner["attempt"] > gen
                          else "pre_boot_unbound")
                result["released"] = cancel_unstarted(con,item,gen,token,reason)
                result["reason"] = reason if result["released"] else "reservation_changed"
                if result["released"]:
                    store.event(con,owner["task_id"],item,"unstarted_capacity_released",
                                {"generation":gen,"reason":reason,"source":"capacity_reconcile"})
        results.append(result)
    return results


def reconcile_inherited(store, limit):
    """Discover old executor-free logical children, then apply PR39's exact proof."""
    with store.read_snapshot() as con:
        if not con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='dsh_item_plans'").fetchone():
            return []
        candidates = [dict(row) for row in con.execute("""SELECT DISTINCT
            child.id AS item_id,child.attempt AS generation,'logical-step:'||m.task_id||':'||m.logical_key AS resource,a.id AS parent_request_id
            FROM provider_slots s JOIN items child ON child.id=s.item_id
            JOIN plan_members m ON m.item_id=child.id AND m.task_id=child.task_id
            JOIN dsh_item_plans p ON p.plan_id=m.task_id
            JOIN attempts a ON a.item_id=p.item_id AND a.provider_session_id=child.session_id
            JOIN provider_slots ps ON ps.request_id=a.id AND ps.state='released'
            WHERE s.provider='yoncode' AND s.state='reserved' AND s.request_id IS NULL
              AND child.state='completed' AND child.attempt=s.generation
              AND a.provider='yoncode' AND child.session_id IS NOT NULL
            ORDER BY child.id,a.id LIMIT ?""", (limit,))]
    results=[]
    for row in candidates:
        child = {"id":row["item_id"],"generation":row["generation"],"logical_resource":row["resource"]}
        try:
            result = store.release_completed_inherited_capacity(parent_request_id=row["parent_request_id"],
                children=[child],actor="capacity_reconcile",reason="Exact terminal parent and completed internal step")
        except (OSError,ValueError,TypeError,AttributeError) as error:
            results.append({**row,"released":False,"reason":"inherited_evidence_unreadable",
                            "error":type(error).__name__})
            continue
        results.append({**row,"released":bool(result["released"]),"reason":result["reason"]})
    return results


def cancel_unstarted(con, item_id, generation, claim_token, reason):
    """Free only a proved pre-launch failure; never infer this from lease expiry."""
    if not isinstance(reason,str) or not reason.strip():
        raise ValueError("A recorded pre-launch failure reason is required")
    result=con.execute("""UPDATE provider_slots SET state='released',released_at=?,terminal_detail=?
        WHERE provider='yoncode' AND item_id=? AND generation=? AND claim_token=?
        AND state='reserved' AND request_id IS NULL
        AND NOT EXISTS(SELECT 1 FROM attempts WHERE lower(provider)='yoncode' AND item_id=? AND generation=?)""",
        (time.time(),json.dumps({"status":"not_started","process_id":None,"reason":reason},sort_keys=True),
         item_id,generation,claim_token,item_id,generation))
    return result.rowcount==1


def register_external(store,pid,label):
    """Local operator registration of a real SDK/CLI executor, not a task placeholder."""
    if not isinstance(label,str) or not label.strip():
        raise ValueError("External process requires an execution label")
    seen = observe_process(pid)
    identity = seen.get("identity")
    if seen.get("state")!="live" or not identity:
        raise ValueError("External process identity is not confirmed live")
    with store.tx() as con:
        current=observe_process(pid)
        if current.get("state")!="live" or current.get("identity")!=identity:
            raise ValueError("External process changed before registration")
        prior=con.execute("SELECT * FROM provider_external_processes WHERE identity=?",(identity,)).fetchone()
        if prior and prior["released_at"] is not None:
            raise ValueError("A terminal process identity cannot be registered again")
        con.execute("""INSERT OR IGNORE INTO provider_external_processes(identity,pid,label,registered_at)
            VALUES(?,?,?,?)""",(identity,pid,label.strip(),time.time()))
        return {"identity":identity,"pid":pid,"capacity":status(con)}


def reconcile_external(store):
    with store.read_snapshot() as con:
        rows=[dict(row) for row in con.execute("""SELECT * FROM provider_external_processes
            WHERE released_at IS NULL ORDER BY registered_at""")]
    results=[]
    for row in rows:
        seen=observe_process(row["pid"])
        ended=identity_exited(row["identity"],row["pid"],seen)
        released=False
        if ended:
            with store.tx() as con:
                released=con.execute("""UPDATE provider_external_processes SET released_at=?,terminal_detail=?
                    WHERE identity=? AND pid=? AND released_at IS NULL""",
                    (time.time(),json.dumps({"status":"local_process_exited","observation":seen},sort_keys=True),
                     row["identity"],row["pid"])).rowcount==1
        results.append({"identity":row["identity"],"pid":row["pid"],"released":released,
                        "observed_state":seen.get("state"),"reason":None if released else "not_proven_exited"})
    return results


def set_limit(con, limit):
    """Set the YonCode pool budget, including explicitly registered external executors."""
    if memory_mode(con):
        raise ValueError("YonCode uses memory admission; explicitly restore fixed mode first")
    if type(limit) is not int or not 1<=limit<=MAX_LIMIT:
        raise ValueError(f"YonCode max_active must be an integer between 1 and {MAX_LIMIT}")
    con.execute("UPDATE provider_limits SET max_active=? WHERE provider='yoncode'",(limit,))
    return status(con)


def _sha256_json(value):
    raw=json.dumps(value,sort_keys=True,ensure_ascii=False,allow_nan=False,
                   separators=(",",":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def sessionless_terminal_evidence(store, con, attempt, run, *, released=False):
    """Prove a spawned YonCode run ended without a native session or business effect.

    This is deliberately narrower than reconcile_attempt. It is only for an exact
    attempt whose launch was committed, whose local process has exited, and whose
    only trace is an adapter failure with zero tool calls. The returned proof is
    re-derived before the slot write, so stale or substituted evidence is rejected.
    """
    attempt=dict(attempt)
    if (attempt.get("provider")!="yoncode" or attempt.get("status")!="unknown"
            or attempt.get("provider_session_id") is not None):
        return None
    if (not isinstance(run,dict) or run.get("provider_session_id", False) is not None
            or run.get("status") != "finished" or run.get("returncode") != 0
            or run.get("recovery_purpose") != "verify"):
        return None
    if (run.get("request_id")!=attempt["id"] or run.get("item_id")!=attempt["item_id"]
            or run.get("provider")!="yoncode" or type(run.get("generation")) is not int
            or run["generation"]!=attempt["generation"]
            or run.get("provider_invoked") is not True
            or run.get("launch_stage")!="invoke_committed"
            or not terminal_detail(run,request_id=attempt["id"],item_id=attempt["item_id"],
                                   generation=attempt["generation"])):
        return None
    started=attempt.get("started")
    finished=attempt.get("finished")
    native=run.get("native_spawned_at")
    run_finished=run.get("finished_at")
    observed=run.get("observed_at")
    if (not isinstance(started,(int,float)) or isinstance(started,bool) or not math.isfinite(started)
            or not isinstance(finished,(int,float)) or isinstance(finished,bool) or not math.isfinite(finished)
            or not isinstance(native,(int,float)) or isinstance(native,bool) or not math.isfinite(native)
            or not isinstance(run_finished,(int,float)) or isinstance(run_finished,bool) or not math.isfinite(run_finished)
            or run.get("started_at")!=started or not started<=native<=run_finished<=finished
            or (observed is not None and observed!=run_finished)):
        return None
    scope=run.get("terminal_receipt_scope")
    if not isinstance(scope,list) or not scope or len(set(map(str,scope)))!=len(scope):
        return None
    pid=run.get("process_id")
    identity=run.get("process_identity")
    if type(pid) is not int or pid<1 or not isinstance(identity,str) or not identity:
        return None
    try:
        detail=json.loads(attempt["detail"])
    except (TypeError,ValueError):
        return None
    if (not isinstance(detail,dict)
            or detail.get("request_id")!=attempt["id"] or detail.get("item_id")!=attempt["item_id"]
            or type(detail.get("generation")) is not int
            or detail["generation"]!=attempt["generation"]
            or detail.get("provider")!="yoncode" or detail.get("provider_invoked") is not True
            or detail.get("launch_stage")!="invoke_committed"
            or detail.get("provider_session_id") is not None
            or detail.get("process_id") is not None or detail.get("process_identity") is not None
            or detail.get("started_at")!=started or detail.get("terminal_receipt_scope")!=scope):
        return None
    sticky=_sticky_identity(con,attempt)
    if (not sticky or sticky.get("conflict") or not sticky.get("invocation_possible")
            or any(sticky.get(key) is not None
                   for key in ("process_id","process_identity","session_id"))):
        return None
    item=con.execute("SELECT * FROM items WHERE id=?",(attempt["item_id"],)).fetchone()
    if not item or item["task_id"]!=attempt["task_id"] or scope != [item["key"]]:
        return None
    # DSH rechecks the previous generation after claiming the verification.
    pending = (item["state"] == "needs_verification" and item["claim_token"] is None
               and item["attempt"] == attempt["generation"])
    launching = (released and item["state"] == "running" and item["claim_token"]
                 and item["attempt"] == attempt["generation"] + 1)
    if not (pending or launching):
        return None
    slot=con.execute("""SELECT * FROM provider_slots
        WHERE provider='yoncode' AND item_id=? AND generation=? AND request_id=?""",
        (attempt["item_id"],attempt["generation"],attempt["id"])).fetchone()
    if (not slot or slot["state"] != ("released" if released else "unknown")
            or slot["claim_token"]!=attempt["claim_token"]
            or (slot["released_at"] is not None) != released):
        return None
    evidence=con.execute("""SELECT * FROM attempt_evidence
        WHERE task_id=? AND item_id=? AND attempt=? ORDER BY created""",
        (attempt["task_id"],attempt["item_id"],attempt["generation"])).fetchall()
    if len(evidence)!=1:
        return None
    evidence=dict(evidence[0])
    if (evidence.get("adapter")!="yoncode" or evidence.get("session_id") is not None
            or evidence.get("trace_status")!="captured" or evidence.get("tool_call_count")!=0
            or type(evidence.get("error_count")) is not int or evidence["error_count"]<1
            or not isinstance(evidence.get("trace_path"),str) or not evidence["trace_path"]):
        return None
    try:
        refs=json.loads(evidence.get("artifact_refs") or "[]")
        summary=json.loads(evidence.get("summary") or "{}")
    except (TypeError,ValueError):
        return None
    if not isinstance(refs,list) or refs or not isinstance(summary,dict):
        return None
    if (summary.get("trace_status")!="captured" or summary.get("gap_note") is not None
            or summary.get("dropped_events")!=0 or summary.get("stop_reason") is not None):
        return None
    try:
        base=(Path(store.db).parent/"attempt-evidence"/attempt["item_id"]).resolve(strict=True)
        trace=Path(evidence["trace_path"]).resolve(strict=True)
    except (OSError,RuntimeError):
        return None
    if (trace.parent!=base or trace.suffix!=".jsonl"
            or not trace.name.startswith(f"attempt-{attempt['generation']:03d}-")):
        return None
    try:
        raw=trace.read_bytes()
    except OSError:
        return None
    if not raw or len(raw)>256*1024:
        return None
    try:
        lines=[line for line in raw.decode("utf-8").splitlines() if line.strip()]
    except UnicodeDecodeError:
        return None
    if not lines or len(lines)>300:
        return None
    events=[]
    adapter_errors=0
    for line in lines:
        try:
            event=json.loads(line)
        except ValueError:
            return None
        if not isinstance(event,dict) or event.get("kind") not in ("error","adapter_error"):
            return None
        at=event.get("at")
        if (not isinstance(at,(int,float)) or isinstance(at,bool) or not math.isfinite(at)
                or not started<=at<=finished):
            return None
        if not isinstance(event.get("error"),str) or not event["error"].strip():
            return None
        if event["kind"]=="adapter_error":
            adapter_errors+=1
        events.append(event)
    if (adapter_errors != 1 or len(events) != 1 or summary.get("event_count") != 1
            or evidence["error_count"] != 1
            or events[0]["error"] != "Typed ordinary ledger acknowledgement pending: normal_attempt_event"):
        return None
    try:
        artifact_dir=Path(detail.get("artifact_dir") or "").resolve(strict=True)
    except (OSError,RuntimeError):
        return None
    if not artifact_dir.is_dir():
        return None
    try:
        disk_run=json.loads((artifact_dir/"run.json").read_text(encoding="utf-8"))
    except (OSError,ValueError):
        return None
    if disk_run!=run:
        return None
    for name in ("result.json", "returned-receipt.json"):
        try:
            (artifact_dir/name).lstat()
        except FileNotFoundError:
            continue
        except OSError:
            return None
        return None
    seen=observe_process(pid)
    if not identity_exited(identity,pid,seen):
        return None
    proof = {"schema":"yoncode-sessionless-terminal-v1",
            "request_id":attempt["id"],"item_id":attempt["item_id"],
            "generation":attempt["generation"],"attempt_evidence_id":evidence["id"],
            "trace_path":str(trace),"trace_sha256":hashlib.sha256(raw).hexdigest(),
            "event_count":len(events),"tool_call_count":0,
            "error_count":evidence["error_count"],"artifact_refs_count":0,
            "run_sha256":_sha256_json(run),"process_id":pid,"process_identity":identity,
            "process_observation":seen,"attempt_started":started,
            "native_spawned_at":native,"finished_at":run_finished}
    if released:
        terminal = json.loads(slot["terminal_detail"] or "{}")
        if terminal.get("status") != "sessionless_terminal_artifact" or terminal.get("proof") != proof:
            return None
    return proof


def reconcile_sessionless_attempt(con, store, request_id, run, expected_proof):
    """Release only the exact slot proven by a sessionless terminal witness."""
    row=con.execute("SELECT * FROM attempts WHERE id=?",(request_id,)).fetchone()
    if not row or row["status"]!="unknown" or row["provider_session_id"] is not None:
        return False
    proof=sessionless_terminal_evidence(store,con,row,run)
    if proof is None or proof!=expected_proof:
        return False
    terminal={"status":"sessionless_terminal_artifact","proof":proof,
              "run":{key:run.get(key) for key in
                     ("request_id","item_id","generation","provider","status","returncode",
                      "provider_invoked","launch_stage","process_id","process_identity",
                      "provider_session_id","started_at","native_spawned_at","finished_at",
                      "terminal_receipt_scope")}}
    changed=con.execute("""UPDATE provider_slots SET state='released',released_at=?,terminal_detail=?
        WHERE provider='yoncode' AND item_id=? AND generation=? AND claim_token=?
          AND request_id=? AND state='unknown'""",
        (time.time(),json.dumps(terminal,sort_keys=True,allow_nan=False),row["item_id"],
         row["generation"],row["claim_token"],row["id"]))
    return changed.rowcount==1


def reconcile_attempt(con, request_id, run):
    """Credit a previously inspected exact terminal run for its own slot only.

The caller reads the recorded artifact through the existing recovery inspector.
This function rechecks the durable request identities under the write lock. It
does not alter the attempt, item, lease, business evidence, or resource locks.
"""
    row=con.execute("SELECT * FROM attempts WHERE id=?",(request_id,)).fetchone()
    if not row or row["provider"].lower()!="yoncode" or not isinstance(run,dict):
        return False
    if (run.get("request_id")!=row["id"] or run.get("item_id")!=row["item_id"]
            or run.get("provider")!="yoncode" or type(run.get("generation")) is not int
            or run["generation"]!=row["generation"]
            or not terminal_detail(run,request_id=row["id"],item_id=row["item_id"],generation=row["generation"])):
        return False
    if not _identity_matches(_sticky_identity(con,row),run):
        return False
    if row["provider_session_id"] is not None and run.get("provider_session_id")!=row["provider_session_id"]:
        return False
    try:
        detail=json.loads(row["detail"])
    except (TypeError,ValueError):
        return False
    if not isinstance(detail,dict):
        return False
    if run["status"] in ("finished","failed"):
        if (type(run.get("process_id")) is not int or run["process_id"]<1
                or not isinstance(run.get("provider_session_id"),str) or not run["provider_session_id"]
                or (run["status"]=="finished") != (run["returncode"]==0)):
            return False
        if detail.get("process_id") is not None and detail["process_id"]!=run["process_id"]:
            return False
    changed=con.execute("""UPDATE provider_slots SET state='released',released_at=?,terminal_detail=?
        WHERE provider='yoncode' AND item_id=? AND generation=? AND claim_token=?
          AND request_id=? AND state<>'released'""",
        (time.time(),json.dumps(run,sort_keys=True),row["item_id"],row["generation"],row["claim_token"],row["id"]))
    return changed.rowcount==1


def reconcile_local_exit(con, attempt, run, seen):
    """Reclaim only the local executor's capacity; never invent an exit code or business receipt."""
    try:
        detail=json.loads(attempt["detail"])
    except (ValueError,TypeError):
        return False
    if not isinstance(detail,dict) or not isinstance(run,dict):
        return False
    sticky=_sticky_identity(con,attempt)
    if not _identity_matches(sticky,run):
        return False
    pid=sticky["process_id"]
    identity=sticky["process_identity"]
    # Require two independent persisted locations to bind the host process to
    # this exact provider attempt. Older PID-only entries remain diagnostic.
    if (not identity or type(pid) is not int or run.get("process_id")!=pid
            or run.get("process_identity")!=identity or not sticky["session_id"]
            or run.get("provider_session_id")!=sticky["session_id"]
            or run.get("request_id")!=attempt["id"] or run.get("item_id")!=attempt["item_id"]
            or run.get("provider")!="yoncode" or type(run.get("generation")) is not int
            or run["generation"]!=attempt["generation"]
            or not identity_exited(identity,pid,seen)):
        return False
    # Do not settle an execution while the exact live business claim remains
    # active; allow the local owner to finish its normal cleanup first.
    owner=con.execute("SELECT state,attempt,claim_token FROM items WHERE id=?",(attempt["item_id"],)).fetchone()
    if owner and (owner["state"],owner["attempt"],owner["claim_token"])==("running",attempt["generation"],attempt["claim_token"]):
        return False
    proof={"status":"local_process_exited","request_id":attempt["id"],
           "item_id":attempt["item_id"],"generation":attempt["generation"],
           "provider_session_id":sticky["session_id"],"process_id":pid,
           "process_identity":identity,"observation":seen}
    return con.execute("""UPDATE provider_slots SET state='released',released_at=?,terminal_detail=?
        WHERE provider='yoncode' AND item_id=? AND generation=? AND claim_token=?
          AND request_id=? AND state<>'released'""",
        (time.time(),json.dumps(proof,sort_keys=True),attempt["item_id"],attempt["generation"],
         attempt["claim_token"],attempt["id"])).rowcount==1


def reconcile(store, limit=100):
    """Read exact recorded run files to settle capacity, without business changes.

Use on upgrade/startup or for an explicit capacity investigation. No provider is
called, no process is killed, and a normalized business result alone is not
treated as proof that the old executor stopped.
"""
    if type(limit) is not int or not 1<=limit<=1000:
        raise ValueError("Capacity reconcile limit must be between 1 and 1000")
    with store.read_snapshot() as con:
        rows=[dict(row) for row in con.execute("""SELECT a.* FROM provider_slots s
            JOIN attempts a ON a.id=s.request_id WHERE s.provider='yoncode'
            AND s.state<>'released' ORDER BY s.reserved_at LIMIT ?""",(limit,))]
    results=[]
    for attempt in rows:
        try:
            inspection=store._inspect_attempt_row(attempt)
            run=inspection.get("run") or {}
            if not isinstance(run,dict):
                raise ValueError("run artifact is not an object")
        except (OSError,ValueError,TypeError,AttributeError) as error:
            results.append({"item_id":attempt["item_id"],"generation":attempt["generation"],
                            "request_id":attempt["id"],"released":False,
                            "reason":"terminal_artifact_unreadable","error":type(error).__name__})
            continue
        exact=(run.get("request_id")==attempt["id"] and run.get("item_id")==attempt["item_id"]
               and run.get("provider")=="yoncode" and type(run.get("generation")) is int
               and run["generation"]==attempt["generation"]
               and (attempt["provider_session_id"] is None
                    or run.get("provider_session_id")==attempt["provider_session_id"]))
        result={"item_id":attempt["item_id"],"generation":attempt["generation"],
                "request_id":attempt["id"],"released":False}
        if exact and terminal_detail(run,request_id=attempt["id"],item_id=attempt["item_id"],generation=attempt["generation"]):
            with store.tx() as con:
                latest=con.execute("SELECT * FROM attempts WHERE id=?",(attempt["id"],)).fetchone()
                if latest and dict(latest)==attempt:
                    result["released"]=reconcile_attempt(con,attempt["id"],run)
                    if not result["released"]:
                        result["reason"]="terminal_process_identity_unproven_or_already_settled"
                else:
                    result["reason"]="attempt_changed_during_inspection"
        else:
            result["reason"]="executor_termination_unproven" if exact else "terminal_receipt_identity_missing_or_mismatched"
            if exact and type(run.get("process_id")) is int and run.get("process_identity"):
                seen=observe_process(run["process_id"])
                if identity_exited(run['process_identity'],run['process_id'],seen):
                    with store.tx() as con:
                        latest=con.execute("SELECT * FROM attempts WHERE id=?",(attempt["id"],)).fetchone()
                        if latest and dict(latest)==attempt and reconcile_local_exit(con,attempt,run,seen):
                            result["released"]=True
                            result["reason"]="exact_local_process_exited"
            elif exact and run.get("process_id") is None and type(run.get("spawner_pid")) is int and run.get("spawner_identity"):
                # Crash between invoke_committed and observe_spawn: spawner exit proves no local child spawned here.
                seen=observe_process(run["spawner_pid"])
                if identity_exited(run["spawner_identity"],run["spawner_pid"],seen):
                    with store.tx() as con:
                        owner=con.execute("SELECT state,attempt,claim_token FROM items WHERE id=?",(attempt["item_id"],)).fetchone()
                        if not (owner and (owner["state"],owner["attempt"],owner["claim_token"])==("running",attempt["generation"],attempt["claim_token"])):
                            proof={"status":"past_local_executor_boundary","request_id":attempt["id"],
                                   "item_id":attempt["item_id"],"generation":attempt["generation"],
                                   "spawner_pid":run["spawner_pid"],"spawner_identity":run["spawner_identity"],
                                   "observation":seen}
                            changed=con.execute("""UPDATE provider_slots SET state='released',released_at=?,terminal_detail=?
                                WHERE provider='yoncode' AND item_id=? AND generation=? AND claim_token=?
                                  AND request_id=? AND state<>'released'""",
                                (time.time(),json.dumps(proof,sort_keys=True),attempt["item_id"],
                                 attempt["generation"],attempt["claim_token"],attempt["id"]))
                            if changed.rowcount==1:
                                result["released"]=True
                                result["reason"]="spawner_exited_before_spawn_record"
        results.append(result)
    # These are independent from attempt-backed rows; a missing request ID
    # cannot make a reservation invisible to every reconciliation pass.
    unbound = reconcile_unbound(store,limit)
    inherited = reconcile_inherited(store,limit)
    external = reconcile_external(store)
    with store.read_snapshot() as con:
        return {"inspected":len(results),"results":results,"unbound_results":unbound,
                "inherited_results":inherited,"external_results":external,
                "capacity":status(con),"provider_called":False}


def is_capacity_error(error):
    # SQL is the old-client/race fence; new admission checks use TaskError,
    # which derives from ValueError. Both describe the same temporary reason.
    return (isinstance(error,(sqlite3.IntegrityError,ValueError))
            and str(error)=="YonCode capacity is full")

def _closed_plan_alias(con, parent, alias, began, ended):
    """Explicit maintenance only: a historical step used a request or a retired SID.

    The alias must uniquely belong to this delivery, with no open parent slots.
    Only one actual executor may cover the child interval; never infer from age.
    """
    if not alias or con.execute(
            "SELECT 1 FROM provider_slots WHERE item_id=? AND state<>'released'",
            (parent['item_id'],)).fetchone():
        return False
    matches = con.execute("SELECT * FROM attempts WHERE id=? OR provider_session_id=?",
                          (alias, alias)).fetchall()
    if len(matches) != 1:
        return False
    old = matches[0]
    if old['item_id'] != parent['item_id'] or old['provider'] != 'yoncode':
        return False
    if old['id'] != parent['id']:
        if old['provider_session_id'] != alias or old['generation'] >= parent['generation']:
            return False
        retired = con.execute("""SELECT terminal_detail FROM provider_slots WHERE item_id=?
            AND provider='yoncode' AND generation=? AND claim_token=? AND request_id=?
            AND state='released' AND released_at<=?""", (old['item_id'], old['generation'],
            old['claim_token'], old['id'], began)).fetchall()
        if len(retired) != 1:
            return False
        receipt = json.loads(retired[0]['terminal_detail'])
        if (receipt.get('provider_session_id') != alias or receipt.get('request_id') != old['id']
                or receipt.get('status') not in ('finished','failed')):
            return False
    return not con.execute("""SELECT 1 FROM attempts WHERE item_id=? AND id<>?
        AND started<=? AND (finished IS NULL OR finished>=?)""",
        (parent['item_id'], parent['id'], ended, began)).fetchone()


def release_completed_inherited(con, parent, run, children, actor, reason, emit, *,
                               reconcile_closed_plan=False):
    """Release only executor-free historical internal slots, atomically and without touching business state."""
    def refuse(code):
        return {'released': [], 'reason': code}

    def rows(sql, *arg):
        return list(con.execute(sql, arg))

    def read_json(value):
        obj=json.loads(value)
        if not isinstance(obj,dict):
            raise ValueError('evidence is not an object')
        return obj

    if not all(isinstance(x,str) and x.strip() for x in (actor, reason)):
        return refuse('actor_and_reason_required')
    if not isinstance(children,list) or not 1<=len(children)<=32:
        return refuse('invalid_children')
    if any(not isinstance(x,dict) or type(x.get('generation')) is not int
           or not all(isinstance(x.get(k),str) and x[k] for k in ('id','logical_resource')) for x in children):
        return refuse('invalid_children')
    if len({x['id'] for x in children})!=len(children):
        return refuse('duplicate_child')
    request, pid, generation, sid=(parent[k] for k in ('id','item_id','generation','provider_session_id'))
    latest=rows('SELECT * FROM attempts WHERE id=?',request)
    if len(latest)!=1 or dict(latest[0])!=parent:
        return refuse('parent_attempt_changed')
    if (not sid or parent['provider'].lower()!='yoncode' or not isinstance(run,dict)
            or any(run.get(k)!=v for k,v in (('request_id',request),('item_id',pid),('provider','yoncode'),
                                             ('generation',generation),('provider_session_id',sid)))
            or type(run.get('generation')) is not int or run.get('status') not in ('finished','failed')
            or type(run.get('returncode')) is not int or type(run.get('process_id')) is not int
            or run['process_id']<1 or ((run['returncode']==0)!=(run['status']=='finished'))):
        return refuse('parent_terminal_identity_unproven')
    try:
        if read_json(parent['detail']).get('process_id')!=run['process_id']:
            return refuse('parent_process_identity_unproven')
    except (ValueError,TypeError):
        return refuse('parent_process_identity_unproven')
    owner=rows('SELECT * FROM items WHERE id=?',pid)
    if reconcile_closed_plan and (len(owner)!=1 or owner[0]['state']!='completed'
                                  or owner[0]['attempt'] < generation):
        return refuse('closed_plan_required')
    if not reconcile_closed_plan and (len(owner)!=1 or owner[0]['attempt']!=generation or owner[0]['state']=='running'):
        return refuse('parent_active_or_unmapped')
    if len(rows('SELECT id FROM attempts WHERE provider_session_id=?',sid))!=1:
        return refuse('ambiguous_executor_session')
    parent_slots=rows("SELECT * FROM provider_slots WHERE provider='yoncode' AND item_id=? AND generation=? AND request_id=? AND state='released' AND claim_token=?",
                      pid,generation,request,parent['claim_token'])
    if len(parent_slots)!=1:
        return refuse('parent_slot_not_terminal')
    try:
        terminal=read_json(parent_slots[0]['terminal_detail'])
        identity_keys=('request_id','item_id','generation','provider','provider_session_id','process_id',
                       'status','returncode','started_at','finished_at')
        if any(k not in terminal or k not in run or type(terminal[k]) is not type(run[k]) or terminal[k]!=run[k]
               for k in identity_keys):
            return refuse('parent_terminal_slot_mismatch')
        began,ended=(run[k] for k in ('started_at','finished_at'))
        if (not all(type(t) in (int,float) and math.isfinite(t) for t in (began,ended))
                or not began<ended<=parent_slots[0]['released_at']):
            return refuse('parent_terminal_time_unproven')
        starts=[e for e in rows("SELECT * FROM events WHERE item_id=? AND action='provider_started'",pid)
                if read_json(e['data']).get('request_id')==request]
    except (ValueError,TypeError):
        return refuse('parent_terminal_slot_invalid')
    if len(starts)!=1 or not began<=starts[0]['at']<=ended:
        return refuse('parent_start_event_unproven')
    # provider_finished(status=unknown) may precede real process exit; it cannot bound the lifetime.
    # The exact parent run-file and its independently recorded released-slot receipt must agree.
    prepared=[]
    for child in children:
        item,gen,resource=(child[k] for k in ('id','generation','logical_resource'))
        data=rows('SELECT * FROM items WHERE id=?',item)
        if len(data)!=1 or item==pid:return refuse('child_missing_or_parent')
        data=data[0]
        step=data['key'].split(':')
        child_sid=data['session_id']
        if reconcile_closed_plan:
            if not _closed_plan_alias(con, parent, child_sid, began, ended):
                return refuse('closed_plan_alias_unproven')
        elif child_sid!=sid:
            return refuse('child_state_session_or_resource_unproven')
        if (data['state']!='completed' or data['attempt']!=gen
                or len(step)!=4 or step[0]!='plan' or not step[1].isdigit() or not step[2]
                or step[3]!=item.split('-')[0] or resource!=f"logical-step:{data['task_id']}:{step[2]}"):
            return refuse('child_state_session_or_resource_unproven')
        # A session association is not authoritative: historical generic claims
        # accepted a session ID independently of the DSH delivery-plan mapping.
        if not rows("SELECT 1 FROM sqlite_master WHERE type='table' AND name='dsh_item_plans'") or not rows(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='plan_members'"):
            return refuse('child_plan_provenance_unavailable')
        if len(rows('''SELECT 1 FROM dsh_item_plans p JOIN plan_members m ON m.task_id=p.plan_id
                       WHERE p.item_id=? AND p.plan_id=? AND m.revision=?
                         AND m.logical_key=? AND m.item_id=?''',
                    pid,data['task_id'],step[1],step[2],item))!=1:
            return refuse('child_plan_provenance_mismatch')
        if rows('SELECT 1 FROM attempts WHERE item_id=?',item):
            return refuse('child_independent_attempt')
        active=rows("SELECT * FROM provider_slots WHERE item_id=? AND state<>'released'",item)
        if (len(active)!=1 or active[0]['provider']!='yoncode' or active[0]['generation']!=gen
                or active[0]['state']!='reserved' or active[0]['request_id'] is not None):
            return refuse('child_slot_ambiguous_or_already_released')
        try:
            ev=rows("SELECT * FROM events WHERE item_id=? ORDER BY seq",item)
            indexed={name:[e for e in ev if e['action']==name] for name in ('claimed','session_bound','completed')}
            if any(len(es)!=1 for es in indexed.values()):
                return refuse('ambiguous_child_events')
            claim,bound,complete=(indexed[name][0] for name in indexed)
            meta=read_json(claim['data'])
            if (meta.get('item_id')!=item
                    or meta.get('task_id')!=data['task_id'] or meta.get('session_id')!=child_sid
                    or meta.get('attempt')!=gen or str(meta.get('worker','')).lower()!='yoncode'
                    or read_json(bound['data']).get('session_id')!=child_sid
                    or not all(k in read_json(complete['data']) for k in ('source','expected','observed'))):
                return refuse('child_event_identity_unproven')
            if not (claim['seq']<bound['seq']<complete['seq']
                    and starts[0]['seq']<claim['seq'] and began<=claim['at']<=bound['at']<=complete['at']<=ended):
                return refuse('child_events_outside_parent_executor_lifetime')
        except (ValueError,TypeError):
            return refuse('child_event_invalid')
        prepared.append((data,active[0],claim['seq'],bound['seq'],complete['seq'],resource))
    for data,slot,claim_seq,bound_seq,complete_seq,resource in prepared:
        evidence={'status':'completed_inherited_internal_step','parent_request_id':request,
                  'parent_item_id':pid,'parent_generation':generation,'parent_session_id':sid,
                  'child_session_id':data['session_id'],'closed_plan_reconciliation':reconcile_closed_plan,
                  'parent_process_id':run['process_id'],'parent_returncode':run['returncode'],
                  'parent_started_seq':starts[0]['seq'],'parent_process_finished_at':ended,'child_claim_seq':claim_seq,
                  'child_session_bound_seq':bound_seq,'child_completed_seq':complete_seq,
                  'resource':resource,'actor':actor,'reason':reason}
        updated=con.execute("""UPDATE provider_slots SET state='released',released_at=?,terminal_detail=?
             WHERE provider='yoncode' AND item_id=? AND generation=? AND claim_token=?
             AND state='reserved' AND request_id IS NULL""",(time.time(),json.dumps(evidence,sort_keys=True),
                  slot['item_id'],slot['generation'],slot['claim_token']))
        if updated.rowcount!=1:
            raise RuntimeError('inherited capacity CAS failed; transaction must roll back')
        emit(con,data['task_id'],data['id'],'inherited_internal_capacity_released',evidence)
    return {'released':[x[0]['id'] for x in prepared],'reason':None}
