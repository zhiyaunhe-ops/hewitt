"""Strict ordinary-wave proof and an isolated, read-only supervisor batch contract.

A reply to the model is evidence advice, not an original decision, provider claim,
automatic wake, or proof of business work. The same original host owns those.
"""
from dataclasses import dataclass
import time
import json
from typing import Mapping

from dispatch_health import Result, State

ORIGINALS_EMPTY = frozenset(("ordinary_no_eligible_snapshot", "ordinary_no_eligible_routes"))
ONE_SHOT_EMPTY = frozenset(("one_shot_no_queued_snapshot",))
CHUNK = 6
ACTION = "yoncode_idle_batch_observed"
START = "yoncode_idle_batch_invocation_bound"

_PRIORITY = {
    State.IDLE: 0, State.DISPATCHED: 1, State.BLOCKED: 2,
    State.UNAVAILABLE: 3, State.ERROR: 4, State.CONTENDED: 5,
}


def merge_route_results(results, *, complete):
    """No default IDLE: all accounted resident routes must affirm no claim."""
    observations = [
        entry if isinstance(entry, Result) else Result(State.UNAVAILABLE, "eligibility_unreported")
        for entry in results
    ]
    if not complete:
        observations.append(Result(State.UNAVAILABLE, "ordinary_route_inventory_incomplete"))
    if not observations:
        return Result(State.IDLE, "ordinary_no_eligible_routes")
    highest = max(observations, key=lambda entry: _PRIORITY[entry.state])
    if highest.state is State.IDLE:
        if not all(entry.reason in ORIGINALS_EMPTY for entry in observations):
            return Result(State.UNAVAILABLE, "ordinary_untyped_idle_reason")
        return Result(State.IDLE, "ordinary_no_eligible_routes")
    return highest


def synchronous_original_empty(store, con, queue):
    """Exact secondary routes can have pending rows behind unmet prerequisites."""
    cols = {r[1] for r in con.execute("PRAGMA table_info(dsh_recovery_dispatch)").fetchall()}
    if "expected_attempt" in cols and "item_id" in cols:
        has_iv = bool(con.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='item_versions'"
        ).fetchone())
        iv_join = "LEFT JOIN item_versions v ON v.item_id=i.id" if has_iv else ""
        iv_cond = "AND coalesce(v.obsolete,0)=0 AND v.superseded_by IS NULL" if has_iv else ""
        if con.execute(f"""SELECT 1 FROM dsh_recovery_dispatch r
                       JOIN items i ON i.id=r.item_id AND i.task_id=r.task_id
                       JOIN tasks t ON t.id=r.task_id
                       {iv_join}
                       WHERE r.task_id=? AND r.state='queued' AND t.paused=0
                         AND i.state='needs_verification' AND i.attempt=r.expected_attempt
                         {iv_cond}
                       LIMIT 1""", (queue,)).fetchone():
            return False
    elif con.execute("SELECT 1 FROM dsh_recovery_dispatch WHERE task_id=? AND state='queued' LIMIT 1",
                     (queue,)).fetchone():
        return False
    return (not store.row(con, "tasks", queue)["paused"] and store._budget_available(con, queue)
            and next(store._claim_candidates(con, queue), None) is None)


def synchronous_one_shot_result(con):
    """Prove absence after a synchronous scan; never infer it from a failed claim."""
    # An unbound reservation cannot start after its generation advances.
    # As with expired verification claims, leave capacity reconciliation to
    # its owner; this query only decides whether other reviews may proceed.
    if con.execute("""SELECT 1 FROM provider_slots s
            WHERE s.state IN ('reserved','starting') AND NOT (
              s.state='reserved' AND s.request_id IS NULL AND EXISTS (
                SELECT 1 FROM items i WHERE i.id=s.item_id AND (
                    i.attempt>s.generation OR
                    (i.attempt=s.generation AND i.state='needs_verification'
                     AND i.claim_token IS NULL AND i.lease_until IS NULL))))
            LIMIT 1""").fetchone():
        return Result(State.BLOCKED, "prelaunch_pending")
    cols = {r[1] for r in con.execute("PRAGMA table_info(provider_intents)").fetchall()}
    if {"item_id", "task_id", "expected_generation"} <= cols:
        exp_cond = "AND (p.authorization_expires=0 OR p.authorization_expires>?)" if "authorization_expires" in cols else ""
        params = (time.time(),) if "authorization_expires" in cols else ()
        if con.execute(f"""SELECT 1 FROM provider_intents p
                LEFT JOIN items i ON i.id=p.item_id AND i.task_id=p.task_id
                LEFT JOIN tasks t ON t.id=p.task_id
                WHERE p.state='claiming' OR (p.state='queued' {exp_cond} AND
                  (i.id IS NULL OR t.id IS NULL OR
                   (t.paused=0 AND i.attempt=p.expected_generation AND i.state NOT IN
                    ('waiting','blocked','completed','superseded','needs_verification','investigating'))))
                LIMIT 1""", params).fetchone():
            return Result(State.BLOCKED, "one_shot_supply_unresolved")
    elif con.execute("SELECT 1 FROM provider_intents WHERE state IN ('queued','claiming') LIMIT 1").fetchone():
        return Result(State.BLOCKED, "one_shot_supply_unresolved")
    return Result(State.IDLE, "one_shot_no_queued_snapshot")


