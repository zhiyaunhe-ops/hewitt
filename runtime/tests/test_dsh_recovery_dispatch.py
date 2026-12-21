"""Recovery enters the real DSH review and dispatch path, using only synthetic processes."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from importlib import import_module
from pathlib import Path
from threading import Barrier, Event
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "dsh"))
sys.path.insert(0, str(ROOT / "runtime"))

import bridge
from recovery_dispatch import claim_requested, enqueue, status
from runtime import Store, TaskError

FIXTURE_PREFIX = "dsh recovery dispatch "
WORKER_JOIN_TIMEOUT = 15

# A real local child process, not a business tool, browser or model. Optional
# installed SDK mode also uses the actual SDK client/context protocol methods.
ACP = """
import json,sys
identity, reply, marker, exit_code = sys.argv[1:]
for line in sys.stdin:
    request = json.loads(line)
    method = request['method']
    result = {}
    if method in ('session/new', 'session/load'):
        result = {'sessionId': identity}
    if method == 'session/prompt':
        with open(marker,'w',encoding='utf-8') as f:
            f.write(request['params']['prompt'][0]['text'])
        print(json.dumps({'method':'session/update','params':{'update':{
            'sessionUpdate':'agent_message_chunk','content':{'text':reply}}}}),flush=True)
        result = {'stopReason':'end_turn'}
    print(json.dumps({'id':request['id'],'result':result}),flush=True)
