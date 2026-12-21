"""Opt-in native idle supervisor. Existing return watcher, no provider write scope."""
from collections import Counter
import json
import sqlite3
import threading
from pathlib import Path

import provider_capacity
from idle_batch import (BatchEvents, CHUNK, ReadbackBackoff, Stamp, WaveTicket, documented, invocation_bound,
                        journal, ledger_reader, priority, reserve_invocation, run_batch)
from runtime import TaskError
from sample_identity import IDENTITY

SAFE_STATES = ("needs_verification", "investigating", "blocked", "waiting")
LABEL = "YonCode idle evidence batch: "


def cycle_hint(rows, anchor):
    """Only report a witnessable same-task static cycle; never change a dependency."""
    seen = set()
    def visit(ident, path):
        if ident in path:
            return path[path.index(ident):] + [ident]
        if len(seen) >= 96 or len(path) >= 32 or ident in seen or ident not in rows:
            return None
        seen.add(ident)
        row = rows[ident]
        if (row["task_id"] != rows[anchor]["task_id"] or row["paused"]
                or row["state"] == "completed"):
            return None
        try:
            deps = json.loads(row["deps"])
        except (TypeError, ValueError):
            return None
        if not isinstance(deps,list):
            return None
        for child in deps[:32]:
            if isinstance(child,str) and (cycle := visit(child, [*path,ident])):
                return cycle
        return None
    return visit(anchor, [])