def business_wave_ready(lanes, *, capacity_safe, no_pending_reservation, snapshot_current):
    """The fallback cannot infer emptiness from counts, timeouts, or a legacy bool."""
    if not (capacity_safe is True and no_pending_reservation is True and snapshot_current is True):
        return False
    expected = {"originals": ORIGINALS_EMPTY, "one-shot": ONE_SHOT_EMPTY}
    if not set(expected).issubset(lanes):
        return False
    return all(isinstance(lanes[name], Result) and lanes[name].state is State.IDLE
               and lanes[name].reason in reasons for name, reasons in expected.items())


@dataclass(frozen=True)
class Stamp:
    task_id: str
    item_id: str
    generation: int
    request_id: str
    evidence_seq: int

    def __post_init__(self):
        if (not all(isinstance(x, str) and bool(x) for x in (self.task_id, self.item_id, self.request_id))
                or type(self.generation) is not int or self.generation <= 0
                or type(self.evidence_seq) is not int or self.evidence_seq <= 0):
            raise ValueError("Incomplete original idle batch identity")

    def identity(self):
        return self.task_id, self.item_id, self.generation, self.request_id

    def data(self):
        return dict(task_id=self.task_id, item_id=self.item_id, generation=self.generation,
                    request_id=self.request_id, evidence_seq=self.evidence_seq)


WITNESSES = ("outcome_unknown", "lease_expired", "attempt_evidence_recorded",
             "terminal_return_review_required", "checkpoint", "failure_receipt_recorded")


class BatchEvents:
    """One batch's append-only evidence projection. Advance inside each new snapshot."""
    def __init__(self):
        self.head = 0
        self.witness = {}
        self.observed = set()
        self.started = set()

    def refresh(self, con):
        head = con.execute("SELECT coalesce(max(seq),0) FROM events").fetchone()[0]
        if head < self.head:
            raise ValueError("Original event stream moved backwards")
        if head == self.head:
            return
        for seq, task, item, action, data in con.execute("""
                SELECT seq,task_id,item_id,action,CASE WHEN action IN (?,?) THEN data END
                FROM events WHERE seq>? AND seq<=?
                  AND action IN (SELECT value FROM json_each(?)) ORDER BY seq""",
                (ACTION, START, self.head, head, json.dumps((*WITNESSES, ACTION, START)))):
            if action in WITNESSES:
                self.witness[item] = seq
            else:
                record = json.loads(data)
                ident = record["identity"] if action == ACTION else record
                key = (task, item, ident["generation"], ident["request_id"])
                if action == ACTION:
                    self.observed.add((*key, ident["evidence_seq"]))
                else:
                    self.started.add((*key, ident["evidence_seq"]))
        self.head = head


def documented(con, stamp, events=None):
    events = events or BatchEvents()
    events.refresh(con)
    # An observation consumes one exact evidence revision, not the whole attempt.
    return (*stamp.identity(), stamp.evidence_seq) in events.observed


def invocation_bound(con, stamp, events=None):
    events = events or BatchEvents()
    events.refresh(con)
    return (*stamp.identity(), stamp.evidence_seq) in events.started


def reserve_invocation(store, stamps, *, is_current, gate, events=None):
    """Record the exact launch boundary; failure does not replay unchanged evidence."""
    with store.tx() as con:
        if not gate(con) or not all(is_current(con,s) and not documented(con,s,events)
                                    and not invocation_bound(con,s,events) for s in stamps):
            return False
        for stamp in stamps:
            store.event(con,stamp.task_id,stamp.item_id,START,stamp.data())
        return True