sys.exit(int(exit_code))
"""


class Activity:
    def progress(self, **kwargs):
        pass

    def signal(self, value):
        return nullcontext()


def join_dispatch_workers(root, workers):
    deadline = time.monotonic() + WORKER_JOIN_TIMEOUT
    for worker in workers:
        # A failed Thread.start does not create a worker to join.
        if worker.ident is not None:
            worker.join(timeout=max(0, deadline - time.monotonic()))
    alive = [(worker.name, worker.ident) for worker in workers if worker.is_alive()]
    if alive:
        raise AssertionError(f"DSH fixture worker did not exit; retained {root}: {alive}")


def cleanup_fixture(root, workers):
    # needs_verification precedes run_item's finally. Windows cannot remove
    # the ledger while that worker's telemetry still owns an SQLite handle.
    join_dispatch_workers(root, workers)
    if root.parent != Path(tempfile.gettempdir()).resolve() or not root.name.startswith(FIXTURE_PREFIX):
        raise AssertionError(f"Refusing cleanup outside the DSH fixture: {root}")
    shutil.rmtree(root)


class DshRecoveryDispatchTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix=FIXTURE_PREFIX)).resolve()
        self.dispatch_workers = []
        # Some borrowed fixtures call setUp again inside subtests. Bind
        # cleanup to this directory and its workers, not mutable test fields.
        self.addCleanup(cleanup_fixture, self.root, self.dispatch_workers)
        self.store = Store(self.root / "ledger.sqlite3")
        self.task_id = self.store.create_task("Fixture queue", "Reconcile synthetic object")["id"]
        self.cfg = {"db": str(self.store.db), "queue": self.task_id, "workspace": str(self.root),
                    "python": sys.executable, "launcher": str(self.root)}
        self.binding = self.root / "binding.json"
        self.binding.write_text(json.dumps(self.cfg), encoding="utf-8")
        self.old_provider = str(uuid4())
        self.new_provider = str(uuid4())
        self.marker = self.root / "prompt.txt"
        self.stub = self.root / "fake_acp.py"
        self.stub.write_text(ACP, encoding="utf-8")
        self.business = {"document_pk": "synthetic-17", "template_revision": "r7",
                         "evidence_refs": ["fixture-proof.json"]}
        self.business_evidence = {"source": "fixture", "summary": "carry previous evidence",
                                  "expected": {"sample": 1}, "observed": {"sample": 1}}

    def unsafe(self, task_id=None, *, status_value="finished", code=0, with_attempt=True):
        task_id = task_id or self.task_id
        item = self.store.add_item(task_id, "inspect", "Reconcile synthetic document", payload={
            "brief": "Inspect one fixture", "criteria": "No writes",
            "browser_required": True, "pool": "browser"})
        self.store.set_resources(item["id"], ["SAMPLE:template:synthetic"])
        c = self.store.claim(task_id, "old dispatcher", session_id="old-runtime", item_key=item["key"])
        self.store.checkpoint(item["id"], c["claim_token"],
                              {**self.business, "yoncode_session": self.old_provider})
        if with_attempt:
            attempt = self.store.attempt_start(item["id"], c["claim_token"], "yoncode")
            location = self.root / ("old-" + attempt["id"])
            location.mkdir()
            self.old_artifact = location / "run.json"
            run = {"request_id": attempt["id"], "item_id": item["id"], "generation": c["attempt"],
                   "provider": "yoncode", "provider_session_id": self.old_provider, "process_id": 100,
                   "status": status_value, "returncode": code, "artifact_dir": str(location)}
            self.old_artifact.write_text(json.dumps(run), encoding="utf-8")
            self.store.attempt_event(attempt["id"], run)
            self.store.attempt_finish(attempt["id"], "unknown", run)
        # Seed a pre-existing manual evidence value in this fixture only.
        with self.store.tx() as con:
            con.execute("UPDATE items SET evidence=? WHERE id=?",
                        (json.dumps(self.business_evidence), item["id"]))
        self.store.abandon(item["id"], c["claim_token"], "prior operation outcome unknown")
        return item

    def queue(self, item, scope=None, decision="resume"):
        with patch.object(bridge, "launch") as launch:
            result = bridge.call(str(self.binding), "toolkit", {
                **(scope or {"workspace": self.cfg["workspace"]}),
                "review": {"key": item["key"], "decision": decision, "expected_attempt": 1,
                           "note": "inspect original target before further writes"}})
            launch.assert_not_called()
        return result

    def current(self, item):
        return next(i for i in self.store.get_task(item["task_id"])["items"] if i["id"] == item["id"])

    def request(self, item):
        with self.store.tx() as con:
            return dict(con.execute("SELECT * FROM dsh_recovery_dispatch WHERE item_id=?",
                                    (item["id"],)).fetchone())

    def claim_request(self, store=None):
        return claim_requested(store or self.store, self.cfg, eligible=lambda con, item: True)

    def reject_paused(self, item):
        self.queue(item)
        self.store.pause_task(item["task_id"])
        self.assertIsNone(self.claim_request())
        rejected = self.request(item)
        self.assertEqual("rejected", rejected["state"])
        self.store.resume_task(item["task_id"])
        return rejected

    def wait_for_end(self, item, generation=2):
        timeout = time.monotonic() + 10
        while time.monotonic() < timeout:
            row = self.current(item)
            if row["state"] == "needs_verification" and row["attempt"] == generation:
                return row
            time.sleep(0.015)
        self.fail("The real DSH dispatch thread did not settle its synthetic turn")

    def add_competitor(self):
        task = self.store.create_task("Competitor", "Independent original with the same scope")["id"]
        item = self.store.add_item(task, "race", "Independent delivery")
        self.store.set_resources(item["id"], ["SAMPLE:template:synthetic"])
        self.assertEqual(item["id"], self.store.claim(task, "competing dispatcher")["id"])
        return task

    @contextmanager
    def fake_workspace(self, item, *, provider_id=None, code=0, enter=None, release=None, result=None):
        provider_id = provider_id or self.new_provider
        route = []
        payload = json.dumps({"format": "toolkit.return.v1", "assignment_id": item["id"],
                  "results": [result if result is not None else {"key": item["key"], "outcome": "partial", "next": "external effect not verified"}]})
        command = [sys.executable, "-I", "-S", str(self.stub), provider_id, payload, str(self.marker), str(code)]
        minimal = {k: os.environ[k] for k in ("SYSTEMROOT", "WINDIR", "TEMP", "TMP") if k in os.environ}
        lib = os.environ.get("YONCODE_RECOVERY_SDK_DIR")
        acp = installed = None
        if lib:
            # Import the SDK before replacing its external open_workspace boundary.
            sys.path.insert(0, lib)
            try:
                acp = import_module("yoncode_acp")
                installed = import_module("yoncode")
            finally:
                sys.path.pop(0)

        @contextmanager
        def factory(path, resume, permission):
            route.append((path, resume, permission))
            if installed:
                # Only the SDK's executable is replaced by our fake ACP child.
                popen = subprocess.Popen

                def stub_popen(_args, **kwargs):
                    return popen(command, **kwargs)

                with patch.object(acp.subprocess, "Popen", side_effect=stub_popen):
                    agent = acp.Agent("synthetic-only", self.root, path, minimal, timeout=5, permission=permission)
                arc = self.root / "fake-archive"
                arc.mkdir(exist_ok=True)
                try:
                    session = installed.WorkspaceSession(agent, path, arc, 0, resume, activity=Activity())
                    if enter:
                        enter.set()
                    if release:
                        release.wait(5)
                    yield session
                finally:
                    agent.close()
                    agent.process.stdout.close()
                return

            with subprocess.Popen(command, cwd=path, env=minimal, stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, text=True, encoding="utf-8") as child:
                child.stdin.write(json.dumps({"id": 1, "method": "session/new"}) + "\n")
                child.stdin.flush()
                sid = json.loads(child.stdout.readline())["result"]["sessionId"]

                def turn(prompt, on_update):
                    child.stdin.write(json.dumps({"id": 2, "method": "session/prompt",
                        "params": {"prompt": [{"text": prompt}]}}) + "\n")
                    child.stdin.flush()
                    while True:
                        message = json.loads(child.stdout.readline())
                        if message.get("id") == 2:
                            return message["result"]
                        on_update(message["params"]["update"])

                if enter:
                    enter.set()
                if release:
                    release.wait(5)
                try:
                    yield SimpleNamespace(id=sid, agent=SimpleNamespace(process=child), turn=turn)
                finally:
                    child.stdin.close()
                    try:
                        child.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        child.kill()
                        child.wait(timeout=5)
        fake_sdk = SimpleNamespace(open_workspace=factory)
        threading_module = bridge.threading
        actual_run = bridge.run_item
        fixture_root, workers = self.root, self.dispatch_workers

        def run_in_fixture(*args, **kwargs):
            # Bind the fake SDK for the actual worker's lifetime. A failed test
            # must not expose the installed provider to a late-starting worker.
            with patch.dict(sys.modules, {"yoncode": fake_sdk}):
                return actual_run(*args, **kwargs)

        class FixtureThreads:
            def __getattr__(self, name):
                return getattr(threading_module, name)

            def Thread(self, *args, **kwargs):
                worker = threading_module.Thread(*args, **kwargs)
                if worker.name.startswith("YonCode "):
                    # Capture the dispatcher's actual worker before start, not
                    # its target callable (Conductor wraps it to signal wake).
                    # Pool callers and internal heartbeat threads are separate.
                    workers.append(worker)
                return worker

        # A few suites borrow this fixture and run the turn synchronously.
        # Both paths use the same fake SDK. The interception is bridge-local.
        with patch.object(bridge, "run_item", run_in_fixture), patch.object(bridge, "threading", FixtureThreads()):
            try:
                yield route
            finally:
                join_dispatch_workers(fixture_root, workers)

    def hud_command(self, item):
        from hud_service import HudService
        self.store.scan_supervision([self.task_id])
        claim = self.store.claim_supervision("fixture", [self.task_id])
        handoff = claim["handoff_id"]
        self.store.finish_supervision(handoff, claim["claim_token"], "need_human_action", "需要本人验证",
            details=dict(problem="需要本人验证", attempted_checks=[dict(check="会话", result="未验证")],
                         evidence=dict(source="fixture", observed="需要验证"),
                         why_agent_cannot_resolve="本人操作", human_action="请验证",
                         options=["验证", "等待"], recommendation="验证", resume_plan="核实", impact="等待"))
        hud = HudService(self.store, binding_path=self.binding)
        result = hud.reply_attention(handoff_id=handoff, text="核对原单 A17")
        self.assertTrue(result["queued"])
        view = hud.item_detail(item["id"])["presentation"]
        self.assertEqual(("queued", "hud_command"), (view["status_code"], view["code"]))
        with self.assertRaises(TaskError):
            hud.reply_attention(handoff_id=handoff, text="核对原单 A17")
        self.assertEqual(0, self.store.scan_supervision([self.task_id])["enqueued"])
        self.assertIsNone(self.store.claim_supervision("fixture", [self.task_id]))

    def test_hud_resumes_exact_session(self):
        item = self.unsafe()
        self.hud_command(item)
        with self.fake_workspace(item, provider_id=self.old_provider) as route:
            self.assertTrue(bridge.dispatch_next(self.store, self.cfg))
            self.wait_for_end(item)
        self.assertEqual([(self.root, self.old_provider, "BYPASS_PERMISSIONS")], route)
        self.assertIn("核对原单 A17", self.marker.read_text(encoding="utf-8"))

    def test_hud_wakes_waiting_original_with_its_last_session(self):
        item = self.unsafe()
        with self.store.tx() as con:
            con.execute("UPDATE items SET state='waiting',attempt=2 WHERE id=?", (item["id"],))
        self.hud_command(item)
        self.assertEqual("pending", self.current(item)["state"])
        with self.fake_workspace(item, provider_id=self.old_provider) as route:
            self.assertTrue(bridge.dispatch_next(self.store, self.cfg))
            self.wait_for_end(item, generation=3)
        self.assertEqual([(self.root, self.old_provider, "BYPASS_PERMISSIONS")], route)
        self.assertIn("核对原单 A17", self.marker.read_text(encoding="utf-8"))

    def test_hud_refuses_another_session(self):
        item = self.unsafe()
        self.hud_command(item)
        with self.fake_workspace(item):
            self.assertTrue(bridge.dispatch_next(self.store, self.cfg))
            self.wait_for_end(item)
        self.assertFalse(self.marker.exists())

    def test_review_dispatches_original_with_fresh_verification_and_generation_bound_exit(self):
        item = self.unsafe()
        competitor = self.add_competitor()
        queued = self.queue(item)
        self.assertEqual("queued", queued["recovery"]["state"])
        self.assertEqual(queued["recovery"], self.queue(item)["recovery"])
        view = self.store.state()
        self.assertEqual(1, view["queued_recovery"])
        self.assertEqual(0, view["verify"])
        self.assertEqual(queued["recovery"]["id"], next(t for t in view["tasks"]
                         if t["id"] == item["task_id"])["queued_recovery"][item["key"]])
        self.assertNotIn("claim_token", queued["recovery"])
        self.assertEqual(1, self.current(item)["attempt"])
        enter, release = Event(), Event()
        with self.fake_workspace(item, code=7, enter=enter, release=release) as route:
            self.assertTrue(bridge.dispatch_next(self.store, self.cfg))
            try:
                self.assertTrue(enter.wait(5))
                active = self.current(item)
                self.assertEqual("running", active["state"])
                self.assertNotEqual("old-runtime", active["session_id"])
                self.assertEqual(active["session_id"], status(self.store, item["id"])["session_id"])
                self.assertIsNone(self.store.claim(competitor, "race while resumed"))
                self.assertFalse(bridge.dispatch_next(self.store, self.cfg))
            finally:
                release.set()
            result = self.wait_for_end(item)
        self.assertEqual(["YonCode " + item["key"]], [worker.name for worker in self.dispatch_workers])
        self.assertTrue(all(not worker.is_alive() for worker in self.dispatch_workers))
        self.assertEqual([(self.root, None, "BYPASS_PERMISSIONS")], route)
        prompt = self.marker.read_text(encoding="utf-8")
        self.assertIn("This turn is read-only", prompt)
        self.assertIn("inspect original target before further writes", prompt)
        for saved_value in ("synthetic-17", "r7", "fixture-proof.json", item["id"]):
            self.assertIn(saved_value, prompt)
        self.assertEqual(self.business, {k: result["checkpoint"][k] for k in self.business})
        self.assertEqual(self.business_evidence, result["evidence"])
        self.assertEqual(self.new_provider, result["checkpoint"]["yoncode_session"])
        self.assertEqual(self.old_provider, result["checkpoint"]["dsh_recovery"]["previous_yoncode_session"])
        newest = self.store.list_attempts(item["task_id"])[0]
        inspection = self.store.inspect_attempt(newest["id"])
        run = inspection["run"]
        self.assertTrue(inspection["execution_terminal"])
        self.assertEqual(("failed", 7), (run["status"], run["returncode"]))
        self.assertEqual((item["id"], 2, newest["id"], self.new_provider),
                         (run["item_id"], run["generation"], run["request_id"], run["provider_session_id"]))
        self.assertEqual(queued["recovery"]["id"], run["recovery_request_id"])
        self.assertEqual("BYPASS_PERMISSIONS", run["permission_mode"])
        self.assertEqual("verify", run["recovery_purpose"])
        self.assertFalse((Path(newest["detail"]["artifact_dir"]) / "result.json").exists())
        self.assertIsNone(self.store.claim(competitor, "race after new receipt"))

    def test_unknown_provider_and_legacy_retry_fail_without_releasing_resource(self):
        item = self.unsafe(with_attempt=False)
        for decision, reason in (("resume", "No provider attempt"), ("retry", "Uncertain DSH work")):
            with self.assertRaisesRegex(TaskError, reason):
                self.queue(item, decision=decision)
        self.assertIsNone(status(self.store, item["id"]))
        self.assertEqual(("needs_verification", 1),
                         (self.current(item)["state"], self.current(item)["attempt"]))
        self.add_competitor()

    def test_recovery_head_backoff_does_not_starve_independent_candidate(self):
        first = self.unsafe()
        self.queue(first)
        # Create a second terminally inspected original on a different object.
        second = self.store.add_item(self.task_id, "second-recovery", "Independent fixture",
            payload={"brief":"Read fixture B","criteria":"Read-only"})
        self.store.set_resources(second["id"], ["SAMPLE:template:independent"])
        claim = self.store.claim(self.task_id, "old dispatcher", item_key=second["key"])
        attempt = self.store.attempt_start(second["id"], claim["claim_token"], "yoncode")
        location = self.root / ("old-" + attempt["id"])
        location.mkdir()
        run = {"request_id":attempt["id"],"item_id":second["id"],"generation":claim["attempt"],
               "provider":"yoncode","provider_session_id":str(uuid4()),"process_id":101,
               "status":"finished","returncode":0,"artifact_dir":str(location)}
        (location / "run.json").write_text(json.dumps(run), encoding="utf-8")
        self.store.attempt_event(attempt["id"], run)
        self.store.attempt_finish(attempt["id"], "unknown", run)
        self.store.abandon(second["id"], claim["claim_token"], "inspect saved result")
        self.queue(second)
        with self.store.tx() as con:
            con.execute("INSERT INTO item_recovery(item_id,next_retry_at) VALUES(?,?)",
                        (first["id"], time.time()+600))
        picked = self.claim_request()
        self.assertEqual(second["id"], picked["id"])
        self.assertEqual("queued", self.request(first)["state"])
        self.assertEqual("needs_verification", self.current(first)["state"])

    def test_receipt_changed_after_enqueue_rejects_before_launch(self):
        item = self.unsafe()
        self.queue(item)
        data = json.loads(self.old_artifact.read_text(encoding="utf-8"))
        data["generation"] = 20
        self.old_artifact.write_text(json.dumps(data), encoding="utf-8")
        with patch.object(bridge, "run_item") as run:
            self.assertFalse(bridge.dispatch_next(self.store, self.cfg))
            run.assert_not_called()
        self.assertEqual("rejected", status(self.store, item["id"])["state"])
        self.assertEqual(("needs_verification", 1),
                         (self.current(item)["state"], self.current(item)["attempt"]))
        self.add_competitor()

    def test_explicit_resubmission_after_paused_rejection_reuses_request(self):
        item = self.unsafe()
        rejected = self.reject_paused(item)
        before = self.current(item)
        # Clearing admission alone does not replay rejected work.
        self.assertIsNone(self.claim_request())
        self.assertEqual(rejected, self.request(item))
        queued = self.queue(item)["recovery"]
        self.assertEqual((rejected["id"], "queued"), (queued["id"], queued["state"]))
        self.assertEqual(before, self.current(item))
        requeued = self.request(item)
        self.assertEqual(rejected["revision"] + 1, requeued["revision"])
        for field in ("decided_at", "generation", "session_id", "error"):
            self.assertIsNone(requeued[field])
        competitor = self.add_competitor()
        claimed = self.claim_request()
        self.assertEqual((item["id"], 2), (claimed["id"], claimed["attempt"]))
        self.assertEqual(before["checkpoint"], claimed["checkpoint"])
        self.assertEqual(before["evidence"], claimed["evidence"])
        self.assertEqual("claimed", status(self.store, item["id"])["state"])
        self.assertIsNone(self.store.claim(competitor, "competing after resubmission"))
        # A duplicate review must not reset an already claimed intent, even if
        # its old proof is no longer available to inspect.
        claimed_request = self.request(item)
        self.old_artifact.unlink()
        self.assertEqual(status(self.store, item["id"]), self.queue(item)["recovery"])
        self.assertEqual(claimed_request, self.request(item))
        with self.store.tx() as con:
            events = con.execute("SELECT data FROM events WHERE action='dsh_recovery_requeued'").fetchall()
        self.assertEqual(1, len(events))
        receipt = json.loads(events[0]["data"])
        self.assertEqual((rejected["id"], rejected["previous_request_id"], 1),
                         (receipt["request_id"], receipt["previous_request_id"], receipt["revision"]))

    def test_rejected_resubmission_rechecks_terminal_receipt_and_saved_result(self):
        item = self.unsafe()
        rejected = self.reject_paused(item)
        before = self.current(item)
        original = self.old_artifact.read_text(encoding="utf-8")
        for changes in ({"status": "running", "returncode": None}, {"generation": 20}):
            with self.subTest(changes=changes):
                run = {**json.loads(original), **changes}
                self.old_artifact.write_text(json.dumps(run), encoding="utf-8")
                with self.assertRaises(TaskError):
                    self.queue(item)
                self.assertEqual(rejected, self.request(item))
                self.assertEqual(before, self.current(item))
        self.old_artifact.write_text(original, encoding="utf-8")
        (self.old_artifact.parent / "result.json").write_text("{broken", encoding="utf-8")
        with self.assertRaisesRegex(TaskError, "saved provider result cannot be validated"):
            self.queue(item)
        self.assertEqual(rejected, self.request(item))
        self.assertEqual(before, self.current(item))
        self.add_competitor()

    def test_rejected_resubmission_refuses_changed_generation(self):
        item = self.unsafe()
        rejected = self.reject_paused(item)
        newer = self.store.resume_item(item["id"], "independent recovery", "Inspect original", 1)
        self.store.abandon(item["id"], newer["claim_token"], "New generation still needs verification")
        before = self.current(item)
        self.assertEqual(2, before["attempt"])
        with self.assertRaisesRegex(TaskError, "expected_attempt"):
            self.queue(item)
        self.assertEqual(rejected, self.request(item))
        self.assertEqual(before, self.current(item))
        self.add_competitor()

    def test_rejected_resubmission_fences_attempt_change_during_inspection(self):
        item = self.unsafe()
        rejected = self.reject_paused(item)
        before = self.current(item)
        inspect = self.store._resume_terminal_provider

        def change_locator(attempt):
            result = inspect(attempt)
            with self.store.tx() as con:
                con.execute("UPDATE attempts SET detail=? WHERE id=?",
                            (json.dumps({"artifact_dir": str(self.root / "different")}), attempt["id"]))
            return result

        with patch.object(self.store, "_resume_terminal_provider", side_effect=change_locator):
            with self.assertRaisesRegex(TaskError, "observation is stale"):
                enqueue(self.store, self.task_id, item["id"], 1, "inspect original target before further writes",
                        cfg=self.cfg, purpose="verify")
        self.assertEqual(rejected, self.request(item))
        self.assertEqual(before, self.current(item))

    def test_concurrent_resubmission_and_dispatch_keep_one_request_and_owner(self):
        item = self.unsafe()
        rejected = self.reject_paused(item)
        inspect = self.store._resume_terminal_provider
        both = Barrier(2)

        def inspect_together(attempt):
            result = inspect(attempt)
            both.wait(timeout=5)
            return result

        with patch.object(self.store, "_resume_terminal_provider", side_effect=inspect_together):
            with ThreadPoolExecutor(max_workers=2) as pool:
                futures = [pool.submit(enqueue, self.store, self.task_id, item["id"], 1,
                                       "inspect original target before further writes",
                                       cfg=self.cfg, purpose="verify") for _ in range(2)]
                requests = [f.result(timeout=8) for f in futures]
            self.assertEqual(requests[0], requests[1])
            self.assertEqual(rejected["id"], requests[0]["id"])
            with ThreadPoolExecutor(max_workers=2) as pool:
                futures = [pool.submit(self.claim_request) for _ in range(2)]
                claims = [f.result(timeout=8) for f in futures]
        self.assertEqual(1, sum(claim is not None for claim in claims))
        self.assertEqual(("running", 2), (self.current(item)["state"], self.current(item)["attempt"]))
        self.assertEqual(("claimed", 1), (self.request(item)["state"], self.request(item)["revision"]))
        with self.store.tx() as con:
            events = con.execute("SELECT action FROM events WHERE action IN "
                                 "('dsh_recovery_requeued','dsh_recovery_claimed')").fetchall()
        self.assertCountEqual(["dsh_recovery_requeued", "dsh_recovery_claimed"],
                              [row["action"] for row in events])
        self.add_competitor()

    def test_old_rejection_cannot_reject_a_new_submission(self):
        item = self.unsafe()
        self.queue(item)
        old_store = Store(self.store.db)
        observed, release = Event(), Event()

        def delayed_failure(*args, **kwargs):
            observed.set()
            if not release.wait(5):
                raise AssertionError("Old consumer was not released")
            raise TaskError("An earlier admission failed")

        with patch.object(old_store, "_resume_item", side_effect=delayed_failure):
            with ThreadPoolExecutor(max_workers=1) as pool:
                old = pool.submit(self.claim_request, old_store)
                try:
                    self.assertTrue(observed.wait(5))
                    self.reject_paused(item)
                    queued = self.queue(item)["recovery"]
                finally:
                    release.set()
                self.assertIsNone(old.result(timeout=8))
        self.assertEqual(queued, status(self.store, item["id"]))
        self.assertEqual("queued", queued["state"])
        self.assertEqual(2, self.claim_request()["attempt"])

    def test_old_claim_cannot_consume_a_new_submission(self):
        item = self.unsafe()
        self.queue(item)
        before = self.current(item)
        old_store = Store(self.store.db)
        inspect = old_store._resume_terminal_provider
        observed, release = Event(), Event()

        def delayed_proof(attempt):
            result = inspect(attempt)
            observed.set()
            if not release.wait(5):
                raise AssertionError("Old consumer was not released")
            return result

        with patch.object(old_store, "_resume_terminal_provider", side_effect=delayed_proof):
            with ThreadPoolExecutor(max_workers=1) as pool:
                old = pool.submit(self.claim_request, old_store)
                try:
                    self.assertTrue(observed.wait(5))
                    self.reject_paused(item)
                    queued = self.queue(item)["recovery"]
                finally:
                    release.set()
                self.assertIsNone(old.result(timeout=8))
        self.assertEqual(queued, status(self.store, item["id"]))
        self.assertEqual(before, self.current(item))
        self.assertEqual("queued", queued["state"])
        self.assertEqual(2, self.claim_request()["attempt"])

    def test_existing_rejected_request_is_migrated_and_explicitly_requeued(self):
        item = self.unsafe()
        previous = self.store.list_attempts(self.task_id)[0]
        request_id = str(uuid4())
        # The schema shipped before explicit resubmission had no revision.
        with self.store.tx() as con:
            if callable(getattr(Store, "bootstrap", None)):
                # The staged owner schema now provisions this at bootstrap.
                # Construct the actual old table in the isolated fixture,
                # then run the explicit old-to-current migration below.
                self.assertEqual(0, con.execute("SELECT COUNT(*) FROM dsh_recovery_dispatch").fetchone()[0])
                con.execute("DROP TABLE dsh_recovery_dispatch")
                con.execute("PRAGMA user_version=1")
            con.execute("""CREATE TABLE dsh_recovery_dispatch (
                id TEXT PRIMARY KEY,
                task_id TEXT NOT NULL REFERENCES tasks(id),
                item_id TEXT NOT NULL REFERENCES items(id),
                expected_attempt INTEGER NOT NULL,
                previous_request_id TEXT NOT NULL REFERENCES attempts(id),
                note TEXT NOT NULL,
                state TEXT NOT NULL CHECK(state IN ('queued', 'claimed', 'rejected')),
                created_at REAL NOT NULL,
                decided_at REAL,
                generation INTEGER,
                session_id TEXT,
                error TEXT,
                UNIQUE(item_id, expected_attempt)
            )""")
            con.execute("""INSERT INTO dsh_recovery_dispatch
                (id,task_id,item_id,expected_attempt,previous_request_id,note,state,created_at,decided_at,error)
                VALUES(?,?,?,?,?,?,'rejected',?,?,?)""",
                (request_id, self.task_id, item["id"], 1, previous["id"], "Original review",
                 time.time() - 10, time.time() - 5, "Task was paused"))
        if callable(getattr(Store, "bootstrap", None)):
            self.store = Store.bootstrap(self.store.db)
        self.assertEqual("rejected", status(self.store, item["id"])["state"])
        queued = enqueue(self.store, self.task_id, item["id"], 1, "Recheck legacy request")
        self.assertEqual((request_id, "queued"), (queued["id"], queued["state"]))
        self.assertEqual(1, self.request(item)["revision"])
        self.assertEqual(2, self.claim_request()["attempt"])

    def test_invalid_request_cannot_relabel_terminal_receipt_from_other_item(self):
        item = self.unsafe()
        data = json.loads(self.old_artifact.read_text(encoding="utf-8"))
        data["item_id"] = "other-synthetic-item"
        self.old_artifact.write_text(json.dumps(data), encoding="utf-8")
        with self.assertRaisesRegex(TaskError, "does not match"):
            self.queue(item)
        self.assertIsNone(status(self.store, item["id"]))
        self.add_competitor()

    def test_secondary_scope_without_pending_items_uses_only_existing_dispatch(self):
        work = self.root / "secondary"
        work.mkdir()
        args = {"workspace": str(work), "project_tag": "Fixture Secondary"}
        scope = bridge.resolve_scope(self.store, self.cfg, args, create=True)
        item = self.unsafe(scope["queue"])
        self.queue(item, args)
        enter, release = Event(), Event()
        with self.fake_workspace(item, enter=enter, release=release) as route:
            try:
                with ThreadPoolExecutor(max_workers=2) as pool:
                    f = [pool.submit(bridge.dispatch_workspaces, self.cfg, self.store) for _ in range(2)]
                    self.assertEqual(1, sum(future.result(timeout=8) for future in f))
                self.assertTrue(enter.wait(5))
            finally:
                release.set()
            self.wait_for_end(item)
        self.assertEqual([(work.resolve(), None, "BYPASS_PERMISSIONS")], route)
        self.assertEqual(2, len(self.store.list_attempts(item["task_id"])))

    def test_old_provider_identity_returned_by_factory_never_receives_prompt(self):
        item = self.unsafe()
        self.queue(item)
        with self.fake_workspace(item, provider_id=self.old_provider) as route:
            self.assertTrue(bridge.dispatch_next(self.store, self.cfg))
            state = self.wait_for_end(item)
        self.assertEqual([(self.root, None, "BYPASS_PERMISSIONS")], route)
        self.assertFalse(self.marker.exists())
        self.assertIn("requires a fresh", state["checkpoint"]["error"])
        self.assertEqual(self.business_evidence, state["evidence"])
        self.add_competitor()


if __name__ == "__main__":
    unittest.main()
