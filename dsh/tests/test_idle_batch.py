"""Scope and model-launch invariants for the isolated idle supervisor contract."""
import json
import os
import subprocess
import sys
import time
import tempfile
from pathlib import Path
import unittest

from dispatch_health import Result, State
from idle_batch import Stamp, merge_route_results, business_wave_ready, run_batch
from idle_batch import journal, documented
from runtime import Store


EMPTY = {"one-shot": Result(State.IDLE,"one_shot_no_queued_snapshot"),
         "originals": Result(State.IDLE,"ordinary_no_eligible_routes")}


def allow(lanes=EMPTY, **override):
    return business_wave_ready(lanes, **{"capacity_safe":True, "no_pending_reservation":True,
                                        "snapshot_current":True, **override})


class CrossProcessWaveTest(unittest.TestCase):
    def test_grant_checks_live_producer_source_and_exact_ledger_revision(self):
        from idle_batch import WaveTicket

        with tempfile.TemporaryDirectory() as root:
            binding = Path(root) / "binding.json"
            binding.write_text('{"yoncode_idle_tool_batch":true}', encoding="utf-8")
            store = Store(Path(root) / "store.sqlite3")
            child_source = r"""
import sys
from dispatch_health import Result, State
from idle_batch import WaveTicket, ledger_seq
from runtime import Store
store = Store(sys.argv[1])
ticket = WaveTicket(sys.argv[2], clock=lambda: 50, source="fixture-producer")
wave = {"one-shot": Result(State.IDLE, "one_shot_no_queued_snapshot"),
        "originals": Result(State.IDLE, "ordinary_no_eligible_routes")}
ticket.publish(store, ledger_seq(store), wave, capacity_safe=True, no_pending_reservation=True)
sys.stdin.readline()
"""
            child = subprocess.Popen([sys.executable, "-c", child_source, str(store.db), str(binding)],
                                     stdin=subprocess.PIPE, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            try:
                proof = WaveTicket(binding, clock=lambda: 50, source="fixture-producer")
                until = time.monotonic() + 10
                while not proof.path.exists() and child.poll() is None and time.monotonic() < until:
                    time.sleep(0.02)
                self.assertTrue(proof.path.exists(), "The separate producer never published a grant")
                producer_pid = json.loads(proof.path.read_text(encoding="utf-8"))["pid"]
                self.assertEqual(child.pid, producer_pid)
                self.assertNotEqual(os.getpid(), producer_pid)
                self.assertEqual("ready", proof.status(store))
                other = WaveTicket(binding, clock=lambda: 50, source="wrong-producer")
                self.assertEqual("producer_source_mismatch", other.status(store))
                store.create_task("New work", "Advancing the ledger invalidates an old grant")
                self.assertEqual("snapshot_changed", proof.status(store))
                child.communicate(input=b"done\n", timeout=5)
                self.assertEqual(0, child.returncode)
                self.assertEqual("producer_not_current", proof.status(store))
            finally:
                if child.poll() is None:
                    child.terminate()
                    child.communicate(timeout=5)


class ReviewFairnessTest(unittest.TestCase):
    def test_continuous_single_reviews_give_batch_a_bounded_opportunity(self):
        from original_flow import ReviewTurns
        turns = ReviewTurns()
        for _ in range(3):
            self.assertFalse(turns.batch_due())
            turns.single_started()
        self.assertFalse(turns.batch_due(ordinary_continuation=True))
        self.assertTrue(turns.batch_due())
        # If gate refuses the batch, a single can still run and the batch
        # keeps its next opportunity instead of starting the count over.
        turns.single_started()
        self.assertTrue(turns.batch_due())
        turns.batch_started()
        self.assertFalse(turns.batch_due())


class OrdinaryWaveTest(unittest.TestCase):
    def test_review_only_churn_before_and_after_publication_is_not_ordinary_supply(self):
        from idle_batch import WaveTicket, ledger_seq
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            binding = root / "binding.json"
            binding.write_text('{"yoncode_idle_tool_batch":true}', encoding="utf-8")
            store = Store(root / "isolated.sqlite3")
            task = store.create_task("Review", "Fixture")
            now = [10]
            ticket = WaveTicket(binding, clock=lambda: now[0], source="fixture")
            begin = ledger_seq(store)
            with store.tx() as con:
                store.event(con, task["id"], None, "supervisor_flow", {"route":"review","phase":"active"})
            ticket.publish(store, begin, EMPTY, capacity_safe=True, no_pending_reservation=True)
            self.assertEqual("ready", ticket.status(store))
            with store.tx() as con:
                store.event(con, task["id"], None, "supervisor_flow", {"route":"verify","phase":"queued"})
                self.assertTrue(ticket.allows(store, snapshot=con))
            self.assertTrue(ticket.allows(store))
            with store.tx() as con:
                store.event(con, task["id"], None, "supervisor_flow", {"route":"continue","phase":"queued"})
                self.assertFalse(ticket.allows(store, snapshot=con))
            ticket.publish(store, begin, EMPTY, capacity_safe=True, no_pending_reservation=True)
            self.assertEqual("producer_ordinary_snapshot_changed", ticket.status(store))
            now[0] += 1
            ticket.publish(store, ledger_seq(store), EMPTY, capacity_safe=True, no_pending_reservation=False)
            self.assertEqual("ordinary_reservation_pending", ticket.status(store))
            ticket.publish(store, ledger_seq(store), EMPTY, capacity_safe=True, no_pending_reservation=True)
            self.assertTrue(ticket.allows(store))
            # A new ordinary item must revoke an otherwise valid grant, even
            # when the consumer is about to reserve under its own writer.
            store.create_task("Real ordinary arrival", "Must invalidate the old ticket")
            with store.tx() as con:
                self.assertEqual("snapshot_changed", ticket.status(store, snapshot=con))


    def test_synchronous_workbench_proves_no_supply(self):
        import sqlite3
        from idle_batch import synchronous_one_shot_result
        con = sqlite3.connect(":memory:")
        self.addCleanup(con.close)
        con.executescript("""
            CREATE TABLE provider_slots(state,item_id,generation,request_id);
            CREATE TABLE tasks(id, paused);
            CREATE TABLE items(id, task_id, attempt, state, claim_token, lease_until);
            CREATE TABLE provider_intents(item_id, task_id, expected_generation, state);
            INSERT INTO tasks VALUES(1,0);
            INSERT INTO items VALUES(2,1,1,'blocked',NULL,NULL);
            INSERT INTO provider_intents VALUES(2,1,1,'queued');
        """)
        self.assertEqual(synchronous_one_shot_result(con), EMPTY["one-shot"])
        con.execute("UPDATE items SET state='pending'")
        self.assertEqual(synchronous_one_shot_result(con).state, State.BLOCKED)
        con.execute("UPDATE provider_intents SET state='claiming'")
        self.assertEqual(synchronous_one_shot_result(con).state, State.BLOCKED)
        con.execute("UPDATE provider_intents SET state='claimed'")
        con.execute("INSERT INTO provider_slots VALUES('reserved',2,1,NULL)")
        self.assertEqual(synchronous_one_shot_result(con).state, State.BLOCKED)
        con.execute("UPDATE items SET state='needs_verification'")
        self.assertEqual(synchronous_one_shot_result(con), EMPTY["one-shot"])
        self.assertEqual(con.execute("SELECT state FROM provider_slots").fetchone()[0], "reserved")
        con.execute("UPDATE items SET attempt=2, state='running', claim_token='new', lease_until=123")
        self.assertEqual(synchronous_one_shot_result(con), EMPTY["one-shot"])
        con.execute("UPDATE provider_slots SET request_id='bound'")
        self.assertEqual(synchronous_one_shot_result(con).state, State.BLOCKED)
        con.execute("UPDATE provider_slots SET request_id=NULL, generation=2")
        self.assertEqual(synchronous_one_shot_result(con).state, State.BLOCKED)
        con.execute("UPDATE provider_slots SET generation=1")
        con.execute("UPDATE provider_slots SET state='starting'")
        self.assertEqual(synchronous_one_shot_result(con).state, State.BLOCKED)

    def test_typed_full_empty_gate(self):
        self.assertTrue(allow())
        self.assertFalse(allow({}))
        self.assertFalse(allow({"one-shot":EMPTY["one-shot"],"originals":False}))
        self.assertFalse(allow({"one-shot":EMPTY["one-shot"],"originals":Result(State.IDLE,"control_scan_completed")}))
        self.assertFalse(allow(no_pending_reservation=False))
        self.assertFalse(allow(snapshot_current=False))
        self.assertFalse(allow(capacity_safe=None))

    def test_busy_memory_login_and_new_business_are_not_empty(self):
        for observation in (Result(State.CONTENDED,"SQLITE_BUSY"), Result(State.UNAVAILABLE,"eligibility_unreported"),
                            Result(State.BLOCKED,"ordinary_capacity_full"), Result(State.DISPATCHED,"worker_thread_started"),
                            Result(State.BLOCKED,"yoncode_login_required"), Result(State.BLOCKED,"yoncode_start_spacing")):
            with self.subTest(observation=observation):
                self.assertFalse(allow({**EMPTY,"originals":observation}))
        for order in [(EMPTY["originals"],Result(State.CONTENDED,"SQLITE_BUSY")),
                      (Result(State.CONTENDED,"SQLITE_BUSY"),EMPTY["originals"])]:
            self.assertEqual(merge_route_results(order,complete=True).state, State.CONTENDED)
        self.assertEqual(merge_route_results([],complete=False).state, State.UNAVAILABLE)

    def test_known_stale_empty_does_not_inhibit_other_lanes(self):
        self.assertEqual(merge_route_results([],complete=True), EMPTY["originals"])
        self.assertTrue(allow({**EMPTY,"originals":
                              merge_route_results([Result(State.IDLE,"ordinary_no_eligible_snapshot")],complete=True)}))


class ReadbackBatchTest(unittest.TestCase):
    def test_batch_projection_sees_new_witness_launch_and_observation(self):
        from idle_batch import BatchEvents, invocation_bound, reserve_invocation
        events = BatchEvents()
        stamp = self.stamps[0]
        with self.store.read_snapshot() as con:
            self.assertFalse(documented(con, stamp, events))
        with self.store.tx() as con:
            self.store.event(con, stamp.task_id, stamp.item_id, "lease_expired", {})
            seq = con.execute("SELECT max(seq) FROM events").fetchone()[0]
        with self.store.read_snapshot() as con:
            events.refresh(con)
            self.assertEqual(events.witness[stamp.item_id], seq)
        current = lambda con, item: True
        self.assertTrue(reserve_invocation(self.store, [stamp], is_current=current,
                                           gate=lambda con: True, events=events))
        with self.store.read_snapshot() as con:
            self.assertTrue(invocation_bound(con, stamp, events))
        self.assertTrue(journal(self.store, stamp, {}, is_current=current, events=events))
        self.assertFalse(journal(self.store, stamp, {}, is_current=current, events=events))

    def test_new_evidence_reopens_only_readback_for_the_same_request_after_restart(self):
        from dataclasses import replace
        from idle_batch import invocation_bound, reserve_invocation

        old, sibling = self.stamps[:2]
        self.assertEqual(self.run_one([old])["observed"], 1)
        newer = replace(old, evidence_seq=old.evidence_seq + 100)
        self.active[old.identity()] = newer
        self.store = Store.open_existing(self.store.db)
        with self.store.read_snapshot() as con:
            self.assertTrue(documented(con, old))
            self.assertFalse(documented(con, newer))
        self.assertTrue(reserve_invocation(self.store, [newer], is_current=lambda con, s: True,
                                           gate=lambda con: True))
        with self.store.read_snapshot() as con:
            self.assertTrue(invocation_bound(con, newer))
        self.assertEqual(self.run_one([newer, sibling])["observed"], 2)
        self.assertEqual(self.run_one([newer, sibling])["observed"], 0)
        self.assertEqual(len(self.model), 2)
        self.assertTrue(all(i["state"] == "pending" and i["attempt"] == 0
                            for i in self.store.get_task(self.task)["items"]))

    def test_secondary_route_needs_both_no_candidates_and_no_recovery(self):
        from idle_batch import synchronous_original_empty
        with self.store.tx() as con:
            con.execute("CREATE TEMP TABLE dsh_recovery_dispatch(task_id,state)")
            self.assertFalse(synchronous_original_empty(self.store, con, self.task))
            con.execute("UPDATE items SET state='blocked' WHERE id=?", (self.items[0],))
            con.execute("UPDATE items SET deps=? WHERE id<>?", (json.dumps(self.items[:1]), self.items[0]))
            self.assertTrue(synchronous_original_empty(self.store, con, self.task))
            con.execute("INSERT INTO dsh_recovery_dispatch VALUES(?,'queued')", (self.task,))
            self.assertFalse(synchronous_original_empty(self.store, con, self.task))

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(Path(self.tmp.name)/"ledger.sqlite3")
        self.task = self.store.create_task("Idle scope","Read exact original evidence")["id"]
        self.items = [self.store.add_item(self.task,f"original-{i}",f"Original {i}")["id"] for i in range(9)]
        self.stamps = [Stamp(self.task,ident,1,f"req-{i}",10+i) for i, ident in enumerate(self.items)]
        self.active = {s.identity():s for s in self.stamps}
        self.calls = []
        self.model = []
        self.mutations = []
        self.ready = True

    def authorized(self, stamp):
        with self.store.read_snapshot() as con:
            return self.active.get(stamp.identity()) == stamp and not documented(con,stamp)

    def reader(self, name,args):
        self.calls.append((name,args))
        if name=="inspect_attempt":
            s=next(s for s in self.stamps if s.request_id==args["request_id"])
            return {"request_id":s.request_id,"item_id":s.item_id,"generation":s.generation,
                    "outcome":"unknown", "certainty":"unknown", "execution_terminal":None,
                    "provider_session_id":"sid-"+s.request_id}
        if name=="get_attempt_evidence":
            s=next(s for s in self.stamps if s.item_id==args["item_id"])
            return {"item_id":s.item_id,"attempts":[{"task_id":s.task_id,"item_id":s.item_id,"attempt":s.generation,
                                  "id":"another-trace-id","session_id":"sid-"+s.request_id,
                                  "trace_status":"captured", "events":[{"status":"completed","toolCallId":"tool"+s.request_id,
                                                                       "result":"source result"}]}]}
        raise AssertionError("An unapproved tool was requested")

    def propose(self,facts):
        self.model.append(facts)
        return "native-fixture-session", [{"n":n,"identity":row["identity"],"finding":"Result is still uncertain",
                                             "route":"evidence_gap"} for n,row in enumerate(facts,1)]

    def persist(self,s,data):
        self.mutations.append((s,data))
        return journal(self.store,s,data,is_current=lambda _,x:self.active.get(x.identity())==x)

    def run_one(self,stamps,**override):
        return run_batch(stamps,**dict({"still_idle":lambda:self.ready,"authorized":self.authorized,
            "reader":self.reader,"propose":self.propose,"persist":self.persist},**override))

    def test_one_six_item_batch_exact_receipts_then_restart_dedups(self):
        r=self.run_one([self.stamps[0],*self.stamps])
        self.assertEqual(r,{"status":"recorded","observed":6})
        self.assertEqual(len(self.model),1)
        self.assertEqual(len(self.calls),12)
        self.assertEqual(len(self.mutations),6)
        self.assertTrue(all(m[1]["route"]=="evidence_gap" and m[1]["tool_call_ids"] for m in self.mutations))
        self.store = Store.open_existing(self.store.db)
        self.assertEqual(self.run_one(self.stamps[:6])["status"],"no_exact_readback")
        self.assertEqual(len(self.model),1)
        self.assertTrue(all(i["state"]=="pending" and i["attempt"]==0 for i in self.store.get_task(self.task)["items"]))

    def test_normal_arrival_blocks_new_batch_and_rechecks_after_tools(self):
        self.ready=False
        self.assertEqual(self.run_one(self.stamps)["status"],"ordinary_priority_or_unconfirmed")
        self.assertEqual(self.calls,[])
        self.ready=True
        def receive(name,args):
            self.ready=False
            return self.reader(name,args)
        self.assertEqual(self.run_one(self.stamps,reader=receive)["status"],"deferred_before_model")
        self.assertEqual(self.model,[])
        self.assertEqual(self.mutations,[])

    def test_paused_protected_and_stale_items_are_not_sent(self):
        # The host authorization callback embodies current pause/claim/scope;
        # stale candidate input cannot override that result.
        for s in self.stamps[:3]:
            del self.active[s.identity()]
        self.run_one(self.stamps[:4])
        self.assertEqual([m[0] for m in self.mutations],self.stamps[3:4])

    def test_unknown_without_final_trace_can_only_record_a_gap(self):
        def interrupted(name,args):
            result = self.reader(name,args)
            if name == "inspect_attempt":
                result.update(known=False)
            else:
                result.update(available=False, attempts=[], attempt_filter=args["attempt"])
            return result
        def wrong_route(facts):
            sid, rows = self.propose(facts)
            rows[0]["route"] = "independent_review"
            return sid, rows
        self.assertEqual(self.run_one(self.stamps[:1], reader=interrupted, propose=wrong_route)["observed"], 0)
        self.assertEqual(self.run_one(self.stamps[:1], reader=interrupted)["observed"], 1)
        self.assertEqual(self.mutations[0][1]["trace_status"], "missing")

    def test_wrong_readback_or_wrong_model_identity_does_not_record(self):
        def mismatch(name,args):
            result=self.reader(name,args)
            if name=="inspect_attempt":
                result["generation"]+=1
            return result
        self.assertEqual(self.run_one(self.stamps[:1],reader=mismatch)["status"],"no_exact_readback")
        def malformed(facts):
            sid,rows=self.propose(facts)
            rows[0]["identity"]["generation"]+=1
            return sid,rows
        self.assertEqual(self.run_one(self.stamps[:1],propose=malformed)["status"],"stale_or_invalid_receipts")
        self.assertEqual(self.mutations,[])



class IdleReadbackBackoffTest(unittest.TestCase):
    def test_only_local_technical_wait_is_reopened_for_idle_facts(self):
        from idle_batch import idle_readback_scope
        covered = dict(technical=dict(status="technical_wait",target_harness="dsh"),
            delivered=dict(status="delivered",target_harness="codex"),
            foreign=dict(status="technical_wait",target_harness="codex"),
            uncertain=dict(status="uncertain",target_harness="dsh"),
            unadmitted=dict(status="technical_wait",target_harness="dsh"))
        inputs = {"technical","delivered","foreign","uncertain","fresh"}
        self.assertEqual(idle_readback_scope(inputs,covered), {"technical","fresh"})
        self.assertEqual(inputs-set(covered), {"fresh"})

    def test_no_session_frees_the_next_original_without_dispatch_or_write(self):
        from idle_batch import ReadbackBackoff, priority
        first = Stamp("task-1","item-1",1,"request-1",7)
        second = Stamp("task-2","item-2",1,"request-2",8)
        now, failures = [0], []
        backoff = ReadbackBackoff(lambda: now[0])
        def reader(tool, _):
            if tool == "inspect_attempt":
                return {k: first.data()[k] for k in ("item_id","generation","request_id")}
            return {"item_id": first.item_id, "attempts": []}
        def unexpected(*_):
            self.fail("No model, journal or business action without an exact readback")
        def rejected(stamp, reason):
            failures.append((stamp, reason))
            backoff.reject(stamp)
        result = run_batch([first], still_idle=lambda: True, authorized=lambda _: True,
            reader=reader, propose=unexpected, persist=unexpected, rejected=rejected)
        self.assertEqual(result["status"], "no_exact_readback")
        self.assertEqual(failures, [(first, "missing_execution_session")])
        self.assertEqual(priority(backoff.available([first,second]),{first.item_id: 20}), [second])
        now[0] = 30
        self.assertEqual(backoff.available([first,second]), [first,second])
        backoff.reject(first)
        now[0] = 60
        self.assertEqual(backoff.available([first,second]), [second])
        changed = Stamp(first.task_id,first.item_id,first.generation,first.request_id,9)
        self.assertEqual(backoff.available([changed,second]), [changed,second])


class ActualLedgerReadbackTest(unittest.TestCase):
    def test_bounded_readback_calls_actual_store_tools_and_never_retries(self):
        from idle_batch import ledger_reader, priority
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = Store(root / "isolated.sqlite3")
            task = store.create_task("Synthetic fixture","Read known file outputs")["id"]
            stamps = []
            for i in range(3):
                original = store.add_item(task,f"fixture-{i}",f"Original {i}")
                item = store.claim(task,"Synthetic-only executor",item_key=original["key"])
                attempt = store.attempt_start(item["id"],item["claim_token"],"fixture")
                sid = f"fake-session-{i}"
                store.attempt_event(attempt["id"],{"provider_session_id":sid})
                store.attempt_finish(attempt["id"],"unknown")
                store.abandon(item["id"],item["claim_token"],"Retain an unknown business write as read-only")
                path = root / f"fixture-{i}.trace"
                path.write_text(json.dumps({"status":"completed","toolCallId":f"synth-tool-{i}",
                    "kind":"tool_call","result":"Read exactly one synthetic original."}), encoding="utf-8")
                ev = store.record_attempt_evidence(item["id"],attempt=1,session_id=sid,adapter="fixture",
                    trace_status="captured",trace_path=str(path),tool_call_count=1)
                self.assertNotEqual(ev["id"],attempt["id"])
                with store.read_snapshot() as con:
                    cursor = con.execute("SELECT max(seq) FROM events").fetchone()[0]
                stamps.append(Stamp(task,item["id"],1,attempt["id"],cursor))
            exact_reader = ledger_reader(store)
            calls, model = [], []
            def read(name,args):
                calls.append((name,args))
                return exact_reader(name,args)
            def propose(facts):
                model.append(facts)
                return "fake-model-turn", [
                    {"n":i,"identity":entry["identity"],"route":"evidence_gap","finding":"Write still unknown."}
                    for i, entry in enumerate(facts,1)]
            before=store.get_task(task)
            ordered=priority(stamps,{stamps[2].item_id:17,stamps[1].item_id:4})
            self.assertEqual(ordered,[stamps[2],stamps[1],stamps[0]])
            result=run_batch(ordered,still_idle=lambda:True,authorized=lambda s:True,reader=read,
                propose=propose,persist=lambda stamp,data:journal(store,stamp,data,is_current=lambda *_:True))
            self.assertEqual(result,{"status":"recorded","observed":3})
            self.assertEqual(len(calls),6)
            self.assertEqual(len(model),1)
            self.assertTrue(all(x["readback"]["known"] is False and x["events"] for x in model[0]))
            after=store.get_task(task)
            self.assertEqual([(i["state"],i["attempt"]) for i in before["items"]],
                             [(i["state"],i["attempt"]) for i in after["items"]])
            self.assertEqual(len(store.list_attempts(task)),3)  # Zero replays or retakes.


class NativeWaveTicketTest(unittest.TestCase):
    def test_fresh_owner_empty_wave_is_only_grant(self):
        from idle_batch import WaveTicket, ledger_seq
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            binding=root/"host.json"
            binding.write_text('{"yoncode_idle_tool_batch":true}',encoding="utf-8")
            store=Store(root/"isolated.sqlite3")
            now=[200.0]
            process={"state":"live","identity":"fixture birth id"}
            ticket=WaveTicket(binding,clock=lambda:now[0],observe=lambda _:process)
            kwargs=dict(capacity_safe=True,no_pending_reservation=True)
            ticket.publish(store,ledger_seq(store),EMPTY,**kwargs)
            self.assertTrue(ticket.allows(store))
            process["identity"]="different process birth"
            self.assertFalse(ticket.allows(store))
            process["identity"]="fixture birth id"
            now[0]+=6
            self.assertFalse(ticket.allows(store))
            ticket.publish(store,ledger_seq(store),EMPTY,**kwargs)
            self.assertTrue(ticket.allows(store))
            store.create_task("New task","An ordinary eligibility input changed")
            self.assertFalse(ticket.allows(store))
            observed=dict(EMPTY, originals=Result(State.BLOCKED,"ordinary_exact_operation_pending"))
            ticket.publish(store,ledger_seq(store),observed,**kwargs)
            self.assertFalse(ticket.allows(store))
            ticket.publish(store,ledger_seq(store),EMPTY,**kwargs)
            self.assertTrue(ticket.allows(store))
            binding.write_text('{"yoncode_idle_tool_batch":false}',encoding="utf-8")
            self.assertFalse(ticket.allows(store))

    def test_invocation_boundary_dedups_only_same_evidence(self):
        from idle_batch import invocation_bound, reserve_invocation
        with tempfile.TemporaryDirectory() as tmp:
            db=Store(Path(tmp)/"isolation.sqlite3")
            t=db.create_task("Diagnostic","Never re-run business")["id"]
            item=db.add_item(t,"same-item","Repeated exact evidence")
            old=Stamp(t,item["id"],1,"request",3)
            fresh=Stamp(t,item["id"],1,"request",4)
            kwargs=dict(is_current=lambda *_:True,gate=lambda _:True)
            self.assertTrue(reserve_invocation(db,[old],**kwargs))
            db=Store.open_existing(db.db)
            self.assertFalse(reserve_invocation(db,[old],**kwargs))
            with db.read_snapshot() as con:
                self.assertTrue(invocation_bound(con,old))
                self.assertFalse(invocation_bound(con,fresh))
            self.assertTrue(reserve_invocation(db,[fresh],**kwargs))

    def test_fresh_wave_from_other_source_or_legacy_owner_is_not_authority(self):
        from idle_batch import WaveTicket, ledger_seq
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            binding=root/"bind.json"
            binding.write_text('{"yoncode_idle_tool_batch":true}',encoding="utf-8")
            store=Store(root/"isolated.sqlite3")
            now=[10.0]
            producer=WaveTicket(binding,clock=lambda:now[0],source="prior-source")
            producer.publish(store,ledger_seq(store),EMPTY,capacity_safe=True,no_pending_reservation=True)
            legacy=binding.with_suffix(".idle-batch-wave.json")
            self.assertFalse(legacy.exists())
            consumer=WaveTicket(binding,clock=lambda:now[0],source="candidate-source")
            self.assertEqual("producer_source_mismatch",consumer.status(store))
            data=json.loads(producer.path.read_text(encoding="utf8"))
            data.pop("protocol")
            data.pop("source")
            producer.path.write_text(json.dumps(data),encoding="utf8")
            self.assertEqual("producer_protocol_mismatch",consumer.status(store))
            self.assertFalse(consumer.allows(store))
            producer.path.replace(legacy)
            self.assertEqual("no_wave",consumer.status(store))  # Fresh legacy file is not opened.
            now[0]+=WaveTicket.TTL+1
            self.assertEqual("no_wave",consumer.status(store))
            legacy.replace(producer.path)  # Even if misplaced, expired legacy bytes aren't a grant.
            self.assertEqual("stale_wave",consumer.status(store))

    def test_static_cycle_is_advisory_and_does_not_follow_unrelated_scope(self):
        from native_idle_batch import cycle_hint
        rows={"a":dict(task_id="t",paused=0,state="waiting",deps='["b"]'),
              "b":dict(task_id="t",paused=0,state="waiting",deps='["a"]')}
        self.assertEqual(cycle_hint(rows,"a"),["a","b","a"])
        rows["b"]["task_id"]="different task"
        self.assertIsNone(cycle_hint(rows,"a"))
        rows["b"].update(task_id="t",paused=1)
        self.assertIsNone(cycle_hint(rows,"a"))



class NativeEntryTest(unittest.TestCase):
    @unittest.skipUnless(sys.platform == "win32", "Windows resident dispatch and return locks")
    def test_bridge_watcher_issues_one_native_readback_and_leaves_business_unclaimed(self):
        import io
        import time
        from contextlib import contextmanager, redirect_stdout
        from threading import Event, Thread
        from types import SimpleNamespace
        from unittest.mock import patch
        import bridge
        import provider_capacity
        from idle_batch import ACTION, START, WaveTicket, ledger_seq

        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp).resolve()
            store=Store(root/"watch-fixture.sqlite3")
            task=store.create_task("Synthetic native","Reconcile an exact terminal observation")["id"]
            store.task_classify(task,project_tag="SAMPLE-Private")
            with store.tx() as con:
                provider_capacity.set_policy(con,"memory",con.execute(
                    "SELECT max_active FROM provider_limits WHERE provider='yoncode'").fetchone()[0])
            item=store.add_item(task,"returned","Synthetic terminal result")
            claim=store.claim(task,"original-fixture-worker",item_key=item["key"])
            req=store.attempt_start(item["id"],claim["claim_token"],"fixture")
            sid="original-fixture-sid"
            store.attempt_event(req["id"],dict(provider_session_id=sid))
            store.attempt_finish(req["id"],"unknown")
            store.abandon(item["id"],claim["claim_token"],"Keep unknown fixture effect")
            trace=root/"original-trace.jsonl"
            trace.write_text(json.dumps(dict(kind="tool_call",status="completed",toolCallId="fixture-read",
                 result="Fixture statement about this exact original request."))+"\n",encoding="utf8")
            store.record_attempt_evidence(item["id"],attempt=1,session_id=sid,adapter="fixture",
                trace_status="captured",trace_path=str(trace),tool_call_count=1)
            pending=store.add_item(task,"fresh-pending","An ordinary item, no execution to review")
            binding=root/"bind.json"
            route=dict(target_id="workspace:"+str(root),cursor=str(root/"return.cursor"))
            config=dict(yoncode_idle_tool_batch=True,yoncode_screen=True,workspace=str(root),
                launcher=str(root),python=sys.executable,queue=task,db=str(store.db),sample_return_wake=route,
                resident_terminal_recovery=True,resident_dispatch_lanes=["ordinary"],idle_review_queues=[task],
                supervisor_execution=dict(harness="yoncode",model="fixture-model"))
            binding.write_text(json.dumps(config),encoding="utf8")
            ticket=WaveTicket(binding)
            rounds=[]
            issued=[]
            started=Event()
            capacity_held=Event()
            healthy=[False]
            owned=[]
            failures=[]
            def sample(_):
                return {"available_mb":8192,"commit_free_mb":65536 if healthy[0] else 8192}
            real_one_shot=bridge.dispatch_one_shot
            def observe_one_shot(*args):
                result=real_one_shot(*args)
                if isinstance(result,Result) and result.reason=="low_commit_memory":
                    capacity_held.set()
                return result
            def ready(owner):
                owned.append(owner)
                started.set()
            def scanner():
                try:
                    cfg,native_store=bridge.load(binding,resident_entry=True)
                    bridge.serve(cfg,native_store,on_resident_started=ready)
                except Exception as exc:
                    failures.append(exc)
                    started.set()
            producer=Thread(target=scanner,daemon=True)
            @contextmanager
            def open_workspace(_root,**options):
                self.assertEqual("PLAN",options["permission"])
                options["before_spawn"]()
                def turn(prompt,on_update):
                    packet,=json.loads(prompt.split(" Data: ",1)[1])
                    self.assertEqual(item["id"],packet["identity"]["item_id"])
                    self.assertEqual(req["id"],packet["identity"]["request_id"])
                    self.assertEqual("fixture-read",packet["events"][0]["tool"])
                    issued.append(packet["identity"])
                    on_update(dict(sessionUpdate="agent_message_chunk",content=dict(text=json.dumps([
                        dict(n=1,identity=packet["identity"],route="evidence_gap",finding="Effect remains unknown.")]))))
                    return {"stopReason":"end_turn"}
                yield SimpleNamespace(id="fixture-review-sid",agent=SimpleNamespace(),turn=turn)
            @contextmanager
            def listen(_cursor):
                def step(_):
                    rounds.append(ledger_seq(store))
                    if len(rounds) == 10:
                        raise StopIteration
                    # A real ordinary candidate must take priority. Leave the
                    # pending item present, but dependency-held on the original.
                    if len(rounds)==1:
                        with store.tx() as con:
                            self.assertFalse(issued)
                            from idle_batch import synchronous_original_empty
                            self.assertFalse(synchronous_original_empty(store,con,task))
                            con.execute("UPDATE items SET deps=? WHERE id=?",(json.dumps([item["id"]]),pending["id"]))
                        producer.start()
                        self.assertTrue(started.wait(8),"Fixture dispatcher did not start")
                        self.assertTrue(capacity_held.wait(8),"Scanner did not quarantine low commit capacity")
                        self.assertFalse(failures)
                        self.assertFalse(ticket.allows(store))
                        self.assertFalse(issued)
                        healthy[0]=True
                    if len(rounds)==3:
                        deadline=time.monotonic()+3
                        while time.monotonic()<deadline:
                            with store.read_snapshot() as con:
                                if con.execute("SELECT 1 FROM events WHERE action=?",(ACTION,)).fetchone():
                                    break
                            time.sleep(.02)
                    deadline=time.monotonic()+6
                    while time.monotonic()<deadline and not ticket.allows(store) and not failures:
                        owned[0].dispatch_wake.signal()
                        time.sleep(.05)
                    self.assertFalse(failures)
                    self.assertTrue(ticket.allows(store),ticket.status(store))
                yield step
            out=io.StringIO()
            sdk=SimpleNamespace(open_workspace=open_workspace)
            with patch("return_signal.listener",listen), patch("yoncode_screen.Pool.start"), \
                 patch("supervisor_execution.registered_sdk",return_value=(sdk,"fixture-model")), \
                 patch("scheduler_pool._memory_observation",side_effect=sample), \
                 patch("bridge.dispatch_one_shot",side_effect=observe_one_shot), \
                 patch("start_gate.CpuPressure.saturated",return_value=False), redirect_stdout(out):
                try:
                    with self.assertRaises(StopIteration):
                        bridge.call(binding,"sample_return_wake",{})
                finally:
                    if owned:
                        owned[0].request_exit()
                    if producer.ident:
                        producer.join(10)
                    self.assertFalse(producer.is_alive(),"Isolated fixture dispatcher did not exit")
            output=out.getvalue()
            self.assertEqual(1,len(issued),output)
            self.assertIn("readback_thread_started",output)
            self.assertIn("no_actionable_evidence",output)
            self.assertEqual(rounds[-3:],[rounds[-1]]*3,"Unchanged evidence must not append further events")
            with store.read_snapshot() as con:
                events={a:json.loads(data) for a,data in con.execute(
                    "SELECT action,data FROM events WHERE action IN (?,?)",(START,ACTION))}
                self.assertEqual(2,con.execute("SELECT count(*) FROM events WHERE action IN (?,?)",
                                               (START,ACTION)).fetchone()[0])
                self.assertEqual(issued[0],events[START])
                self.assertEqual(issued[0],events[ACTION]["identity"])
                self.assertEqual("fixture-review-sid",events[ACTION]["session"])
                self.assertEqual(["fixture-read"],events[ACTION]["tool_call_ids"])
                for ident,state,attempt in ((item["id"],"needs_verification",1),(pending["id"],"pending",0)):
                    row=store.row(con,"items",ident)
                    self.assertEqual((row["state"],row["attempt"],row["claim_token"]),(state,attempt,None))
                self.assertEqual(1,con.execute("SELECT count(*) FROM attempts").fetchone()[0])
    def test_original_native_wrapper_runs_one_plan_with_real_ledger_tools(self):
        from collections import Counter
        from dataclasses import replace
        from contextlib import contextmanager
        from threading import Lock
        from types import SimpleNamespace
        from unittest.mock import patch
        from idle_batch import WaveTicket, ledger_seq, invocation_bound
        from native_idle_batch import NativeIdleBatch
        from start_gate import StartGate

        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp).resolve()
            store=Store(root/"fixture.sqlite3")
            task=store.create_task("Synthetic native","Observe existing exact receipts")["id"]
            store.task_classify(task,project_tag="SAMPLE-Private")
            binding=root/"bind.json"
            config=dict(yoncode_idle_tool_batch=True,workspace=str(root),launcher=str(root),queue=task,
                        db=str(store.db),sample_return_wake=dict(target_id="workspace:"+str(root)),
                        supervisor_execution=dict(harness="yoncode",model="yongpt/deepseek/deepseek-flash"))
            binding.write_text(json.dumps(config),encoding="utf-8")
            cfg=dict(config,_binding_file=str(binding))
            stamps, rows = [], {}
            for i in range(2):
                original=store.add_item(task,f"item-{i}",f"Item {i}")
                claim=store.claim(task,"fixture tool reader",item_key=original["key"])
                request=store.attempt_start(original["id"],claim["claim_token"],"fixture")
                sid=f"fixture-sid-{i}"
                store.attempt_event(request["id"],dict(provider_session_id=sid))
                store.attempt_finish(request["id"],"unknown")
                store.abandon(original["id"],claim["claim_token"],"Keep uncertain fixture business effect")
                trace=root/f"trace-{i}.jsonl"
                trace.write_text(json.dumps(dict(status="completed",kind="tool_call",toolCallId=f"tool-{i}",
                    result="Synthetic readback against the original recorded request.")),encoding="utf-8")
                store.record_attempt_evidence(original["id"],attempt=1,session_id=sid,adapter="fixture",
                    trace_status="captured",trace_path=str(trace),tool_call_count=1)
                with store.read_snapshot() as con:
                    row=dict(store.row(con,"items",original["id"]))
                    rows[original["id"]]=dict(row,paused=0)
                stamps.append(Stamp(task,original["id"],1,request["id"],ledger_seq(store)))
            ticket=WaveTicket(binding)
            ticket.publish(store,ledger_seq(store),EMPTY,capacity_safe=True,no_pending_reservation=True)
            self.assertTrue(ticket.allows(store))
            g=StartGate(binding,notify=lambda:False)
            flow=SimpleNamespace(store=store,binding=binding,pool=SimpleNamespace(launcher=str(root),
                binding=binding,workspace=str(root),gate=g),lock=Lock(),probes={s.item_id for s in stamps},
                background=SimpleNamespace(cursor=root/"cursor"))
            wrapper=NativeIdleBatch(flow)
            wrapper.ticket=ticket
            calls=[]
            agent=SimpleNamespace(ask=None,timeout=30)
            def turn(prompt,on_update):
                packets=json.loads(prompt.split(" Data: ",1)[1])
                calls.append(packets)
                self.assertEqual(len(packets), 2 if len(calls) == 1 else 1)
                self.assertTrue(all(len(p["events"]) == 1 for p in packets))
                on_update({"sessionUpdate":"agent_message_chunk","content":{"text":json.dumps([
                    dict(n=p["n"],identity=p["identity"],route="evidence_gap",finding="Still unknown.")
                    for p in packets])}})
                return {"stopReason":"end_turn"}
            @contextmanager
            def open_workspace(_root,**options):
                self.assertEqual(options["permission"],"PLAN")
                options["before_spawn"]()
                yield SimpleNamespace(id="native-fixture-sid",agent=agent,turn=turn)
            wrapper.running.acquire()
            with patch("original_flow.scope_ok",return_value=True), patch("provider_capacity.memory_mode",return_value=True), \
                 patch("provider_capacity.can_reserve",return_value=True), patch("supervisor_execution.registered_sdk",
                    return_value=(SimpleNamespace(open_workspace=open_workspace),"yongpt/deepseek/deepseek-flash")), \
                 patch("return_signal.notify"), patch.object(g,"pressure",None):
                wrapper.run(cfg,stamps,rows,Counter({stamps[0].item_id:17}))
                # Same original/generation/request, but a genuinely later
                # durable witness arrived after the first supervisor result.
                with store.tx() as con:
                    store.event(con, task, stamps[0].item_id, "checkpoint", {"fixture": "new evidence"})
                newer = replace(stamps[0], evidence_seq=ledger_seq(store))
                ticket.publish(store, ledger_seq(store), EMPTY, capacity_safe=False, no_pending_reservation=True)
                ticket.publish(store, ledger_seq(store), EMPTY, capacity_safe=True, no_pending_reservation=True)
                wrapper.running.acquire()
                wrapper.run(cfg,[newer],rows,Counter())
            self.assertEqual(len(calls),2)
            self.assertEqual(calls[1][0]["identity"], newer.data())
            with store.read_snapshot() as con:
                self.assertTrue(documented(con, newer))
                for item in stamps:
                    self.assertTrue(documented(con,item))
                    self.assertTrue(invocation_bound(con,item))
                    self.assertEqual(store.row(con,"items",item.item_id)["state"],"needs_verification")
                self.assertEqual(con.execute("SELECT count(*) FROM attempts").fetchone()[0],2)
            self.assertFalse(wrapper.running.locked())