def journal(store, stamp, data, *, is_current, events=None):
    """Only append a disposition note. Recheck each individual item under its writer."""
    with store.tx() as con:
        if not is_current(con, stamp) or documented(con, stamp, events):
            return False
        store.event(con, stamp.task_id, stamp.item_id, ACTION, dict(identity=stamp.data(), **data))
        return True


def inspect_exact(reader, stamp, reject=lambda reason: None):
    """Read exactly two existing ledger tools. Never accept a cross-item receipt.

    The supplied reader is a host-confined adapter, not a general model tool
    runner. Only the summarized evidence is returned to the model.
    """
    import json
    from attempt_evidence import redact_text
    detail = reader("inspect_attempt", {"request_id": stamp.request_id})
    evidence = reader("get_attempt_evidence", {
        "item_id": stamp.item_id, "attempt": stamp.generation, "include_events": True, "limit": 20})
    if not isinstance(detail, Mapping) or not isinstance(evidence, Mapping):
        return reject("malformed_readback")
    attempts = evidence.get("attempts")
    if not isinstance(attempts, list):
        return reject("malformed_traces")
    if (detail.get("item_id"), detail.get("generation"), detail.get("request_id")) != (
            stamp.item_id, stamp.generation, stamp.request_id) or evidence.get("item_id") != stamp.item_id:
        return reject("original_mismatch")
    # attempt_evidence.id is a TRACE id, never assume it is the provider
    # request. The persisted attempt owns its SID; ambiguity fails closed.
    sid = detail.get("provider_session_id")
    if not isinstance(sid,str) or not sid:
        return reject("missing_execution_session")
    # A crash can precede trace finalization. Report only the precise gap,
    # never attach another session's evidence or infer an absent write.
    if (not attempts and evidence.get("available") is False
            and evidence.get("attempt_filter") == stamp.generation
            and detail.get("known") is False and detail.get("outcome") == "unknown"):
        return {"identity":stamp.data(), "readback":{"known":False, "outcome":"unknown"},
                "trace_status":"missing", "events":[]}
    candidates = [trace for trace in attempts if isinstance(trace, Mapping)
                  and trace.get("task_id") == stamp.task_id and trace.get("item_id") == stamp.item_id
                  and trace.get("attempt") == stamp.generation and trace.get("session_id") == sid]
    if len(candidates) != 1:
        return reject("ambiguous_trace" if candidates else "no_matching_trace")
    if candidates[0].get("trace_status") != "captured":
        return reject("trace_not_captured")
    picked = candidates[0]
    observations = []
    for row in picked.get("events", []):
        if not isinstance(row, Mapping) or row.get("status") != "completed" or row.get("error"):
            continue
        result = row.get("result") or row.get("output") or row.get("content")
        if row.get("toolCallId") and result:
            val = result if isinstance(result, str) else json.dumps(result, ensure_ascii=False)
            observations.append({"tool": row["toolCallId"], "output": redact_text(val)[:420]})
    return {"identity":stamp.data(), "readback":{
        k: detail.get(k) for k in ("certainty","outcome","known","execution_terminal")},
        "trace_status":picked.get("trace_status"), "events": observations[-3:]}


def run_batch(stamps, *, still_idle, authorized, reader, propose, persist, rejected=lambda stamp, reason: None):
    """Consume at most one bounded same-scope batch in the existing supervisor.

    Authorized is rechecked before tools and journal commit. A changed ordinary
    queue prevents a new model turn. No answer can cause a business operation.
    """
    if still_idle() is not True:
        return {"status":"ordinary_priority_or_unconfirmed", "observed":0}
    unique, picked = set(), []
    for stamp in stamps:
        if stamp.identity() in unique or not authorized(stamp):
            continue
        if not picked or stamp.task_id == picked[0].task_id:
            unique.add(stamp.identity())
            picked.append(stamp)
            if len(picked) == CHUNK:
                break
    found = []
    for stamp in picked:
        if still_idle() is not True:
            return {"status":"deferred_before_model", "observed":0}
        if not authorized(stamp):
            continue
        from runtime import TaskError
        try:
            facts = inspect_exact(reader, stamp, lambda reason: rejected(stamp, reason))
        except (TaskError, OSError, ValueError, TypeError, AttributeError) as error:
            rejected(stamp, "readback_" + type(error).__name__)
            continue  # One unavailable exact receipt must not strand siblings.
        if facts is not None:
            found.append((stamp, facts))
    if not found:
        return {"status":"no_exact_readback", "observed":0}
    if still_idle() is not True:
        return {"status":"deferred_before_model", "observed":0}
    session, rows = propose([facts for _, facts in found])
    if not isinstance(session, str) or not session or not isinstance(rows, list):
        return {"status":"untrusted_batch_receipt", "observed":0}
    positions = [row.get("n") for row in rows if isinstance(row, Mapping)]
    if (len(rows) != len(found) or len(positions) != len(rows)
            or any(type(n) is not int for n in positions) or set(positions) != set(range(1,len(found)+1))):
        return {"status":"untrusted_batch_receipt", "observed":0}
    from attempt_evidence import redact_text
    counted = 0
    for row in rows:
        stamp, facts = found[row["n"]-1]
        finding, route = row.get("finding"), row.get("route")
        if (row.get("identity") != stamp.data() or route not in ("evidence_gap","independent_review","dependency_review")
                or (facts["trace_status"] == "missing" and route != "evidence_gap")
                or not isinstance(finding,str) or not finding.strip() or not authorized(stamp)):
            continue
        # Keep unknown effects and any possible dependency cycle as diagnostics;
        # evidence cannot create/clear an edge or accept the original.
        counted += bool(persist(stamp, {"session":session, "route":route,
            "finding":redact_text(finding)[:350], "trace_status":facts["trace_status"],
            "tool_call_ids":[event["tool"] for event in facts["events"]]}))
    return {"status":"recorded" if counted else "stale_or_invalid_receipts", "observed":counted}



