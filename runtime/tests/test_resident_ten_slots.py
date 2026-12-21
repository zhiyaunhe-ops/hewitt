"""Two waves across native DSH lanes; only the provider is a local fixture."""
from contextlib import closing
import json
import math
import os
from pathlib import Path
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "runtime"), str(ROOT / "dsh")]
try:
    from ledger_task_commands import build_normal_claim_handler
except ImportError:
    build_normal_claim_handler = None

OWNER = r"""
import json, os, pathlib, subprocess, sys, threading, time
from uuid import uuid4
sys.path[:0] = sys.argv[1:3]
import bridge
from process_identity import capture_process
from receipt_spool import ReceiptSpool, observed_return
from resident_dispatch import LeaseRenewal
base = pathlib.Path(sys.argv[4])

from dataclasses import replace
import ledger_capacity_release as settlement
from resident_dispatch import OrdinaryCommands
from resident_owner import ResidentOwner

def audit(phase, **data):
    if (base/"trace-capacity").exists():
        print("CAP_TRACE "+json.dumps({"phase":phase,"at":time.time(),**data}),file=sys.stderr,flush=True)

native_prepare=settlement.prepare_bound_capacity_observation
injected=set()
def traced_prepare(store,request,allowed):
    result=native_prepare(store,request,allowed)
    forced=base/"force-stale-request"
    if result is not None and forced.exists() and forced.read_text()==request and request not in injected:
        # Preserve the proof from the genuine exited child, then really commit
        # another exact attempt observation between preparation and writer CAS.
        # Fixture only: no production modules or business row mutation here.
        sql="UPDATE attempts SET usage=json_set(usage,'$.fixture_concurrent_observation',1) WHERE id=?"
        code=("import sqlite3,sys,time; c=sqlite3.connect(sys.argv[1]); c.execute('BEGIN IMMEDIATE'); "
              "c.execute(sys.argv[3],(sys.argv[2],)); time.sleep(.12); c.commit(); c.close()")
        subprocess.run([sys.executable,"-B","-c",code,str(store.db),request,sql],check=True,timeout=5)
        injected.add(request)
        audit("injected_attempt_drift",request=request)
    audit("prepare",request=request,proof=result is not None)
    return result
settlement.prepare_bound_capacity_observation=traced_prepare

native_handler=settlement.build_bound_capacity_release_handler
def traced_handler(*args,**kwargs):
    result=native_handler(*args,**kwargs)
    def audited_apply(con,authority,command):
        try:
            return result.apply(con,authority,command)
        except ValueError as error:
            reason=str(error)
            audit("apply_reject",request=command.params["request_id"],
                  reason=reason if reason=="Attempt changed after native capacity observation" else type(error).__name__)
            raise
    return replace(result,apply=audited_apply)
settlement.build_bound_capacity_release_handler=traced_handler

native_submit=OrdinaryCommands._submit
lost_claim_ack=base/"lost-claim-ack-target"
def traced_submit(self,cmd,wait):
    target=(cmd.kind=="normal_claim" and lost_claim_ack.exists()
        and lost_claim_ack.read_text()==cmd.item_id and not (base/"lost-claim-ack").exists())
    result=native_submit(self,cmd,2 if target else wait)
    if target and result.status=="committed" and (result.value or {}).get("disposition")=="claimed":
        from ledger_commands import CommandResult
        publish(base/"lost-claim-ack", {"item":cmd.item_id,"operation":cmd.operation_id,
            "generation":result.value["generation"],"owner_pid":os.getpid()})
        return CommandResult("pending",cmd.operation_id)
    if cmd.kind=="bound_capacity_release":
        audit("submit",request=cmd.params["request_id"],status=result.status,code=result.code)
    return result
OrdinaryCommands._submit=traced_submit

native_tick=ResidentOwner.settle_bound_capacity
def traced_tick(self):
    audit("tick",receipt_epoch=self.receipt_epoch.cursor())
    return native_tick(self)
ResidentOwner.settle_bound_capacity=traced_tick

def publish(path, body):
    tmp = path.with_suffix('.new')
    tmp.write_text(json.dumps(body), encoding='utf8')
    os.replace(tmp, path)

def fixture_turn(store, cfg, item):
    resident = cfg["_resident_owner"]
    assert item["_resident_normal"]
    renewal = LeaseRenewal(resident.normal, item, interval=.20, retry=.14)
    stop = threading.Event()
    thread = threading.Thread(target=renewal.run, args=(stop,), daemon=True)
    thread.start()
    try:
        request = resident.normal.attempt_start(item, timeout=12)
        renewal.bind(request["id"])
        session, ident = str(uuid4()), item["id"]
        doc_dir = base / "dsh-attempts" / request["id"]
        doc_dir.mkdir()
        metadata = {"request_id":request["id"],"item_id":ident,"generation":item["attempt"],
            "status":"preparing","artifact_dir":str(doc_dir),"provider":"yoncode",
            "provider_session_id":None,"process_id":None,"returncode":None,
            "terminal_receipt_scope":[item["key"]]}
        resident.normal.record_event(item, request["id"], metadata)
        metadata.update(status="starting", provider_invoked=True, launch_stage="invoke_committed")
        resident.normal.record_event(item, request["id"], metadata, invoke=True)
        code = "import sys; print('fixture-first-tool',flush=True);sys.stdin.readline()"
        with subprocess.Popen([sys.executable,"-B","-c",code], stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, text=True) as proc:
            cfg["_start_gate"].spawned(threading.current_thread())
            pacing_time[0] += 61
            cfg["_dispatch_wake"].signal()
            identity = capture_process(proc)
            assert identity
            metadata.update(status="running", provider_session_id=session,
                            process_id=proc.pid, process_identity=identity)
            resident.normal.record_event(item, request["id"], metadata)
            resident.normal.checkpoint(item, request["id"], {"request_id":request["id"]})
            publish(doc_dir / "run.json", metadata)
            tool = proc.stdout.readline().strip()
            publish(base / (ident + ".started"), {"id":ident,"request":request["id"],"sid":session,
                "pid":proc.pid,"tool":tool,"tool_at":time.time(),"owner_pid":os.getpid()})
            while not (base / (ident + ".exit")).exists():
                time.sleep(.03)
            proc.stdin.write("\n"); proc.stdin.flush()
            proc.wait(timeout=10)
            exited_at = time.time()
        receipt = {"format":"toolkit.return.v1","assignment_id":ident,
            "results":[{"key":item["key"],"outcome":"observed","evidence":{
                "source":"synthetic://fixture","summary":"isolated matching fixture","expected":10,"observed":10}}]}
        ReceiptSpool(store.db).write(observed_return(
            task_id=item["task_id"],item_id=ident,generation=item["attempt"],request_id=request["id"],
            claim_token=item["claim_token"],session_id=session,process_id=proc.pid,
            process_identity=identity,returncode=proc.returncode,stop_reason="end_turn",
            delivery_keys=[item["key"]],receipt=receipt))
        publish(base/(ident+".exit-witness"), {"exit":exited_at,"spooled":time.time()})
    finally:
        stop.set()
        thread.join()
# Synthetic provider: advance only the launch pacing clock. Real SQLite,
# child identities, lease deadlines, and refill timing use wall time.
import start_gate
real_gate = start_gate.StartGate
pacing_time = [0]
start_gate.StartGate = lambda binding: real_gate(binding, clock=lambda: pacing_time[0])
bridge.run_item = fixture_turn
bridge.call(sys.argv[3], "serve", {})
"""

