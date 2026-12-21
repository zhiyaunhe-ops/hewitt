"""DSH records executor facts without turning a provider return into acceptance."""
from contextlib import ExitStack, closing
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "dsh"))
sys.path.insert(0, str(ROOT / "runtime"))

import bridge
import runtime as runtime_module
from runtime import Store, TaskError
from task_presentation import read_connection


class Process:
    pid = 4242

    def __init__(self, returncode=0, error=None):
        self.returncode = returncode
        self.error = error
        self.cleaned = False
        self.polls = []

    def poll(self):
        self.polls.append(self.cleaned)
        if self.error:
            raise self.error
        return self.returncode if self.cleaned else None


class Workspace:
    """Mimic cleanup clearing the SDK handle, which the bridge must retain."""
    id = "native-yoncode-session"

    def __init__(self, process, reply, *, turn=None, enter_error=None, exit_error=None):
        self.process = process
        self.agent = SimpleNamespace(process=process)
        self.reply = reply
        self.on_turn = turn
        self.enter_error = enter_error
        self.exit_error = exit_error
        self.cleaned = False

    def __enter__(self):
        if self.enter_error:
            raise self.enter_error
        return self

    def __exit__(self, *exc):
        self.cleaned = True
        if self.process:
            self.process.cleaned = True
        self.agent.process = None
        if self.exit_error:
            raise self.exit_error
        return False

    def turn(self, prompt, on_update):
        if self.on_turn:
            self.on_turn()
        on_update({"sessionUpdate": "agent_message_chunk", "content": {"text": self.reply}})
        return {"stopReason": "end_turn"}


class DshExecutorLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.store = Store(self.root / "ledger.sqlite3")
        self.task_id = self.store.create_task("DSH lifecycle", "Verify the original document")["id"]
        self.item = self.store.add_item(self.task_id, "save", "Save original", payload={
            "brief": "Inspect the original document", "criteria": "Read back the same document"})
        self.store.set_resources(self.item["id"], ["template:original"])
        self.claim = self.store.claim(self.task_id, "dsh-test", session_id="lease-session")
        self.business = {"document_pk": "original-42", "template_revision": "v7"}
        self.store.checkpoint(self.item["id"], self.claim["claim_token"], {
            **self.business, "yoncode_session": "previous-native-session",
            "reply": "old reply", "receipt": {"old": True}, "error": "old error"})
        self.claim = self.current()
        self.cfg = {"db": str(self.store.db), "queue": self.task_id, "workspace": str(self.root)}
        self.provider_evidence = {
            "source": "fixture://documents/original-42",
            "summary": "Provider reports reading back the original document and template revision",
            "expected": self.business, "observed": self.business,
        }
        self.reply = json.dumps({"format": "toolkit.return.v1", "assignment_id": self.item["id"],
            "results": [{"key": "save", "outcome": "observed", "evidence": self.provider_evidence}]})

    def current(self):
        return next(i for i in self.store.get_task(self.task_id)["items"] if i["id"] == self.item["id"])

    def artifacts(self):
        attempt = self.store.list_attempts(self.task_id)[0]
        directory = Path(attempt["detail"]["artifact_dir"])
        return attempt, directory, json.loads((directory / "run.json").read_text(encoding="utf-8"))

    def dispatch(self, workspace):
        calls = []

        def open_workspace(path, resume, permission):
            # Admission and its locator must survive even if this call raises.
            attempt, directory, record = self.artifacts()
            self.assertEqual("starting", record["status"])
            self.assertEqual(attempt["id"], record["request_id"])
            self.assertEqual(self.claim["attempt"], record["generation"])
            self.assertEqual(directory, self.root / "dsh-attempts" / attempt["id"])
            calls.append((path, resume, permission))
            return workspace

        with patch.dict(sys.modules, {"yoncode": SimpleNamespace(open_workspace=open_workspace)}):
            bridge.run_item(self.store, self.cfg, self.claim)
        self.assertEqual([(self.root, "previous-native-session", "BYPASS_PERMISSIONS")], calls)
        return self.artifacts()

    def assert_uncertain_business(self, *, terminal):
        attempt, directory, record = self.artifacts()
        item = self.current()
        self.assertEqual("needs_verification", item["state"])
        self.assertEqual("unknown", attempt["status"])
        self.assertIsNone(item["evidence"], "provider evidence remains unaccepted business evidence")
        self.assertEqual(self.business, {key: item["checkpoint"][key] for key in self.business})
        self.assertFalse((directory / "result.json").exists(), "no invented normalized business result")
        self.assertFalse((directory / "run.json.tmp").exists())
        inspection = self.store.inspect_attempt(attempt["id"])
        self.assertEqual(terminal, inspection["execution_terminal"])
        self.assertEqual("unknown", inspection["outcome"])
        competitor = self.store.add_item(self.task_id, "competitor", "Same template")
        self.store.set_resources(competitor["id"], ["template:original"])
        self.assertEqual(competitor["id"], self.store.claim(self.task_id, "fixture independent", item_key="competitor")["id"])
        self.assertIsNone(self.store.claim(self.task_id, "fixture no replay", item_key=item["key"]))
        return record

    def test_exit_is_observed_after_cleanup_and_does_not_accept_business(self):
        process = Process(0)

        def check_running():
            attempt, _, record = self.artifacts()
            self.assertEqual("running", record["status"])
            self.assertIsNone(record["returncode"])
            self.assertEqual(process.pid, record["process_id"])
            self.assertEqual(Workspace.id, attempt["provider_session_id"])

        workspace = Workspace(process, self.reply, turn=check_running)
        attempt, _, record = self.dispatch(workspace)
        self.assertTrue(workspace.cleaned)
        self.assertEqual([True], process.polls, "terminal polling must follow SDK cleanup")
        self.assertEqual(("finished", 0), (record["status"], record["returncode"]))
        self.assertEqual(Workspace.id, record["provider_session_id"])
        self.assertEqual("lease-session", self.current()["session_id"])
        self.assertEqual(attempt["id"], self.current()["checkpoint"]["request_id"])
        saved_result = self.current()["checkpoint"]["receipt"]["results"][0]
        self.assertEqual("observed", saved_result["outcome"])
        self.assertEqual(self.provider_evidence, saved_result["evidence"])
        self.assertNotIn("receipt_error", self.current()["checkpoint"])
        self.assertNotIn("error", self.current()["checkpoint"])
        self.assert_uncertain_business(terminal=True)

    def test_observed_sdk_preparation_fails_without_consuming_native_capacity(self):
        def prepare(*args, **kwargs):
            self.assertEqual("preparing", self.artifacts()[2]["status"])
            raise RuntimeError("archive binding rejected")

        with patch.dict(sys.modules, {"yoncode": SimpleNamespace(
                NATIVE_LAUNCH_PROTOCOL=1, open_workspace=prepare)}):
            bridge.run_item(self.store, self.cfg, self.claim)
        attempt, _, run = self.artifacts()
        self.assertEqual(("not_started", False, None), (run["status"], run["provider_invoked"], run["process_id"]))
        with read_connection(self.store) as con:
            slot = con.execute("SELECT invocation_possible, released_at FROM provider_execution_identity "
                               "JOIN provider_slots USING(request_id) WHERE request_id=?", (attempt["id"],)).fetchone()
        self.assertEqual(0, slot[0])
        self.assertIsNotNone(slot[1])

    def test_init_failure_observes_exact_native_exit_before_any_session_or_turn(self):
        def prepare(*args, before_spawn, after_spawn, **kwargs):
            before_spawn()
            with subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"],
                                  stdin=subprocess.PIPE) as child:
                after_spawn(child)
                record = self.artifacts()[2]
                self.assertEqual(child.pid, record["process_id"])
                self.assertIsNotNone(record["process_identity"])
                self.assertIsNone(record["provider_session_id"])
                child.stdin.close()
                child.wait(timeout=5)
                raise RuntimeError("ACP handshake did not establish a session")

        with patch.dict(sys.modules, {"yoncode": SimpleNamespace(
                NATIVE_LAUNCH_PROTOCOL=1, open_workspace=prepare)}):
            bridge.run_item(self.store, self.cfg, self.claim)
        record = self.assert_uncertain_business(terminal=True)
        self.assertEqual(("finished", 0, None), (record["status"], record["returncode"], record["provider_session_id"]))

    def test_nonzero_exit_is_failed_even_if_turn_returned(self):
        self.dispatch(Workspace(Process(7), self.reply))
        record = self.assert_uncertain_business(terminal=True)
        self.assertEqual(("failed", 7), (record["status"], record["returncode"]))

    def test_failed_write_with_unknown_effect_keeps_lock_after_provider_exit(self):
        # Exercise the real bridge, including its old automatic-retry hints.
        # Exiting rc=0 proves only that the SDK process ended, not whether the
        # timed-out write reached the server.
        self.cfg.update(max_auto_explore_retries=20, max_receipt_repairs=20,
                        auto_followup_on_unknown_failure=True)
        self.reply = json.dumps({
            'format':'toolkit.failure.v1', 'assignment_id':self.item['id'],
            'failure_level':'path_failure', 'category':'tool_or_env',
            'summary':'Write request timed out; persistent effect is unknown',
            'raw_error':'HTTP timeout after sending the original update',
            'tried':[{'hypothesis':'Update the original document', 'action':'Send the scoped update',
                      'observed':'No persistent readback; effect unknown',
                      'raw_error':'HTTP timeout', 'evidence':'fixture://write-timeout.log', 'ruled_out':True}],
            'consulted_sources':[],
            'remaining_hypotheses':[{'hypothesis':'Read back the original document',
                                    'next_action':'Independently verify effects', 'requires':'none'}],
            'unblock_condition':None, 'continuable':True,
        })
        self.dispatch(Workspace(Process(0), self.reply))
        self.assert_uncertain_business(terminal=True)
        self.assertEqual([], self.store.list_followups(self.item['id']))
        self.assertIsNotNone(self.store.get_investigation(self.item['id'])['open'])
        self.assertEqual(1, self.current()['attempt'])
        with self.store.tx() as con:
            import provider_capacity
            self.assertEqual(0, provider_capacity.status(con)['occupied'])
            self.assertFalse(con.execute("SELECT 1 FROM events WHERE item_id=? AND action='exploration_continued'",
                                         (self.item['id'],)).fetchone())

    def test_minimal_partial_receipt_retains_actual_error_and_unknown_write_lock(self):
        self.reply = json.dumps({"format": "toolkit.return.v1", "assignment_id": self.item["id"],
            "results": [{"key": self.item["key"], "outcome": "partial",
                         "error": "HTTP timeout", "next": "Read original saved object"}]})
        self.dispatch(Workspace(Process(0), self.reply))
        self.assert_uncertain_business(terminal=True)
        checkpoint = self.current()["checkpoint"]
        self.assertEqual("HTTP timeout", checkpoint["receipt"]["results"][0]["error"])
        self.assertNotIn("receipt_error", checkpoint)
        self.assertTrue(checkpoint["attempt_traces"])
        self.assertEqual(1, self.current()["attempt"])

    def test_bad_receipt_cannot_replay_write_under_legacy_repair_setting(self):
        self.cfg['max_receipt_repairs'] = 20
        self.reply = 'The write timed out before a valid receipt could be returned.'
        self.dispatch(Workspace(Process(0), self.reply))
        self.assert_uncertain_business(terminal=True)
        self.assertIn('receipt_error', self.current()['checkpoint'])
        self.assertEqual(1, self.current()['attempt'])
        # Native finish is an execution-capacity fact, not business evidence.
        # Preserve the original rejection/checkpoint and unknown outcome in
        # order, without claiming a new generation or repairing by replay.
        with self.store.read_snapshot() as con:
            import provider_capacity
            actions=[row['action'] for row in con.execute('SELECT action FROM events WHERE item_id=? ORDER BY seq',
                                                         (self.item['id'],))]
            tail=[name for name in actions[actions.index('provider_finished'):] if name in {
                'provider_finished','attempt_evidence_recorded','failure_receipt_rejected','checkpoint','outcome_unknown'}]
            self.assertEqual(['provider_finished','attempt_evidence_recorded','failure_receipt_rejected',
                              'checkpoint','outcome_unknown'],tail)
            self.assertEqual(1,actions.count('provider_started'))
            self.assertEqual(0,provider_capacity.status(con)['occupied'])

    def test_returned_turn_with_live_process_stays_unknown(self):
        self.dispatch(Workspace(Process(None), self.reply))
        record = self.assert_uncertain_business(terminal=False)
        self.assertEqual("unknown", record["status"])
        self.assertIsNone(record["returncode"])
        self.assertIsNone(record["finished_at"])
        self.assertIn("turn_returned_at", record)

    def test_absent_process_handle_stays_unknown(self):
        self.dispatch(Workspace(None, self.reply))
        record = self.assert_uncertain_business(terminal=False)
        self.assertEqual("unknown", record["status"])
        self.assertIsNone(record["process_id"])

    def test_poll_failure_stays_unknown(self):
        self.dispatch(Workspace(Process(error=OSError("cannot observe child")), self.reply))
        record = self.assert_uncertain_business(terminal=False)
        self.assertEqual("unknown", record["status"])
        self.assertIn("cannot observe child", record["process_observation_error"])

    def test_noninteger_poll_result_is_not_exit_evidence(self):
        self.dispatch(Workspace(Process(False), self.reply))
        record = self.assert_uncertain_business(terminal=False)
        self.assertEqual("unknown", record["status"])
        self.assertIsNone(record["returncode"])

    def test_turn_exception_with_live_process_is_not_exit_evidence(self):
        def fail():
            raise RuntimeError("transport failed")

        self.dispatch(Workspace(Process(None), self.reply, turn=fail))
        record = self.assert_uncertain_business(terminal=False)
        self.assertEqual("unknown", record["status"])
        self.assertIn("transport failed", self.current()["checkpoint"]["error"])

    def test_cleanup_exception_still_records_observed_process_exit(self):
        self.dispatch(Workspace(Process(0), self.reply, exit_error=RuntimeError("cleanup failed")))
        record = self.assert_uncertain_business(terminal=True)
        self.assertEqual(("finished", 0), (record["status"], record["returncode"]))
        self.assertEqual("cleanup failed", record["error"])

    def test_enter_exception_without_returned_handle_cannot_claim_not_started(self):
        workspace = Workspace(Process(0), self.reply, enter_error=RuntimeError("spawn then setup failed"))
        self.dispatch(workspace)
        record = self.assert_uncertain_business(terminal=False)
        self.assertFalse(workspace.cleaned)
        self.assertEqual("unknown", record["status"])
        self.assertIsNone(record["process_id"])

    def test_workspace_factory_failure_is_unknown(self):
        def fail(*args, **kwargs):
            raise RuntimeError("factory may have spawned")

        with patch.dict(sys.modules, {"yoncode": SimpleNamespace(open_workspace=fail)}):
            bridge.run_item(self.store, self.cfg, self.claim)
        record = self.assert_uncertain_business(terminal=False)
        self.assertEqual("unknown", record["status"])

    def test_import_failure_before_provider_invocation_is_not_started(self):
        with patch.dict(sys.modules, {"yoncode": None}):
            bridge.run_item(self.store, self.cfg, self.claim)
        attempt, directory, record = self.artifacts()
        self.assertEqual("not_started", record["status"])
        self.assertIsNone(record["process_id"])
        self.assertIsNone(record["returncode"])
        self.assertFalse(record["retryable"])
        self.assertEqual("not_started", self.store.inspect_attempt(attempt["id"])["certainty"])
        self.assertEqual("needs_verification", self.current()["state"])
        self.assertFalse((directory / "result.json").exists())

    def test_admission_failure_does_not_invoke_provider(self):
        launcher = unittest.mock.Mock()
        before = self.current()
        with patch.object(self.store, "attempt_start", side_effect=TaskError("admission denied")), \
                patch.dict(sys.modules, {"yoncode": SimpleNamespace(open_workspace=launcher)}):
            bridge.run_item(self.store, self.cfg, self.claim)
        launcher.assert_not_called()
        self.assertEqual([], self.store.list_attempts(self.task_id))
        self.assertEqual(before, self.current())

    def test_duplicate_admission_preserves_the_existing_provider_and_checkpoint(self):
        existing = self.store.attempt_start(self.item["id"], self.claim["claim_token"], "yoncode")
        self.store.attempt_event(existing["id"], {"provider_session_id": "already-running", "process_id": 8765})
        before_item = self.current()
        before_attempts = self.store.list_attempts(self.task_id)
        launcher = unittest.mock.Mock()
        with patch.dict(sys.modules, {"yoncode": SimpleNamespace(open_workspace=launcher)}):
            bridge.run_item(self.store, self.cfg, self.claim)
        launcher.assert_not_called()
        self.assertEqual(before_item, self.current())
        self.assertEqual(before_attempts, self.store.list_attempts(self.task_id))
        self.assertEqual("running", self.current()["state"])
        self.assertFalse((self.root / "dsh-attempts").exists())

    def test_stale_claim_cannot_overwrite_new_owner_but_keeps_own_exit_receipt(self):
        replacement = []

        def replace_owner():
            self.store.abandon(self.item["id"], self.claim["claim_token"], "fixture interruption")
            self.store.resolve(self.item["id"], "retry", "fixture independent decision")
            newer = self.store.claim(self.task_id, "new-owner", session_id="new-lease-session")
            self.store.checkpoint(newer["id"], newer["claim_token"], {"new-owner": True})
            replacement.append(self.current())

        self.dispatch(Workspace(Process(0), self.reply, turn=replace_owner))
        self.assertEqual(replacement[0], self.current())
        attempt, directory, record = self.artifacts()
        self.assertEqual(self.claim["attempt"], record["generation"])
        self.assertEqual(("finished", 0), (record["status"], record["returncode"]))
        self.assertEqual("unknown", attempt["status"])
        self.assertFalse((directory / "result.json").exists())

    def policy_contention(self, mode, after_first_busy):
        """Hold a genuine DELETE-journal writer or read snapshot during one phase."""
        entered, release, ended = threading.Event(), threading.Event(), threading.Event()
        problems, traces, policy_requests, calls = [], [], [], []
        timed_connections = []
        owner_thread = threading.get_ident()
        original_event = self.store.attempt_event
        actual_connect = sqlite3.connect
        contender = None
        with closing(actual_connect(self.store.db)) as con:
            self.assertEqual("delete", con.execute("PRAGMA journal_mode").fetchone()[0])

        def hold():
            try:
                if mode == "writer":
                    with closing(actual_connect(self.store.db, timeout=2, isolation_level=None)) as con:
                        con.execute("BEGIN IMMEDIATE")
                        con.execute("UPDATE tasks SET goal=goal WHERE id=?", (self.task_id,))
                        entered.set()
                        if not release.wait(8):
                            raise AssertionError("test did not release the competing writer")
                        con.rollback()
                else:
                    with read_connection(self.store) as con:
                        con.execute("SELECT count(*) FROM items").fetchone()
                        entered.set()
                        if not release.wait(8):
                            raise AssertionError("test did not release the competing reader")
            except BaseException as error:
                problems.append(error)
                entered.set()
            finally:
                ended.set()

        def record(request_id, metadata):
            nonlocal contender
            if metadata.get("record_stage") != "prelaunch_policy_metadata":
                return original_event(request_id, metadata)
            policy_requests.append(request_id)
            if contender is None:
                contender = threading.Thread(target=hold)
                contender.start()
                self.assertTrue(entered.wait(4))
                self.assertEqual([], problems)
            try:
                return original_event(request_id, metadata)
            except sqlite3.OperationalError as error:
                self.assertEqual(sqlite3.SQLITE_BUSY, error.sqlite_errorcode & 0xff)
                site = traceback.extract_tb(error.__traceback__)[-1].line
                # Same SQL begin statement in the extracted connection helper
                # uses double quotes; continue distinguishing BEGIN from COMMIT.
                if site == 'con.execute("BEGIN IMMEDIATE")':
                    site = "con.execute('BEGIN IMMEDIATE')"
                traces.append(site)
                # This would fail with a retained Store.tx connection after
                # BEGIN or COMMIT errors, regardless of garbage collection.
                with self.assertRaises(sqlite3.ProgrammingError):
                    timed_connections[-1].execute("SELECT 1")
                if len(traces) == 1 and after_first_busy != "stay_busy":
                    release.set()
                    self.assertTrue(ended.wait(4))
                    if after_first_busy in ("lease_expired", "generation_changed"):
                        with self.store.tx() as con:
                            if after_first_busy == "lease_expired":
                                con.execute("UPDATE items SET lease_until=? WHERE id=?",
                                            (time.time()-1, self.item["id"]))
                            else:
                                con.execute("UPDATE items SET attempt=attempt+1 WHERE id=?", (self.item["id"],))
                raise

        class TestSQLite:
            def __getattr__(self, key):
                return getattr(sqlite3, key)

            def connect(_, path, *args, **kwargs):
                exact = Path(self.store.db).resolve()
                same_fixture = str(path).partition("?")[0] in (str(exact), exact.as_uri())
                if same_fixture and threading.get_ident() == owner_thread:
                    # Scale only the fixture's wait, not the production timeout.
                    kwargs["timeout"] = 0.10
                    con = actual_connect(path, *args, **kwargs)
                    timed_connections.append(con)
                    return con
                return actual_connect(path, *args, **kwargs)

        def opens(*args, **kwargs):
            calls.append("open")
            return Workspace(Process(0), self.reply, turn=lambda: calls.append("turn"))

        with ExitStack() as stack:
            adapter = TestSQLite()
            stack.enter_context(patch.object(runtime_module, "sqlite3", adapter))
            if connections := sys.modules.get("ledger_connections"):
                stack.enter_context(patch.object(connections, "sqlite3", adapter))
            stack.enter_context(patch.object(self.store, "attempt_event", side_effect=record))
            stack.enter_context(patch.dict(sys.modules, {"yoncode": SimpleNamespace(open_workspace=opens)}))
            try:
                bridge.run_item(self.store, self.cfg, self.claim)
            finally:
                release.set()
                if contender is not None:
                    contender.join(timeout=5)
        self.assertIsNotNone(contender)
        self.assertFalse(contender.is_alive())
        self.assertEqual([], problems)
        self.assertEqual(2, len(policy_requests))
        self.assertEqual(1, len(set(policy_requests)))
        attempts = self.store.list_attempts(self.task_id)
        self.assertEqual([policy_requests[0]], [attempt["id"] for attempt in attempts])
        _, directory, receipt = self.artifacts()
        self.assertTrue(directory.is_dir())
        return receipts_view(receipt), calls, traces

    def test_prelaunch_busy_writer_retries_same_request_then_invokes_once(self):
        artifact, calls, traces = self.policy_contention("writer", "release")
        self.assertEqual(["open", "turn"], calls)
        self.assertEqual(["con.execute('BEGIN IMMEDIATE')"], traces)
        self.assertEqual(("finished", 1, False), artifact[:3])
        self.assert_uncertain_business(terminal=True)

    def test_prelaunch_busy_read_snapshot_commit_retries_same_request_then_invokes_once(self):
        artifact, calls, traces = self.policy_contention("reader", "release")
        self.assertEqual(["open", "turn"], calls)
        self.assertEqual(["con.commit()"], traces)
        self.assertEqual(("finished", 1, False), artifact[:3])
        self.assert_uncertain_business(terminal=True)

    def test_prelaunch_busy_exhaustion_retains_local_only_not_started_receipt(self):
        artifact, calls, traces = self.policy_contention("writer", "stay_busy")
        self.assertEqual([], calls)
        self.assertEqual(["con.execute('BEGIN IMMEDIATE')"] * 2, traces)
        self.assertEqual(("not_started", 2, True, "unconfirmed"), artifact)
        # The locked ledger did not durably acknowledge attempt termination.
        self.assertEqual("running", self.current()["state"])
        self.assertEqual("running", self.store.list_attempts(self.task_id)[0]["status"])

    def test_prelaunch_retry_checks_the_lease_again(self):
        artifact, calls, _ = self.policy_contention("writer", "lease_expired")
        self.assertEqual([], calls)
        self.assertEqual(("not_started", 1, False, "unconfirmed"), artifact)

    def test_prelaunch_retry_does_not_change_a_replacement_generation(self):
        artifact, calls, _ = self.policy_contention("writer", "generation_changed")
        self.assertEqual([], calls)
        self.assertEqual(("not_started", 1, False, "unconfirmed"), artifact)
        current = self.current()
        self.assertEqual(2, current["attempt"])
        self.assertEqual(self.claim["checkpoint"], current["checkpoint"])

    def test_attempt_event_rejects_policy_receipt_for_another_request(self):
        attempt = self.store.attempt_start(self.item["id"], self.claim["claim_token"], "yoncode")
        with self.assertRaisesRegex(TaskError, "exact provider request"):
            self.store.attempt_event(attempt["id"], {"record_stage": "prelaunch_policy_metadata",
                "request_id": "another-request", "item_id": self.item["id"], "generation": 1, "provider": "yoncode"})

    def _actual_busy(self):
        with closing(sqlite3.connect(self.store.db, timeout=0)) as owner, closing(sqlite3.connect(self.store.db, timeout=0)) as peer:
            owner.execute("BEGIN IMMEDIATE")
            try:
                peer.execute("BEGIN IMMEDIATE")
            except sqlite3.OperationalError as error:
                self.assertTrue(bridge._sqlite_busy(error))
                return error
        self.fail("expected SQLite contention")

    def test_native_session_metadata_busy_retries_once_without_relaunch(self):
        original=self.store.attempt_event
        tries=[]
        turns=[]
        def hook(request, metadata):
            if metadata["status"]=="running":
                tries.append(request)
                if len(tries)==1:raise self._actual_busy()
            return original(request,metadata)
        with patch.object(self.store,"attempt_event",side_effect=hook):
            a,_,r=self.dispatch(Workspace(Process(0),self.reply,turn=lambda:turns.append(1)))
        self.assertEqual([a["id"],a["id"]],tries)
        self.assertEqual([1],turns)
        self.assertEqual("running_attempt_event",r["before_first_turn_contention"]["stage"])

    def test_initial_checkpoint_busy_retries_then_turn_once(self):
        original=bridge.save_turn_checkpoint
        tries=[]
        turns=[]
        def hook(*args,**kw):
            if kw.get("invoked") and not turns:
                tries.append(1)
                if len(tries)==1:raise self._actual_busy()
            return original(*args,**kw)
        with patch.object(bridge,"save_turn_checkpoint",side_effect=hook):
            _,_,r=self.dispatch(Workspace(Process(0),self.reply,turn=lambda:turns.append(1)))
        self.assertEqual([1,1],tries); self.assertEqual([1],turns)
        self.assertEqual("initial_checkpoint",r["before_first_turn_contention"]["stage"])

    def test_native_metadata_busy_exhaustion_never_sends_turn(self):
        original=self.store.attempt_event
        turns=[]
        def hook(request, metadata):
            if metadata["status"]=="running":raise self._actual_busy()
            return original(request,metadata)
        with patch.object(self.store,"attempt_event",side_effect=hook):
            _,_,r=self.dispatch(Workspace(Process(1),self.reply,turn=lambda:turns.append(1)))
        self.assertFalse(turns)
        self.assertTrue(r["before_first_turn_contention"]["exhausted"])
        self.assertEqual("running_attempt_event",r["before_first_turn_stage"])
        self.assertEqual("failed",r["status"])

    def test_initial_instructions_busy_same_claim_no_duplicate(self):
        original=self.store.tx
        counts=[]
        turns=[]
        def fixture():
            stack=traceback.extract_stack(limit=12)
            if any(f.name=="load_context" for f in stack):
                counts.append(1)
                if len(counts)==1:raise self._actual_busy()
            return original()
        with patch.object(self.store,"tx",side_effect=fixture):
            _,_,_=self.dispatch(Workspace(Process(0),self.reply,turn=lambda:turns.append(1)))
        self.assertEqual([1,1],counts); self.assertEqual([1],turns)
        self.assertEqual(1,len(self.store.list_attempts(self.task_id)))
        self.assertEqual("instructions_context",self.current()["checkpoint"]["preattempt_contention"]["stage"])

    def test_attempt_start_busy_same_claim_admits_once(self):
        original=self.store.attempt_start
        attempts=[]
        turns=[]
        def fixture(*a,**kw):
            attempts.append(a[0])
            if len(attempts)==1:raise self._actual_busy()
            return original(*a,**kw)
        with patch.object(self.store,"attempt_start",side_effect=fixture):
            _,_,_=self.dispatch(Workspace(Process(0),self.reply,turn=lambda:turns.append(1)))
        self.assertEqual([self.item["id"],self.item["id"]],attempts)
        self.assertEqual([1],turns)
        self.assertEqual(1,len(self.store.list_attempts(self.task_id)))
        self.assertEqual("attempt_start",self.current()["checkpoint"]["preattempt_contention"]["stage"])

    def test_existing_attempt_disproves_retry_after_error(self):
        item=self.current()
        cp={};calls=[]
        def ambiguous():
            calls.append(1)
            self.store.attempt_start(item["id"],item["claim_token"],"yoncode")
            raise self._actual_busy()
        with self.assertRaises(sqlite3.OperationalError):
            bridge._retry_before_attempt(self.store,item,item["claim_token"],cp,"attempt_start",ambiguous)
        self.assertEqual([1],calls)
        self.assertEqual(1,len(self.store.list_attempts(self.task_id)))
        self.assertFalse(cp["preattempt_contention"]["retry_permitted"])

    def test_persistent_preattempt_writer_preserves_reservation_and_local_stage(self):
        import provider_capacity

        with self.store.tx() as con:
            provider_capacity.set_limit(con, 15)
            provider_capacity.reserve(con, self.item["id"], self.claim["attempt"], self.claim["claim_token"])

        actual_connect = sqlite3.connect
        original_start = self.store.attempt_start
        started = []
        opened = []
        cancelled = []
        original_cancel = bridge.cancel_unstarted_turn

        class ShortFixtureTimeout:
            def __getattr__(_, name):
                return getattr(sqlite3, name)

            def connect(_, *args, **kwargs):
                kwargs["timeout"] = 0.05
                return actual_connect(*args, **kwargs)

        with closing(actual_connect(self.store.db, isolation_level=None)) as writer:
            def locked_attempt(*args):
                if not started:
                    writer.execute("BEGIN IMMEDIATE")
                    writer.execute("UPDATE tasks SET goal=goal WHERE id=?", (self.task_id,))
                started.append(1)
                return original_start(*args)

            def cancel(*args):
                cancelled.append(1)
                return original_cancel(*args)

            try:
                with patch.object(runtime_module, "sqlite3", ShortFixtureTimeout()), \
                        patch.object(self.store, "attempt_start", side_effect=locked_attempt), \
                        patch.object(bridge, "cancel_unstarted_turn", side_effect=cancel), \
                        patch.dict(sys.modules, {"yoncode": SimpleNamespace(open_workspace=lambda *a, **k: opened.append(a))}):
                    bridge.run_item(self.store, self.cfg, self.claim)
            finally:
                writer.rollback()

        self.assertEqual([1, 1], started)
        self.assertEqual([1], cancelled, "cleanup is not replayed")
        self.assertFalse(opened)
        self.assertEqual([], self.store.list_attempts(self.task_id))
        self.assertEqual("running", self.current()["state"])
        with read_connection(self.store) as con:
            row = con.execute("SELECT state, request_id FROM provider_slots WHERE item_id=?",
                              (self.item["id"],)).fetchone()
            self.assertEqual(("reserved", None), tuple(row))
        path, = (self.root / "dsh-preattempt-failures").glob("*.json")
        raw = path.read_text(encoding="utf-8")
        marker = json.loads(raw)
        self.assertNotIn(self.claim["claim_token"], raw)
        self.assertEqual("attempt_start", marker["stage"])
        self.assertEqual(2, marker["contention"]["busy_count"])
        self.assertEqual("SQLITE_BUSY", marker["original_error"]["sqlite_error"])
        self.assertEqual({"operation": "cancel_unstarted", "type": "OperationalError",
                          "sqlite_error": "SQLITE_BUSY"}, marker["cleanup_error"])
        self.assertFalse(marker["provider_invoked"])
        self.assertEqual("unconfirmed", marker["reservation_release"])
        self.assertEqual("not_confirmed", marker["attempt_recording"])

    def test_busy_after_invocation_is_not_retried_and_effect_is_unknown(self):
        error = sqlite3.OperationalError("fixture provider-side SQLite contention")
        error.sqlite_errorcode = sqlite3.SQLITE_BUSY
        self.dispatch(Workspace(None, self.reply, enter_error=error))
        artifact = self.assert_uncertain_business(terminal=False)
        self.assertEqual("unknown", artifact["status"])
        self.assertNotIn("prelaunch_contention", artifact)


def receipts_view(receipt):
    busy = receipt["prelaunch_contention"]
    return receipt["status"], busy["busy_count"], busy["exhausted"], receipt.get("attempt_recording")


if __name__ == "__main__":
    unittest.main()