def ledger_reader(store):
    """Fixed, read-only host tool surface. It never receives commands from the model."""
    readers = {"inspect_attempt": store.inspect_attempt, "get_attempt_evidence": store.get_attempt_evidence}
    def read(name, arguments):
        return readers[name](**arguments)
    return read


def priority(stamps, repeated_gaps):
    """Reconcile recurring gaps first, without resurrecting or replaying originals."""
    return sorted(stamps, key=lambda s: (-min(20, repeated_gaps.get(s.item_id, 0)),
                                        s.evidence_seq, s.item_id))


def idle_readback_scope(eligible, coverage):
    """A local technical hold fences action, not evidence-only idle analysis."""
    return {item for item in eligible if item not in coverage or
            (coverage[item]["status"] == "technical_wait"
             and coverage[item]["target_harness"] == "dsh")}


class ReadbackBackoff:
    """Give other originals a turn without changing ledger state or ownership."""

    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.entries = {}

    def reject(self, stamp):
        key = stamp.identity()
        seq, _, count = self.entries.get(key, (None, 0, 0))
        count = min(5, count + 1) if stamp.evidence_seq == seq else 1
        self.entries[key] = (stamp.evidence_seq, self.clock() + 30 * 2**(count-1), count)

    def available(self, stamps):
        stamps = list(stamps)
        current = {s.identity(): s.evidence_seq for s in stamps}
        self.entries = {key: v for key, v in self.entries.items() if current.get(key) == v[0]}
        now = self.clock()
        return [s for s in stamps if s.identity() not in self.entries or self.entries[s.identity()][1] <= now]


def ledger_seq(store):
    with store.read_snapshot() as con:
        return con.execute("SELECT coalesce(max(seq),0) FROM events").fetchone()[0]


def ordinary_revision_changed(con, seq):
    """Fail closed except for known review-only journal entries.

    Their exact item is still fenced independently at reservation. Unknown
    event types, an actual ordinary continuation and evidence changes still
    invalidate the ticket, including under the writer transaction.
    """
    if type(seq) is not int or seq < 0:
        return True
    if (con.execute("SELECT coalesce(max(seq),0) FROM events").fetchone()[0] < seq):
        return True
    return con.execute("""SELECT 1 FROM events WHERE seq>? AND NOT (
        CASE WHEN action='supervisor_flow' AND json_valid(data)
          THEN coalesce(json_extract(data,'$.route') IN ('verify','review','acceptance','screen'),0)
          ELSE 0 END
        ) LIMIT 1""", (seq,)).fetchone() is not None


def wave_source(root=None):
    """Fingerprint the source used for a worker startup, not a mutable Git HEAD."""
    import hashlib
    from pathlib import Path
    root = Path(root or Path(__file__).resolve().parents[1])
    digest = hashlib.sha256()
    try:
        for name in ("dsh/bridge.py", "dsh/sample_return_wake.py", "dsh/idle_batch.py",
                     "dsh/native_idle_batch.py", "dsh/original_flow.py", "runtime/supervisor_flow.py",
                     "runtime/supervisor_state.py"):
            digest.update(name.encode() + b"\0" + hashlib.sha256((root / name).read_bytes()).digest())
    except OSError:
        return ""  # Idle fallback unavailable; don't prevent ordinary startup.
    return digest.hexdigest()