class NativeIdleBatch:
    def __init__(self, flow, *, source=None):
        self.flow = flow
        self.pool, self.store = flow.pool, flow.store
        self.ticket = WaveTicket(flow.binding,source=source)
        self.running = threading.Lock()
        self.readback_backoff = ReadbackBackoff()
        self.last_status = None

    def status(self, state):
        if state != self.last_status:
            self.last_status = state
            print(f"YonCode idle wave consumer: {state}",flush=True)

    def _current(self, con, cfg, stamp, events, excluded=None):
        from original_flow import exclusion, scope_ok
        from routing import read_live_binding
        binding = read_live_binding(self.store,cfg)
        if (binding.get("yoncode_idle_tool_batch") is not True
                or dict(binding,_binding_file=cfg["_binding_file"]) != cfg):
            return False
        r = con.execute("""SELECT i.*, t.paused, c.project_tag, c.for_fun
            FROM items i JOIN tasks t ON t.id=i.task_id
            JOIN task_classification c ON c.task_id=t.id WHERE i.id=?""",(stamp.item_id,)).fetchone()
        if (not r or r["paused"] or r["for_fun"] or r["state"] not in SAFE_STATES
                or r["task_id"] != stamp.task_id or r["attempt"] != stamp.generation or r["claim_token"]
                or stamp.task_id in (cfg.get("supervisor") or {}).get("task_ids",())
                or stamp.item_id in (excluded if excluded is not None else exclusion(con,cfg)) or self.store._is_obsolete(con,stamp.item_id)
                or not scope_ok(self.store,con,cfg,r)
                or self.store._supervision_dispatch_hold(con,r,evidence_only=True)):
            return False
        order = con.execute("""SELECT json_extract(data,'$.phase') FROM events
            WHERE item_id=? AND action='supervisor_flow' ORDER BY seq DESC LIMIT 1""",
            (stamp.item_id,)).fetchone()
        if order and order[0] in ("starting", "active"):
            return False
        payload = json.loads(r["payload"])
        if (any(payload.get(k) for k in ("intake","track_only","parent_item_id","source_task",
                                        "non_delivery_followup","related_original_item_id"))
                or con.execute("SELECT 1 FROM failure_followups WHERE followup_item_id=?",(stamp.item_id,)).fetchone()
                or con.execute("SELECT 1 FROM dsh_item_plans WHERE plan_id=?",(stamp.task_id,)).fetchone()):
            return False
        attempt = con.execute("""SELECT id, status FROM attempts
            WHERE task_id=? AND item_id=? AND generation=?""",
            (stamp.task_id,stamp.item_id,stamp.generation)).fetchall()
        if (len(attempt)!=1 or attempt[0]["id"]!=stamp.request_id or attempt[0]["status"]=="running"
                or con.execute("""SELECT 1 FROM provider_slots WHERE item_id=? AND generation=?
                                  AND state NOT IN ('released')""",(stamp.item_id,stamp.generation)).fetchone()
                or con.execute("""SELECT 1 FROM dsh_recovery_dispatch WHERE item_id=? AND expected_attempt=?
                                  AND state='queued'""",(stamp.item_id,stamp.generation)).fetchone()):
            return False
        events.refresh(con)
        return events.witness.get(stamp.item_id) == stamp.evidence_seq

    def ready(self):
        return self.ticket.allows(self.store)

    def start(self, cfg, rows, eligible, active):
        wave = self.ticket.status(self.store)
        if wave != "ready":
            self.status(wave)
            return False
        if not self.running.acquire(blocking=False):
            return False
        queued = False
        try:
            candidates, gaps = [], Counter()
            with self.pool.lock:
                active = active | self.pool.busy
            with self.store.read_snapshot() as con:
                from original_flow import exclusion
                excluded = exclusion(con, cfg)
                events = BatchEvents()
                events.refresh(con)
                for ident in eligible - active:
                    row = rows[ident]
                    if row["auxiliary"] or row["order"].get("phase") in ("active","starting") or not (
                            row["request"] and row["source"]["witness"] and row["attempt"]
                            and (row["trace"] or row["state"] == "needs_verification")):
                        continue
                    stamp=Stamp(row["task_id"],ident,row["attempt"],row["request"],row["source"]["witness"])
                    if (self._current(con,cfg,stamp,events,excluded) and not documented(con,stamp,events)
                            and not invocation_bound(con,stamp,events)):
                        gaps[ident] = con.execute("""SELECT count(*) FROM (
                            SELECT 1 FROM attempts WHERE item_id=? AND status IN ('unknown','blocked','investigating')
                            ORDER BY generation DESC LIMIT 20)""",(ident,)).fetchone()[0]
                        candidates.append(stamp)
            # Rejected stamps yield to other same-task chunks and other tasks.
            picked=priority(self.readback_backoff.available(candidates),gaps)
            if not picked:
                self.status("no_actionable_evidence" if not candidates else "evidence_backoff")
                return False
            picked=[s for s in picked if s.task_id==picked[0].task_id][:CHUNK]
            from start_gate import preclaim
            gate=self.pool.gate
            with self.pool.admission:
                wave = self.ticket.status(self.store)
                if wave != "ready":
                    self.status(wave)
                    return False
                if hold := preclaim(dict(cfg,_start_gate=gate),self.store):
                    self.status(hold.reason)
                    return False
                with self.flow.lock:
                    ids={s.item_id for s in picked}
                    if ids & self.flow.probes:
                        return False
                    self.flow.probes.update(ids)
                try:
                    worker=threading.Thread(target=self.run,args=(cfg,picked,rows,gaps,events),daemon=True,
                                            name="Native YonCode idle readback batch")
                    gate.starting(worker)
                    worker.start()
                    queued=True
                    self.status("readback_thread_started")
                    return True
                except RuntimeError:
                    gate.finished(worker)
                    with self.flow.lock:
                        self.flow.probes.difference_update(ids)
                    raise
        finally:
            if not queued:
                self.running.release()

    def run(self,cfg,picked,rows,gaps,events=None):
        events = events or BatchEvents()
        from supervisor_execution import registered_sdk, review_execution
        from start_gate import TurnHealth
        gate=self.pool.gate
        turn,health=threading.current_thread(),TurnHealth()
        returned=False
        model_name=None
        def live(stamp):
            with self.store.read_snapshot() as con:
                return self._current(con,cfg,stamp,events) and not documented(con,stamp,events)
        def before(turn_items):
            if not self.ready() or not all(live(s) for s in turn_items):
                raise TaskError("An ordinary job arrived or the original batch scope changed")
            if self.pool.binding.with_suffix(".login-required").exists() or gate.paused:
                raise TaskError("Native supervisor login needs confirmation")
            with self.store.read_snapshot() as con:
                if not provider_capacity.memory_mode(con) or not provider_capacity.can_reserve(con):
                    raise TaskError("Native idle supervisor safe capacity changed")
            if gate.pressure and gate.pressure.saturated():
                raise TaskError("Native idle supervisor CPU pressure")
            if not reserve_invocation(self.store,turn_items,events=events,is_current=lambda con,s:self._current(con,cfg,s,events),
                   gate=lambda con:self.ticket.allows(self.store,snapshot=con)):
                raise TaskError("Idle batch launch boundary did not persist")
        def spawned(child):
            gate.spawned(turn)
            provider_capacity.register_external(self.store,child.pid,LABEL+",".join(s.item_id for s in picked))
        try:
            def propose(facts):
                nonlocal returned,model_name
                selected=review_execution(cfg)
                yoncode,model=registered_sdk(self.pool.launcher,selected)
                model_name=model
                chunks=[]
                def observe(event):
                    health.observe(event)
                    if event.get("sessionUpdate") in ("tool_call","subagent_started"):
                        raise TaskError("Idle adjudication cannot run tools or delegate")
                    if event.get("sessionUpdate")=="agent_message_chunk":
                        chunks.append(event["content"]["text"])
                packets=[]
                stamp_by_id={s.item_id:s for s in picked}
                turn_items=[stamp_by_id[f["identity"]["item_id"]] for f in facts]
                for n,fact in enumerate(facts,1):
                    ident=fact["identity"]["item_id"]
                    packets.append(dict(n=n,**fact,prior_failures=gaps[ident],static_cycle=cycle_hint(rows,ident)))
                prompt=(IDENTITY + "You are the original YonCode supervisor. Read only these already captured facts. "
                        "Do not use tools. Return a bare JSON array with no Markdown, one object per packet with n, "
                        "the exact identity object, route (evidence_gap, independent_review, or dependency_review), "
                        "and a short finding. Never approve, launch, retry, mutate or claim anything. "
                        "Unknown effects are unknown, not evidence of no write. For missing traces use evidence_gap only. "
                        "Repeated failures require new evidence "
                        "or a changed condition. A suspected cycle is advisory, not a release instruction. Data: "
                        +json.dumps(packets,ensure_ascii=False))
                with yoncode.open_workspace(Path(self.pool.workspace),permission="PLAN",ask_user=lambda _:None,
                                           before_spawn=lambda:before(turn_items),after_spawn=spawned) as session:
                    session.agent.ask=None
                    session.agent.timeout=120
                    print(f"YonCode idle readback {session.id} started ({model}) originals={len(facts)}",flush=True)
                    result=session.turn(prompt,on_update=observe)
                    returned=result.get("stopReason")=="end_turn"
                    reply=json.loads("".join(chunks)) if returned else None
                    return session.id,reply
            def rejected(stamp, reason):
                self.readback_backoff.reject(stamp)
                print("YonCode idle readback deferred: " + json.dumps(
                    dict(stamp.data(), reason=reason)), flush=True)
            result=run_batch(picked,still_idle=self.ready,authorized=live,reader=ledger_reader(self.store),
                propose=propose,rejected=rejected,persist=lambda stamp,data:journal(self.store,stamp,
                    dict(harness="yoncode",model=model_name,**data),
                    events=events,is_current=lambda con,s:self._current(con,cfg,s,events)))
            print("YonCode idle evidence batch: "+json.dumps(result),flush=True)
        except (TaskError, OSError, ValueError, sqlite3.Error) as error:
            health.error(str(error))
            gate.error(str(error))
            print("YonCode idle evidence batch held: "+type(error).__name__,flush=True)
        finally:
            gate.outcome(turn,health,returned)
            gate.finished(turn)
            with self.flow.lock:
                self.flow.probes.difference_update(s.item_id for s in picked)
            self.running.release()
            from return_signal import notify
            notify(self.flow.background.cursor)