ACTUAL_BRIDGE = r"""
import json, pathlib, subprocess, sys, threading, time
from types import SimpleNamespace
from uuid import uuid4
sys.path[:0] = sys.argv[1:3]
import bridge
base = pathlib.Path(sys.argv[4])
item_id = sys.argv[5]
lost = len(sys.argv) == 7 and sys.argv[6] == "lost-invoke-ack"
stop_before_attempt = len(sys.argv) == 7 and sys.argv[6] == "stop-before-attempt"

if lost:
    from resident_dispatch import LifecycleUnconfirmed, OrdinaryCommands
    original = OrdinaryCommands.record_event
    def lose_ack(self, *args, **kwargs):
        result = original(self, *args, **kwargs)
        if kwargs.get("invoke"):
            raise LifecycleUnconfirmed("Fixture drops already committed invoke acknowledgement")
        return result
    OrdinaryCommands.record_event = lose_ack
if stop_before_attempt:
    import work_handoff
    work_handoff.instructions = lambda *args, **kwargs: None

class Workspace:
    id = str(uuid4())
    def __enter__(self):
        code = "import sys;print('native-bridge-fixture-first-tool',flush=True);sys.stdin.readline()"
        self.child = subprocess.Popen([sys.executable, "-B", "-c", code], stdin=subprocess.PIPE,
                                      stdout=subprocess.PIPE, text=True)
        self.agent = SimpleNamespace(process=self.child)
        return self
    def __exit__(self, *exc):
        self.child.stdin.write("\n"); self.child.stdin.flush()
        self.child.wait(timeout=10)
        self.child.stdin.close(); self.child.stdout.close()
        self.agent.process = None
    def turn(self, prompt, on_update):
        first = self.child.stdout.readline().strip()
        on_update({"sessionUpdate":"tool_call","toolCallId":"fixture-tool-1",
                   "title":"Read isolated synthetic provider witness","status":"in_progress"})
        on_update({"sessionUpdate":"tool_call_update","toolCallId":"fixture-tool-1",
                   "status":"completed","content":[{"type":"text","text":first}]})
        receipt = {"format":"toolkit.return.v1","assignment_id":item_id,
                   "results":[{"key":"bridge-fixture","outcome":"observed","evidence":{
                       "source":"synthetic://local-tool","summary":first,"expected":True,"observed":True}}]}
        on_update({"sessionUpdate":"agent_message_chunk","content":{"text":json.dumps(receipt)}})
        (base/"provider-witness.json").write_text(json.dumps({"pid":self.child.pid,"sid":self.id,"tool":first}),
                                                encoding="utf8")
        return {"stopReason":"end_turn"}

def open_workspace(workspace,resume,permission):
    assert workspace == base and resume is None and permission == "ASK"
    return Workspace()
sys.modules["yoncode"] = SimpleNamespace(open_workspace=open_workspace)
cfg, store = bridge.load(sys.argv[3],resident_entry=True)
def on_start(owner):
    def wait_terminal():
        until = time.monotonic()+18
        while time.monotonic()<until:
            if lost:
                for path in (base/"dsh-attempts").glob("*/run.json"):
                    if json.loads(path.read_text(encoding="utf8")).get("invocation_acknowledgement") == "unconfirmed":
                        owner.request_exit()
                        return
            with store.read_snapshot() as con:
                row = con.execute("SELECT 1 FROM ledger_command_receipts "
                                  "WHERE kind=?", ("normal_prelaunch_cancel" if stop_before_attempt
                                                  else "yoncode-terminal-review-v1",)).fetchone()
            if row:
                break
            time.sleep(.10)
        owner.request_exit()
    threading.Thread(target=wait_terminal,daemon=True).start()
bridge.serve(cfg,store,on_resident_started=on_start)
"""