class WaveTicket:
    """Readiness from the existing dispatcher, not a new scheduler or DB write."""
    TTL = 5
    PROTOCOL = 2

    def __init__(self, binding, clock=None, observe=None, *, source=None):
        import time
        from pathlib import Path
        from process_identity import observe_process
        self.binding = Path(binding).resolve()
        # A legacy consumer ignores added JSON fields. Never give it a new
        # producer's readiness by writing into the legacy grant filename.
        self.path = self.binding.with_suffix(f".idle-batch-wave-v{self.PROTOCOL}.json")
        self.clock, self.observe = clock or time.time, observe or observe_process
        self.source = wave_source() if source is None else source
        self.last, self.announced = None, 0

    def publish(self, store, start_seq, wave, *, capacity_safe, no_pending_reservation):
        import hashlib
        import json
        import os
        if not self.source:
            return
        binding = self.binding.read_bytes()
        with store.read_snapshot() as con:
            end_seq = con.execute("SELECT coalesce(max(seq),0) FROM events").fetchone()[0]
            unchanged = not ordinary_revision_changed(con, start_seq)
        if json.loads(binding.decode("utf-8-sig")).get("yoncode_idle_tool_batch") is not True:
            reason = "disabled"
        elif not capacity_safe:
            reason = "ordinary_capacity_unconfirmed"
        elif not no_pending_reservation:
            reason = "ordinary_reservation_pending"
        elif not business_wave_ready(wave,capacity_safe=True,
                                    no_pending_reservation=True,snapshot_current=True):
            reason = "ordinary_lanes_not_idle"
        elif not unchanged:
            reason = "producer_ordinary_snapshot_changed"
        else:
            reason = "ready"
        allow = reason == "ready"
        now = self.clock()
        if reason == self.last and now - self.announced < .75:
            return
        identity = self.observe(os.getpid())
        if identity.get("state") != "live" or not identity.get("identity"):
            return  # Any previous grant expires, unsupported host cannot publish.
        receipt = {"protocol":self.PROTOCOL,"source":self.source,
                   "idle":allow,"reason":reason,"pid":os.getpid(),"identity":identity["identity"],"at":now,
                   "seq":end_seq,"binding":hashlib.sha256(binding).hexdigest()}
        temporary = self.path.with_suffix(".tmp")
        temporary.write_text(json.dumps(receipt),encoding="utf-8")
        os.replace(temporary,self.path)
        self.last, self.announced = reason, now

    def allows(self, store, *, snapshot=None):
        return self.status(store, snapshot=snapshot) == "ready"

    def status(self, store, *, snapshot=None):
        """Explain a failed handoff without treating tracker output as a claim."""
        import hashlib
        import json
        import sqlite3
        if not self.source:
            return "consumer_source_unavailable"
        try:
            raw = self.path.read_bytes()
            if len(raw) > 4096:
                return "invalid_wave"
            data = json.loads(raw)
            binding = self.binding.read_bytes()
            if json.loads(binding.decode("utf-8-sig")).get("yoncode_idle_tool_batch") is not True:
                return "disabled"
            if data.get("binding") != hashlib.sha256(binding).hexdigest():
                return "binding_mismatch"
            if not 0 <= self.clock() - data["at"] <= self.TTL:
                return "stale_wave"
            if type(data.get("protocol")) is not int or data["protocol"] != self.PROTOCOL:
                return "producer_protocol_mismatch"
            if data.get("source") != self.source:
                return "producer_source_mismatch"
            current = self.observe(data["pid"])
            if (current.get("state") != "live" or not current.get("identity")
                    or current["identity"] != data.get("identity")):
                return "producer_not_current"
            if data.get("idle") is not True:
                reason = data.get("reason")
                return reason if reason in ("ordinary_capacity_unconfirmed", "ordinary_reservation_pending",
                                            "ordinary_lanes_not_idle", "producer_ordinary_snapshot_changed") else "invalid_wave"
            if snapshot is not None:
                changed = ordinary_revision_changed(snapshot, data["seq"])
            else:
                with store.read_snapshot() as con:
                    changed = ordinary_revision_changed(con, data["seq"])
            return "snapshot_changed" if changed else "ready"
        except FileNotFoundError:
            return "no_wave"
        except (OSError, ValueError, TypeError, KeyError, AttributeError, sqlite3.Error):
            return "invalid_wave"
