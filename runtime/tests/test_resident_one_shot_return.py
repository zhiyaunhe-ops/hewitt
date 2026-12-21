"""Windows owner test: an exact Workbench one-shot returns to its original."""
from contextlib import ExitStack, closing, contextmanager
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest

import test_ledger_terminal_ingest_integration as terminal_fixture

ROOT = Path(__file__).resolve().parents[2]

OWNER = r"""
import json, pathlib, sqlite3, subprocess, sys, threading, time
from types import SimpleNamespace
from uuid import uuid4
sys.path[:0] = sys.argv[1:3]
import bridge
from ledger_connections import write_transaction
from runtime import Store
root, item_id, item_key = pathlib.Path(sys.argv[4]), sys.argv[5], sys.argv[6]

def wait_for(marker):
    deadline = time.monotonic()+12
    while not (root/marker).exists() and time.monotonic()<deadline:
        time.sleep(.02)
    if not (root/marker).exists():
        raise RuntimeError("Missing isolated fixture marker "+marker)

class Workspace:
    id = str(uuid4())
    def __enter__(self):
        code = "import sys;print('fixture-one-shot-tool',flush=True);sys.stdin.readline()"
        self.child = subprocess.Popen([sys.executable,"-B","-c",code], stdin=subprocess.PIPE,
                                      stdout=subprocess.PIPE,text=True)
        self.agent = SimpleNamespace(process=self.child)
        return self
    def __exit__(self, *exc):
        self.child.stdin.write("\n");self.child.stdin.flush()
        self.child.wait(timeout=10)
        self.child.stdin.close();self.child.stdout.close()
        self.agent.process = None
    def turn(self, prompt, on_update):
        if cfg.get("resident_typed_ordinary"):
            wait_ledger("one_shot_active_heartbeat")
        tool = self.child.stdout.readline().strip()
        with (root/"provider-once.json").open("x",encoding="utf8") as stream:
            json.dump({"tool":tool,"pid":self.child.pid,"session":self.id},stream)
        receipt = {"format":"toolkit.return.v1","assignment_id":item_id,"results":[{
            "key":item_key,"outcome":"observed","evidence":{
            "source":"fixture://authorized-scope","summary":tool,"expected":True,"observed":True}}]}
        on_update({"sessionUpdate":"agent_message_chunk","content":{"text":json.dumps(receipt)}})
        return {"stopReason":"end_turn"}

def open_workspace(workspace,resume,permission):
    assert workspace == root and resume is None and permission == "ASK"
    return Workspace()
sys.modules["yoncode"] = SimpleNamespace(open_workspace=open_workspace)

legacy_evidence=Store.record_attempt_evidence
def hold_compatibility_checkpoint(self, ident, **kw):
    # Reproduce a real Windows writer interrupt after the old SDK/physical
    # cleanup but before the original compatibility checkpoint writes.
    if ident == item_id and not (root/"pause-before-invoke").exists():
        (root/"compatibility-postturn").touch(exist_ok=True)
        wait_for("fixture-writer-held")
        with write_transaction(self.db, timeout=.06):
            pass
    return legacy_evidence(self, ident, **kw)
Store.record_attempt_evidence=hold_compatibility_checkpoint

cfg, store = bridge.load(sys.argv[3],resident_entry=True)
if cfg.get("resident_typed_ordinary"):
    import resident_dispatch
    from resident_one_shot import OneShotTurn
    NativeLease=resident_dispatch.LeaseRenewal
    class FixtureLease(NativeLease):
        def __init__(self, normal, item):
            super().__init__(normal,item,interval=.08,retry=.04)
    resident_dispatch.LeaseRenewal=FixtureLease
    def wait_ledger(kind):
        deadline=time.monotonic()+7
        while time.monotonic()<deadline:
            with sqlite3.connect(store.db,timeout=.3) as con:
                if con.execute("SELECT 1 FROM ledger_command_receipts WHERE kind=?",(kind,)).fetchone():
                    return
            time.sleep(.02)
        raise RuntimeError("Missing fixture exact phase "+kind)
    attempt_start=OneShotTurn.attempt_start
    def hold_reserved_then_register(self,item):
        wait_ledger("one_shot_reserved_heartbeat")
        return attempt_start(self,item)
    OneShotTurn.attempt_start=hold_reserved_then_register
    record_event=OneShotTurn.record_event
    def observe_policy_gate(self,item,request,event,*,invoke=False):
        result=record_event(self,item,request,event,invoke=invoke)
        if event.get("record_stage")=="prelaunch_policy_metadata" and (root/"pause-before-invoke").exists():
            (root/"policy-recorded").touch()
            wait_for("original-paused")
        return result
    OneShotTurn.record_event=observe_policy_gate
    wait_result=OneShotTurn._wait
    def lose_invocation_ack(self, cmd, stage):
        result=wait_result(self,cmd,stage)
        if cmd.kind=="one_shot_invoke_boundary" and (root/"simulate-lost-invoke-ack").exists():
            raise resident_dispatch.LifecycleUnconfirmed("Fixture suppresses exact invoke ack after commit")
        return result
    OneShotTurn._wait=lose_invocation_ack
dispatch_one_shot=bridge.dispatch_one_shot
def observed_one_shot(*args):
    value=dispatch_one_shot(*args)
    if reason := getattr(value,"reason",None):
        (root/reason).touch(exist_ok=True)
    return value
bridge.dispatch_one_shot=observed_one_shot
def on_start(owner):
    def observe():
        before = owner.receipt_epoch.cursor()
        if owner.receipt_epoch.wait(before,14):
            # Readers may observe file creation before write_text finishes on
            # Windows. Publish the complete synchronous PID marker atomically.
            ready=root/"native-receipt-wake.tmp"
            ready.write_text(str(owner.identity["pid"]),encoding="ascii")
            ready.replace(root/"native-receipt-wake")
    def shutdown():
        sys.stdin.readline()
        owner.request_exit()
    threading.Thread(target=observe,daemon=True).start()
    threading.Thread(target=shutdown,daemon=True).start()
bridge.serve(cfg,store,on_resident_started=on_start)
"""