@unittest.skipUnless(os.name == "nt" and build_normal_claim_handler, "Windows and A typed commands required")
class ResidentTenSlotTests(unittest.TestCase):
    @staticmethod
    def sql(db, query, *params):
        with closing(sqlite3.connect(db, timeout=.25)) as con:
            return con.execute(query, params).fetchall()

    def wait(self, predicate, log, seconds=12):
        until = time.monotonic() + seconds
        while time.monotonic() < until:
            if predicate():
                return
            time.sleep(.05)
        self.fail(log.read_text(encoding="utf8", errors="replace"))

    def timing(self, db, wave, epoch, items, rows):
        samples = {"claim":[], "reservation":[], "first_tool":[]}
        for item in items:
            claim = self.sql(db, "SELECT at FROM events WHERE item_id=? AND action='claimed'", item)[0][0]
            start = self.sql(db, "SELECT started FROM attempts WHERE item_id=?", item)[0][0]
            tool = rows[item]["tool_at"]
            self.assertLessEqual(epoch, claim)
            self.assertLessEqual(claim, start)
            self.assertLessEqual(start, tool)
            for key, elapsed in (("claim",claim-epoch),("reservation",start-claim),("first_tool",tool-start)):
                samples[key].append(elapsed * 1000)
        print(f"isolated Windows {wave}: "+json.dumps({
            key: {"n":len(values),"p50_ms":round(statistics.median(values),1),
                  "p95_ms":round(sorted(values)[math.ceil(.95*len(values))-1],1),
                  "max_ms":round(max(values),1)}
            for key, values in samples.items()}, sort_keys=True), flush=True)

    def actual_bridge_fixture(self, directory, *, lost_ack=False, due_timer=False, stop_before_attempt=False):
        from routing import register_worker_scope
        from runtime import Store

        root = Path(directory).resolve()
        store = Store.bootstrap(root/"bridge.sqlite3")
        task = store.create_task("Bridge fixture", "Synthetic local provider only")["id"]
        cfg = {"db":str(store.db),"queue":task,"workspace":str(root),"launcher":str(root),
               "python":sys.executable,"resident_terminal_recovery":True,
               "resident_typed_ordinary":True,"yoncode_permission_mode":"ASK"}
        register_worker_scope(store,cfg)
        config = root/"binding.json"
        config.write_text(json.dumps(cfg),encoding="utf8")
        item = store.add_item(task,"bridge-fixture","Single synthetic provider",
                              resources=["fixture:bridge"])["id"]
        if due_timer:
            other = store.create_task("Unbound timer", "This host has no dispatch route for it")["id"]
            other_item = store.add_item(other, "unbound", "Unbound timer original")["id"]
            other_claim = store.claim(other,"fixture-timer-seed",item_key="unbound")
            store.defer(other_item,other_claim["claim_token"],{},"Fixture unbound wait",wake_at=time.time()+.10)
            claim = store.claim(task,"fixture-timer-seed",item_key="bridge-fixture")
            store.defer(item,claim["claim_token"],{},"Fixture scoped wait",wake_at=time.time()+.25)
        launch = [sys.executable,"-B","-c",ACTUAL_BRIDGE,str(ROOT/"dsh"),str(ROOT/"runtime"),
                  str(config),str(root),item]
        if lost_ack:
            launch.append("lost-invoke-ack")
        elif stop_before_attempt:
            launch.append("stop-before-attempt")
        child = subprocess.run(launch, text=True, capture_output=True, timeout=30)
        self.assertEqual(0, child.returncode, child.stderr)
        return root, store, item, child

    def test_actual_bridge_enters_mocked_sdk_with_real_process_and_records_one_return(self):
        with tempfile.TemporaryDirectory() as directory:
            root, store, item, child = self.actual_bridge_fixture(directory)
            self.assertTrue((root/"provider-witness.json").exists(), child.stderr)
            witness = json.loads((root/"provider-witness.json").read_text(encoding="utf8"))
            self.assertEqual("native-bridge-fixture-first-tool", witness["tool"])
            request, sid, detail = self.sql(store.db,"SELECT id,provider_session_id,detail FROM attempts WHERE item_id=?",
                                            item)[0]
            self.assertEqual(witness["sid"], sid)
            self.assertEqual(witness["pid"], json.loads(detail)["process_id"])
            state, evidence, cp = self.sql(store.db,"SELECT state,evidence,checkpoint FROM items WHERE id=?",item)[0]
            self.assertEqual(("needs_verification",None), (state,evidence))
            self.assertEqual(request, json.loads(cp)["request_id"])
            receipts = dict(self.sql(store.db,"SELECT kind,COUNT(*) FROM ledger_command_receipts GROUP BY kind"))
            self.assertEqual(1, receipts["normal_claim"])
            self.assertEqual(1, receipts["provider_attempt_start"])
            self.assertEqual(1, receipts["normal_invoke_boundary"])
            self.assertEqual(1, receipts["normal_attempt_finish"])
            self.assertEqual(1, receipts["normal_attempt_abandon"])
            self.assertEqual(1, receipts["normal_attempt_evidence"])
            self.assertEqual(1, receipts["yoncode-terminal-review-v1"])
            trace_receipt, = self.sql(store.db,"SELECT result FROM ledger_command_receipts "
                                      "WHERE kind='normal_attempt_evidence'")[0]
            self.assertNotIn("trace_path", json.loads(trace_receipt))
            self.assertEqual([(sid,1)], self.sql(store.db,
                 "SELECT session_id,tool_call_count FROM attempt_evidence WHERE item_id=?", item))

    def test_lost_native_invoke_ack_does_not_call_sdk_or_invent_a_no_launch_proof(self):
        with tempfile.TemporaryDirectory() as directory:
            root, store, item, child = self.actual_bridge_fixture(directory, lost_ack=True)
            self.assertIn("invocation boundary unconfirmed", child.stderr)
            self.assertFalse((root/"provider-witness.json").exists())
            request, detail = self.sql(store.db,"SELECT id,detail FROM attempts WHERE item_id=?",item)[0]
            recorded = json.loads(detail)
            self.assertIs(True, recorded["provider_invoked"])  # conservative boundary, not an SDK call
            run = json.loads((root/"dsh-attempts"/request/"run.json").read_text(encoding="utf8"))
            self.assertEqual(("unknown",None,"unconfirmed"),
                             (run["status"],run["provider_invoked"],run["invocation_acknowledgement"]))
            counts = dict(self.sql(store.db,"SELECT kind,COUNT(*) FROM ledger_command_receipts GROUP BY kind"))
            self.assertEqual(1, counts["normal_invoke_boundary"])
            self.assertNotIn("normal_attempt_finish", counts)
            self.assertNotIn("yoncode-terminal-review-v1", counts)
            self.assertEqual((1,"running"),self.sql(store.db,"SELECT attempt,state FROM items WHERE id=?",item)[0])
            self.assertNotEqual("released", self.sql(store.db,"SELECT state FROM provider_slots WHERE request_id=?",request)[0][0])

    def test_native_loop_wakes_only_its_scoped_due_timer_through_same_writer(self):
        with tempfile.TemporaryDirectory() as directory:
            root, store, item, child = self.actual_bridge_fixture(directory, due_timer=True)
            self.assertTrue((root/"provider-witness.json").exists(), child.stderr)
            self.assertEqual([(2,"needs_verification")], self.sql(store.db,
                "SELECT attempt,state FROM items WHERE id=?", item))
            self.assertEqual([("waiting",)], self.sql(store.db, "SELECT state FROM items WHERE key='unbound'"))
            self.assertEqual([(item,)], self.sql(store.db,"SELECT item_id FROM events WHERE action='timer_woke_item'"))
            self.assertTrue(self.sql(store.db,"SELECT 1 FROM ledger_command_receipts "
                                     "WHERE kind='task_scheduler_maintenance'"))

    def test_known_prelaunch_stop_releases_only_exact_unopened_reservation(self):
        with tempfile.TemporaryDirectory() as directory:
            root, store, item, child = self.actual_bridge_fixture(directory, stop_before_attempt=True)
            self.assertFalse((root/"provider-witness.json").exists(), child.stderr)
            self.assertEqual([], self.sql(store.db,"SELECT id FROM attempts"))
            self.assertEqual([("released",)], self.sql(store.db,
                "SELECT state FROM provider_slots WHERE item_id=?", item))
            self.assertEqual([(1, "needs_verification")], self.sql(store.db,
                "SELECT attempt,state FROM items WHERE id=?", item))
            self.assertEqual([(1,)], self.sql(store.db,"SELECT COUNT(*) FROM ledger_command_receipts "
                                                       "WHERE kind='normal_prelaunch_cancel'"))

    def test_immediate_witness_refresh_requires_same_bound_and_os_process_identity(self):
        from dataclasses import replace
        from ledger_capacity_release import BoundCapacityObservation
        from resident_dispatch import OrdinaryCommands
        run={"provider":"yoncode","process_id":500,"process_identity":"test-host:500:creation-a",
             "provider_session_id":"test-sid"}
        old=BoundCapacityObservation("task", "item", 3, "request", "old-digest", run,
                                     "local_process_exit", {"state":"exited","host":"test-host","identity":None})
        fresh=replace(old,attempt_digest="new-digest")
        check=OrdinaryCommands._same_exited_process_witness
        self.assertTrue(check(old,fresh))
        for changed in (old, replace(fresh,request_id="other-runtime"), replace(fresh,generation=4),
                        replace(fresh,mode="terminal_artifact"),replace(fresh,process_observation=None),
                        replace(fresh,process_observation={"state":"unknown","host":None,"identity":None}),
                        replace(fresh,process_observation={"state":"live","host":"test-host",
                                                           "identity":"test-host:500:creation-b"}),
                        replace(fresh,compact_run={**run,"process_identity":"test-host:500:creation-b"})):
            self.assertFalse(check(old,changed))

    def test_ten_real_local_children_heartbeat_contention_and_automatic_refill(self):
        self.check_ten_native_refill(force=False)

    def test_final_exit_with_stale_witness_refills_without_another_terminal_epoch(self):
        self.check_ten_native_refill(force=True)

    def check_ten_native_refill(self, *, force):
        from provider_capacity import set_limit
        from routing import register_worker_scope, resolve_scope
        from runtime import Store

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store = Store.bootstrap(root / "fixture.sqlite3")
            db = store.db
            with closing(sqlite3.connect(db)) as con:
                self.assertEqual(("wal",), con.execute("PRAGMA journal_mode=WAL").fetchone())
            task = store.create_task("Native resident fixture", "No real business operations")["id"]
            cfg = {"db":str(db),"queue":task,"workspace":str(root),"launcher":str(root),
                   "python":sys.executable,"resident_terminal_recovery":True,"resident_typed_ordinary":True}
            register_worker_scope(store, cfg)
            routed = []
            for tag in ("Native-W1", "Native-W2"):
                work = root/tag
                work.mkdir()
                routed.append(resolve_scope(store, cfg, {"workspace":str(work), "project_tag":tag},
                                            create=True)["queue"])
            cfg["resident_terminal_task_ids"] = routed
            queues = [task,*routed]
            config = root / "binding.json"
            config.write_text(json.dumps(cfg), encoding="utf8")
            with store.tx() as con:
                set_limit(con, 10)
            first = [store.add_item(queues[n%3],f"first-{n}","Independent one",resources=[f"fixture:{n}"])["id"]
                     for n in range(10)]
            # Drop one acknowledgment for the last original of a routed queue.
            (root/"lost-claim-ack-target").write_text(first[8], encoding="utf8")
            second = []
            ready = time.time()
            witness = root / "owner.log"
            launch = [sys.executable,"-B","-c",OWNER,str(ROOT/"dsh"),str(ROOT/"runtime"),str(config),str(root)]
            with witness.open("wb") as log, subprocess.Popen(launch,stdout=log,stderr=log) as owner:
                try:
                    try:
                        self.wait(lambda: all((root/(item+".started")).exists() for item in first), witness)
                    except AssertionError as exc:
                        missing = [item for item in first if not (root/(item+".started")).exists()]
                        rows = self.sql(db, "SELECT item_id,state,request_id FROM provider_slots")
                        raise AssertionError(f"{exc}\nMissing native starts: {missing}; seats: {rows}") from exc
                    delayed = json.loads((root/"lost-claim-ack").read_text(encoding="utf8"))
                    self.assertEqual((first[8], 1, owner.pid),
                                     (delayed["item"], delayed["generation"], delayed["owner_pid"]))
                    self.assertEqual((1,), self.sql(db, "SELECT count(*) FROM ledger_command_receipts "
                        "WHERE operation_id=? AND kind='normal_claim'",delayed["operation"])[0])
                    occupied = "SELECT COUNT(*) FROM provider_slots WHERE state!='released'"
                    self.assertEqual((10,), self.sql(db, occupied)[0])
                    self.assertEqual(10, len(list(root.glob("*.started"))))
                    # A real unmet dependency, not object metadata, remains a gate.
                    blocked = store.add_item(routed[1],"blocked","Depends on unaccepted prior result",
                                             depends_on=[first[2]], resources=["fixture:9"])["id"]
                    # Each independent replacement shares the final first-wave
                    # object's label. The force case admits nine while it is still running.
                    second = [store.add_item(queues[n%3],f"second-{n}","Independent two",
                                            resources=["fixture:9"])["id"] for n in range(10)]
                    code = ("import sqlite3,sys; c=sqlite3.connect(sys.argv[1]);c.execute('BEGIN IMMEDIATE');"
                            "print('locked',flush=True);sys.stdin.readline();c.commit()")
                    with subprocess.Popen([sys.executable,"-B","-c",code,str(db)],stdin=subprocess.PIPE,
                                          stdout=subprocess.PIPE,text=True) as locker:
                        self.assertEqual("locked", locker.stdout.readline().strip())
                        locked_at = time.monotonic()
                        try:
                            self.wait(lambda: "typed heartbeat delayed" in witness.read_text(
                                encoding="utf8",errors="replace"), witness)
                            self.assertEqual(10, len(list(root.glob("*.started"))))
                            self.assertEqual(10, len(self.sql(db,"SELECT id FROM attempts")))
                            time.sleep(.4)
                        finally:
                            locker.stdin.write("\n"); locker.stdin.flush(); locker.wait(timeout=5)
                    unlocked_at = time.monotonic()
                    self.wait(lambda: "typed heartbeat recovered" in witness.read_text(
                        encoding="utf8",errors="replace"), witness)
                    print(f"isolated physical writer held {unlocked_at-locked_at:.3f}s; "
                          f"heartbeat readback after unlock {time.monotonic()-unlocked_at:.3f}s", flush=True)
                    (root/"trace-capacity").touch()
                    refill = time.time()
                    release_hints = {}
                    for ident in (first[:-1] if force else first):
                        release_hints[ident] = time.time()
                        (root/(ident+".exit")).touch()
                    if force:
                        # Leave the last initial worker running until nine
                        # replacement tools prove previous terminal epochs
                        # drained. Then its own receipt is the final new hint.
                        self.wait(lambda: (sum((root/(i+".started")).exists() for i in second)==9
                            and self.sql(db,"SELECT COUNT(*) FROM ledger_command_receipts "
                                         "WHERE kind='yoncode-terminal-review-v1'")[0]==(9,)),
                            witness,seconds=20)
                        last = first[-1]
                        self.assertEqual(("running", 1), self.sql(db,
                            "SELECT state,attempt FROM items WHERE id=?", last)[0])
                        request=json.loads((root/(last+".started")).read_text(encoding="utf8"))["request"]
                        (root/"force-stale-request").write_text(request)
                        release_hints[last]=time.time()
                        (root/(last+".exit")).touch()
                    self.wait(lambda: all((root/(item+".started")).exists() for item in second),
                              witness, seconds=20)
                    self.assertFalse((root/(blocked+".started")).exists())
                    self.assertEqual((10,), self.sql(db, occupied)[0])
                    self.assertEqual((0,"pending"), self.sql(db,"SELECT attempt,state FROM items WHERE id=?",blocked)[0])
                    terminal = "SELECT result FROM ledger_command_receipts WHERE kind='yoncode-terminal-review-v1'"
                    self.assertEqual(10, len(self.sql(db,terminal)))
                    physical = [json.loads(row[0]) for row in self.sql(db,
                        "SELECT result FROM ledger_command_receipts WHERE kind='bound_capacity_release'")]
                    proven = [receipt for receipt in physical if receipt["released"]]
                    self.assertCountEqual(first, [receipt["item_id"] for receipt in proven])
                    self.assertEqual({"local_process_exit"}, {receipt["proof_type"] for receipt in proven})
                    attempts = dict(self.sql(db,"SELECT item_id,COUNT(*) FROM attempts GROUP BY item_id"))
                    self.assertEqual({ident:1 for ident in [*first,*second]}, attempts)
                    for original in first:
                        self.assertEqual(("needs_verification", 1), self.sql(db,
                            "SELECT state, attempt FROM items WHERE id=?", original)[0])
                    rows = {ident:json.loads((root/(ident+".started")).read_text(encoding="utf8"))
                            for ident in [*first,*second]}
                    self.assertEqual({owner.pid}, {v["owner_pid"] for v in rows.values()})
                    self.assertEqual({"fixture-first-tool"}, {v["tool"] for v in rows.values()})
                    for wave in (first, second):
                        self.assertEqual(10, len({rows[item]["pid"] for item in wave}))
                        self.assertEqual(10, len({rows[item]["sid"] for item in wave}))
                    self.timing(db,"initial",ready,first,rows)
                    self.timing(db,"refill",refill,second,rows)
                    committed = self.sql(db,"SELECT kind,committed_at,result FROM ledger_command_receipts "
                        "WHERE kind IN ('yoncode-terminal-review-v1','bound_capacity_release')")
                    reviews, releases = {}, {}
                    request_items=dict(self.sql(db,"SELECT id,item_id FROM attempts"))
                    for kind, at, value in committed:
                        data = json.loads(value)
                        if kind == "yoncode-terminal-review-v1":
                            reviews[request_items[data["request_id"]]] = at
                        elif data["released"]:
                            releases[data["item_id"]] = at
                    prior_exits = []
                    for ident in first:
                        local=json.loads((root/(ident+".exit-witness")).read_text(encoding="utf8"))
                        prior_exits.append((release_hints[ident],local["exit"],local["spooled"],
                                           reviews[ident],releases[ident]))
                    next_claims = sorted(self.sql(db,"SELECT at FROM events WHERE item_id=? AND action='claimed'",i)[0][0]
                                         for i in second)
                    def ms(seconds):
                        return round(seconds*1000,1)
                    all_capacity_trace=[json.loads(line[len("CAP_TRACE "):]) for line in witness.read_text(
                        encoding="utf8",errors="replace").splitlines() if line.startswith("CAP_TRACE ")]
                    worst=max(releases,key=releases.get)
                    worst_req=rows[worst]["request"]
                    print("WORST_CAPACITY_TRACE "+json.dumps([
                        {k:v for k,v in event.items() if k not in ("at","request")}
                        | {"since_epoch_ms":ms(event["at"]-refill)}
                        for event in all_capacity_trace
                        if event.get("request")==worst_req or event["phase"]=="tick"]),flush=True)
                    if force:
                        captured=[event for event in all_capacity_trace if event.get("request")==request]
                        self.assertEqual(1,sum(e["phase"]=="injected_attempt_drift" for e in captured))
                        rejected = next(e["at"] for e in captured if e["phase"]=="apply_reject" and
                            e["reason"]=="Attempt changed after native capacity observation")
                        epochs={e["receipt_epoch"] for e in all_capacity_trace if e["phase"]=="tick"
                                and rejected <= e["at"] <= next_claims[-1]}
                        self.assertEqual(1,len(epochs),"Tail was rescued by a different terminal receipt epoch")
                        self.assertEqual(1,sum(event["released"] and event["request_id"]==request for event in physical))
                        self.assertLess(next_claims[-1]-release_hints[last],3,
                            f"Final physical exit → next automatic claim: {next_claims[-1]-release_hints[last]:.3f}s")
                    # Do not let an early, non-releasing observation consume
                    # the last wake and strand one seat for the 10s idle scan.
                    self.assertLess(max(t[4]-t[3] for t in prior_exits), 5)
                    self.assertLess(max(claim-free for claim, free in
                                        zip(next_claims, sorted(releases.values()))), 5)
                    print("REFILL_PHASES "+json.dumps({
                        "hint_issue_ms":[ms(t[0]-refill) for t in prior_exits],
                        "hint_to_exited_ms":[ms(t[1]-t[0]) for t in prior_exits],
                        "exited_to_spooled_ms":[ms(t[2]-t[1]) for t in prior_exits],
                        "spooled_to_receipt_ms":[ms(t[3]-t[2]) for t in prior_exits],
                        "receipt_to_slot_release_ms":[ms(t[4]-t[3]) for t in prior_exits],
                        "slot_release_epoch_ms":[ms(t-refill) for t in sorted(releases.values())],
                        "next_claim_epoch_ms":[ms(t-refill) for t in next_claims],
                        "ordinal_released_slot_to_claim_ms":
                            [ms(c-r) for c,r in zip(next_claims,sorted(releases.values()))],
                    }),flush=True)
                    for ident in second:
                        (root/(ident+".exit")).touch()
                    self.wait(lambda: len(self.sql(db,terminal)) == 20, witness)
                finally:
                    for ident in [*first,*second]:
                        (root/(ident+".exit")).touch(exist_ok=True)
                    if owner.poll() is None:
                        owner.terminate()  # Only our fixture; child stdin closes.
                    owner.wait(timeout=10)