@unittest.skipUnless(os.name == "nt" and terminal_fixture.LedgerCommandExecutor,
                     "Real Windows SQLite/owner fixture")
class ResidentOneShotReturnTests(unittest.TestCase):
    @staticmethod
    def rows(db, sql, *params):
        with closing(sqlite3.connect(db, timeout=1)) as c:
            return c.execute(sql, params).fetchall()

    def await_(self, pred, log, limit=10):
        until = time.monotonic()+limit
        while time.monotonic() < until:
            if pred():
                return
            time.sleep(.04)
        self.fail(log.read_text(encoding="utf8",errors="replace"))

    @contextmanager
    def owner(self, root, config, item):
        log = root/"resident.log"
        launch = [sys.executable,"-B","-c",OWNER,str(ROOT/"dsh"),str(ROOT/"runtime"),
                  str(config),str(root),item["id"],item["key"]]
        with log.open("wb") as log_out, subprocess.Popen(launch,stdout=log_out,stderr=log_out,
                                                        stdin=subprocess.PIPE) as owner:
            try:
                yield owner,log
            finally:
                if owner.poll() is None:
                    owner.stdin.write(b"\n"); owner.stdin.flush()
                owner.wait(timeout=15)

    @contextmanager
    def lock_writer(self, db, *, rebind_queue=""):
        code = r"""
import sqlite3,sys
c=sqlite3.connect(sys.argv[1]); c.execute('BEGIN IMMEDIATE')
print('held',flush=True); sys.stdin.readline()
if sys.argv[2]:
    c.execute("UPDATE dsh_provider_routes SET scope=json_set(scope,'$.workspace','fixture-rebound') "
              "WHERE queue_id=?",(sys.argv[2],))
c.commit(); c.close()
"""
        with subprocess.Popen([sys.executable,"-B","-c",code,str(db),rebind_queue],stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE,text=True) as child:
            self.assertEqual("held",child.stdout.readline().strip())
            try:
                yield
            finally:
                child.stdin.write("\n");child.stdin.flush()
                self.assertEqual(0,child.wait(timeout=5))

    def prepare(self, root, *, typed_ordinary=False, permission="ASK"):
        from routing import register_worker_scope
        from runtime import Store
        from workbench import Workbench
        store = Store.bootstrap(root/"isolated.sqlite3")
        with closing(sqlite3.connect(store.db)) as con:
            self.assertEqual(("wal",),con.execute("PRAGMA journal_mode=WAL").fetchone())
        queue = store.create_task("Resident authorized route","Isolated test")["id"]
        original = Workbench(store).act("create",{"title":"Workbench original outside queue",
                                                  "goal":"Read an isolated fixture only"})["task"]["id"]
        self.assertNotEqual(queue,original)
        store.configure_task(original,enabled=False)
        item, = store.get_task(original)["items"]
        store.set_resources(item["id"],["fixture:exclusive-one-shot"])
        cfg = {"db":str(store.db),"queue":queue,"workspace":str(root),
               "launcher":str(root),"python":sys.executable,"resident_terminal_recovery":True,
               "yoncode_permission_mode":permission}
        if typed_ordinary:
            cfg["resident_typed_ordinary"] = True
        register_worker_scope(store,cfg)
        config = root/"binding.json"
        config.write_text(json.dumps(cfg),encoding="utf8")
        result = store._queue_provider_intent(item_id=item["id"],request_key="isolated-one-shot",
                    provider="yoncode",expected_generation=0,workspace=str(root),queue_id=queue,
                    project_tag=None,authorization="fixture-only",authorization_expires=None,
                    objective="Read the one local fixture",criteria="Report the actual fixture output",
                    permission_mode=permission)
        return store,config,queue,item,result["route"]["id"]

    def run_turn(self, root, store, config, item, *, rebind_queue="", contend_admission=False):
        with ExitStack() as cleanup:
            writer = cleanup.enter_context(ExitStack())
            if contend_admission:
                # Before starting the process, hold an actual SQLite writer.
                writer.enter_context(self.lock_writer(store.db))
            owner,log = cleanup.enter_context(self.owner(root,config,item))
            if contend_admission:
                self.await_(lambda:(root/"one_shot_writer_contended").is_file(),log)
                self.assertFalse((root/"provider-once.json").exists())
                self.assertEqual([],self.rows(store.db,"SELECT id FROM attempts"))
                writer.close()  # Same resident resumes without another submitter.
            self.await_(lambda:(root/"compatibility-postturn").is_file(),log)
            self.assertTrue((root/"provider-once.json").is_file())
            with self.lock_writer(store.db, rebind_queue=rebind_queue):
                # The old non-typed checkpoint genuinely cannot obtain the OS
                # writer. The same resident owner will handle only its return.
                (root/"fixture-writer-held").touch()
                (detail,) = self.rows(store.db,"SELECT detail FROM attempts WHERE item_id=?",item["id"])[0]
                run_json = Path(json.loads(detail)["artifact_dir"])/"run.json"
                self.await_(lambda:json.loads(run_json.read_text(encoding="utf8")).get(
                                "return_recording")=="unconfirmed",log)
                (current,) = self.rows(store.db,"SELECT state FROM items WHERE id=?",item["id"])[0]
                self.assertEqual("running",current)
            if rebind_queue:
                self.await_(lambda:"terminal_receipt_requires_audit" in log.read_text(
                        encoding="utf8",errors="replace"),log)
                self.assertFalse((root/"native-receipt-wake").exists())
            else:
                self.await_(lambda:(root/"native-receipt-wake").is_file(),log)
                self.assertEqual(owner.pid,int((root/"native-receipt-wake").read_text()))

    def check_exact_cross_queue(self, *, typed_ordinary, ordinary_only=False):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name).resolve()
            store,config,queue,item,intent = self.prepare(root,typed_ordinary=typed_ordinary)
            if ordinary_only:
                binding = json.loads(config.read_text(encoding="utf8"))
                binding["resident_dispatch_lanes"] = ["ordinary"]
                config.write_text(json.dumps(binding), encoding="utf8")
            self.run_turn(root,store,config,item,contend_admission=typed_ordinary)
            req,sid = self.rows(store.db,"SELECT id,provider_session_id FROM attempts WHERE item_id=?",item["id"])[0]
            witness = json.loads((root/"provider-once.json").read_text(encoding="utf8"))
            self.assertEqual((sid,"fixture-one-shot-tool"),(witness["session"],witness["tool"]))
            self.assertEqual([(req,sid)],self.rows(store.db,"SELECT id,provider_session_id FROM attempts"))
            state,evidence,checkpoint = self.rows(store.db,"SELECT state,evidence,checkpoint FROM items WHERE id=?",
                                                  item["id"])[0]
            self.assertEqual(("needs_verification",None),(state,evidence))
            self.assertEqual(req,json.loads(checkpoint)["request_id"])
            self.assertEqual([(queue,)],self.rows(store.db,"SELECT task_id FROM ledger_command_receipts "
                                            "WHERE kind='yoncode-one-shot-terminal-review-v1'"))
            self.assertEqual([(queue,)] if typed_ordinary else [],self.rows(store.db,
                "SELECT task_id FROM ledger_command_receipts WHERE kind='yoncode_one_shot_claim'"))
            self.assertEqual([(item["task_id"],)],self.rows(store.db,"SELECT task_id FROM events "
                "WHERE item_id=? AND action='one_shot_claimed'",item["id"]))
            typed_steps = self.rows(store.db,
                "SELECT task_id,kind FROM ledger_command_receipts WHERE kind IN "
                "('one_shot_attempt_start','one_shot_invoke_boundary','one_shot_reserved_heartbeat',"
                "'one_shot_active_heartbeat','one_shot_attempt_event','one_shot_live_checkpoint')")
            if typed_ordinary:
                from collections import Counter
                steps=Counter(kind for applied_queue,kind in typed_steps if applied_queue==queue)
                self.assertEqual(1,steps["one_shot_attempt_start"])
                self.assertEqual(1,steps["one_shot_invoke_boundary"])
                self.assertGreaterEqual(steps["one_shot_reserved_heartbeat"],1)
                self.assertGreaterEqual(steps["one_shot_active_heartbeat"],1)
                self.assertGreaterEqual(steps["one_shot_attempt_event"],3)
                self.assertGreaterEqual(steps["one_shot_live_checkpoint"],1)
            else:
                self.assertEqual([],typed_steps)

            self.assertEqual([(item["task_id"],)],self.rows(store.db,"SELECT task_id FROM events WHERE item_id=? "
                                            "AND action='outcome_unknown'",item["id"]))
            self.assertEqual([("claimed",)],self.rows(store.db,"SELECT state FROM provider_intents WHERE id=?",intent))
            self.assertEqual([("released",)],self.rows(store.db,"SELECT state FROM provider_slots WHERE request_id=?",req))
            other = store.add_item(queue,"same-object","Overlapping original",
                                   resources=["fixture:exclusive-one-shot"])
            self.assertEqual(other["id"], store.claim(queue,"fixture",item_key=other["key"])["id"])
            self.assertIsNone(store.claim(item["task_id"],"fixture no replay",item_key=item["key"]))

    def test_ordinary_only_rollout_preserves_existing_workbench_owner(self):
        self.check_exact_cross_queue(typed_ordinary=False, ordinary_only=True)

    def test_exact_cross_queue_one_shot_outcome_is_durable_and_wakes_owner_once(self):
        self.check_exact_cross_queue(typed_ordinary=False)

    def test_same_owner_can_keep_typed_ordinary_enabled_without_replaying_one_shot(self):
        try:
            from ledger_capacity_release import build_bound_capacity_release_handler  # noqa: F401
        except ImportError:
            self.skipTest("Matching typed ordinary migration required")
        self.check_exact_cross_queue(typed_ordinary=True)

    def test_changed_owning_route_cannot_turn_one_shot_artifact_into_original_write_authority(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name).resolve()
            store,config,queue,item,intent = self.prepare(root)
            self.run_turn(root,store,config,item,rebind_queue=queue)
            req, = self.rows(store.db,"SELECT id FROM attempts WHERE item_id=?",item["id"])[0]
            self.assertEqual([("running",None)],self.rows(store.db,"SELECT state,evidence FROM items WHERE id=?",
                                                            item["id"]))
            self.assertEqual([],self.rows(store.db,"SELECT task_id FROM ledger_command_receipts "
                                       "WHERE kind='yoncode-one-shot-terminal-review-v1'"))
            self.assertTrue((root/"dsh-attempts"/".terminal-returns-v1"/(req+".pending")).is_file())
            self.assertEqual([("claimed",)],self.rows(store.db,"SELECT state FROM provider_intents WHERE id=?",intent))

    def test_typed_owner_preserves_unsupported_legacy_plan_without_compatibility_fallback(self):
        try:
            from ledger_capacity_release import build_bound_capacity_release_handler
        except ImportError:
            self.skipTest("Matching typed ordinary migration required")
        with tempfile.TemporaryDirectory() as name:
            root = Path(name).resolve()
            store,config,queue,item,intent = self.prepare(root,typed_ordinary=True,permission="PLAN")
            with self.owner(root,config,item) as (_,log):
                self.await_(lambda:(root/"one_shot_exact_route_unsupported").is_file(),log)
            self.assertFalse((root/"provider-once.json").exists())
            self.assertEqual([("queued", "PLAN")],self.rows(store.db,
                "SELECT state,permission_mode FROM provider_intents WHERE id=?",intent))
            self.assertEqual([],self.rows(store.db,"SELECT id FROM attempts"))
            self.assertEqual([],self.rows(store.db,"SELECT item_id FROM provider_slots"))
            self.assertEqual([("pending",0)],self.rows(store.db,
                "SELECT state,attempt FROM items WHERE id=?",item["id"]))

    def test_route_rebound_while_writer_busy_never_claims_or_invokes_original(self):
        try:
            from ledger_capacity_release import build_bound_capacity_release_handler
        except ImportError:
            self.skipTest("Matching typed ordinary migration required")
        with tempfile.TemporaryDirectory() as name:
            root = Path(name).resolve()
            store,config,queue,item,intent = self.prepare(root,typed_ordinary=True)
            with ExitStack() as cleanup:
                writer = cleanup.enter_context(ExitStack())
                writer.enter_context(self.lock_writer(store.db,rebind_queue=queue))
                _,log = cleanup.enter_context(self.owner(root,config,item))
                self.await_(lambda:(root/"one_shot_writer_contended").is_file(),log)
                writer.close()
                self.await_(lambda:(root/"one_shot_exact_route_unsupported").is_file(),log)
                self.assertFalse((root/"provider-once.json").exists())
            self.assertEqual([("queued",None)],self.rows(store.db,
                "SELECT state,claimed_generation FROM provider_intents WHERE id=?",intent))
            self.assertEqual([],self.rows(store.db,
                "SELECT task_id FROM ledger_command_receipts WHERE kind='yoncode_one_shot_claim'"))
            self.assertEqual([],self.rows(store.db,"SELECT id FROM attempts"))
            self.assertEqual([],self.rows(store.db,"SELECT item_id FROM provider_slots"))

    def test_committed_invoke_with_lost_ack_preserves_slot_and_never_calls_sdk(self):
        try:
            from ledger_capacity_release import build_bound_capacity_release_handler
        except ImportError:
            self.skipTest("Matching typed ordinary migration required")
        with tempfile.TemporaryDirectory() as name:
            root = Path(name).resolve()
            store,config,queue,item,intent = self.prepare(root,typed_ordinary=True)
            (root/"simulate-lost-invoke-ack").touch()
            with self.owner(root,config,item) as (_,log):
                self.await_(lambda:"typed invocation boundary unconfirmed" in log.read_text(
                    encoding="utf8",errors="replace"),log)
                self.assertFalse((root/"provider-once.json").exists())
                self.assertFalse((root/"native-receipt-wake").exists())
                request,session,detail = self.rows(store.db,
                    "SELECT id,provider_session_id,detail FROM attempts WHERE item_id=?",item["id"])[0]
                local = Path(json.loads(detail)["artifact_dir"])/"run.json"
                self.assertIsNone(session)
                self.assertEqual("invoke_confirmation_unavailable",json.loads(local.read_text())["launch_stage"])
                self.assertEqual([(request,1)],self.rows(store.db,
                    "SELECT request_id,invocation_possible FROM provider_execution_identity"))
                self.assertEqual([(queue,)],self.rows(store.db,"SELECT task_id FROM ledger_command_receipts "
                    "WHERE kind='one_shot_invoke_boundary'"))
                self.assertNotEqual([("released",)],self.rows(store.db,
                    "SELECT state FROM provider_slots WHERE request_id=?",request))

    def test_native_original_pause_after_policy_before_invoke_vetoes_factory(self):
        try:
            from ledger_capacity_release import build_bound_capacity_release_handler
        except ImportError:
            self.skipTest("Matching typed ordinary migration required")
        with tempfile.TemporaryDirectory() as name:
            root = Path(name).resolve()
            store,config,queue,item,intent = self.prepare(root,typed_ordinary=True)
            (root/"pause-before-invoke").touch()
            with self.owner(root,config,item) as (_,log):
                self.await_(lambda:(root/"policy-recorded").is_file(),log)
                store.set_pause(item["task_id"],True)
                (root/"original-paused").touch()
                self.await_(lambda:self.rows(store.db,
                    "SELECT state FROM items WHERE id=?",item["id"])==[("needs_verification",)],log)
                self.assertFalse((root/"provider-once.json").exists())
                self.assertFalse((root/"native-receipt-wake").exists())
                self.assertEqual([(1,)],self.rows(store.db,"SELECT paused FROM tasks WHERE id=?",item["task_id"]))
                self.assertEqual([(0,)],self.rows(store.db,"SELECT invocation_possible FROM provider_execution_identity"))
                self.assertEqual([],self.rows(store.db,
                    "SELECT operation_id FROM ledger_command_receipts WHERE kind='one_shot_invoke_boundary'"))
