"""Integration gate: A typed writer and B native terminal artifact together."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "dsh"), str(ROOT / "runtime")]

from ledger_terminal_ingest import AUTHORITY_PRINCIPAL, AUTHORITY_SCOPE, COMMAND_KIND, build_handler
from process_identity import capture_process
from receipt_spool import observed_return
from runtime import Store
from terminal_reconciler import TerminalReconciler

try:
    from ledger_commands import CommandAuthority, LedgerCommandExecutor
except ModuleNotFoundError:
    LedgerCommandExecutor = None


@unittest.skipUnless(LedgerCommandExecutor, "A's architecture writer must be integrated")
class TerminalFixture(unittest.TestCase):
    exit_code = 0
    project_tag = None

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Path(tmp.name) / "isolated.sqlite3"
        self.store = Store.bootstrap(self.db)
        self.task = self.store.create_task("Fixture task", "Read-only fixture", project_tag=self.project_tag)["id"]
        self.item = self.store.add_item(self.task, "original", "Original", resources=["fixture:protected"])["id"]
        self.claim = self.store.claim(self.task, "Fixture owner")
        self.request = self.store.attempt_start(self.item, self.claim["claim_token"], "yoncode")["id"]
        process = subprocess.Popen([sys.executable, "-B", "-c", "import sys; sys.exit(int(sys.stdin.readline()))"],
                                   stdin=subprocess.PIPE)
        with process:
            identity = capture_process(process)
            process.communicate(f"{self.exit_code}\n".encode(), timeout=10)
        if not identity:
            self.skipTest("Local creation identity provider unavailable")
        self.session = str(uuid4())
        self.detail = {"request_id": self.request, "item_id": self.item, "generation": 1,
                       "provider": "yoncode", "provider_session_id": self.session,
                       "provider_invoked": True, "launch_stage": "invoke_committed",
                       "process_id": process.pid, "process_identity": identity,
                       "terminal_receipt_scope": ["original"]}
        self.store.attempt_event(self.request, self.detail)
        self.store.checkpoint(self.item, self.claim["claim_token"], {"request_id": self.request})
        self.record = observed_return(
            task_id=self.task, item_id=self.item, generation=1, request_id=self.request,
            claim_token=self.claim["claim_token"], session_id=self.session, process_id=process.pid,
            process_identity=identity, returncode=process.returncode, stop_reason="end_turn",
            delivery_keys=["original"], receipt={"format": "toolkit.return.v1", "assignment_id": self.item,
                "results": [{"key": "original", "outcome": "observed", "evidence": {
                    "source": "fixture://provider", "summary": "fixture match",
                    "expected": 10, "observed": 10}}]},
        )
        self.executor = LedgerCommandExecutor(self.store, {COMMAND_KIND: build_handler(self.store)},
                                             owner_guard=lambda: True, busy_timeout=.05)
        self.addCleanup(self.executor.close)
        self.authority = CommandAuthority(AUTHORITY_PRINCIPAL, AUTHORITY_SCOPE, frozenset({self.task}))
        self.recon = TerminalReconciler(self.db, self.executor, self.authority)

    def _readback(self):
        with closing(sqlite3.connect(self.db, timeout=.1)) as con:
            row = con.execute("SELECT state,checkpoint FROM items WHERE id=?", (self.item,)).fetchone()
            ops = con.execute("SELECT result FROM ledger_command_receipts").fetchall()
            events = con.execute("SELECT data FROM events WHERE item_id=? AND action='outcome_unknown'",
                                 (self.item,)).fetchall()
            return row, ops, events

    def hold_writer(self):
        code = ("import sqlite3,sys; c=sqlite3.connect(sys.argv[1]); c.execute('BEGIN IMMEDIATE'); "
                "print('locked',flush=True); sys.stdin.readline(); c.commit(); c.close()")
        proc = subprocess.Popen([sys.executable, "-B", "-c", code, str(self.db)], stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, text=True)
        self.assertEqual("locked", proc.stdout.readline().strip())
        return proc


class IntegratedTerminalTests(TerminalFixture):
    def test_busy_recover_then_duplicate_ack_after_original_commit(self):
        path = self.recon.spool.write(self.record)
        with self.hold_writer() as proc:
            try:
                first = self.recon.scan(wait=1)
                self.assertEqual(1, first["contended"], first)
                self.assertTrue(path.exists())
                row, ops, events = self._readback()
                self.assertEqual("running", row[0])
                self.assertEqual((0, 0), (len(ops), len(events)))
            finally:
                proc.stdin.write("\n")
                proc.stdin.flush()
                self.assertEqual(0, proc.wait(timeout=5))
        # Real writer recovers. Leave an exact frozen spool artifact to simulate
        # host exit after DB commit but before its file acknowledgment.
        acknowledge = self.recon.spool.acknowledge
        def failed_ack(*_):
            raise PermissionError("simulated unconfirmed file acknowledgment")
        self.recon.spool.acknowledge = failed_ack
        try:
            recovered = self.recon.scan(wait=1)
            deadline = time.monotonic() + 2
            while recovered["contended"] and time.monotonic() < deadline:
                time.sleep(.02)  # Natural bounded retry after a known rollback.
                recovered = self.recon.scan(wait=1)
            self.assertEqual(1, recovered["unavailable"], recovered)
            self.assertEqual(1, recovered["committed"], recovered)
            self.assertEqual(0, self.recon.scan(wait=1)["committed"], "no repeat wake on a blocked archive")
        finally:
            self.recon.spool.acknowledge = acknowledge
        row, ops, events = self._readback()
        self.assertEqual("needs_verification", row[0])
        self.assertEqual(self.record["receipt"], json.loads(row[1])["receipt"])
        self.assertEqual((1, 1), (len(ops), len(events)))
        restarted = TerminalReconciler(self.db, self.executor, self.authority)
        self.assertEqual(1, restarted.scan(wait=0)["recorded"])
        self.assertFalse(path.exists())
        self.assertEqual((1, 1), tuple(map(len, self._readback()[1:])))
        independent = self.store.add_item(self.task, "compete", "Compete", resources=["fixture:protected"])
        self.assertEqual(independent["id"], self.store.claim(self.task, "Fixture worker", item_key=independent["key"])["id"])
        self.assertIsNone(self.store.claim(self.task, "Fixture worker", item_key="original"))

    def test_wrong_exact_session_and_stale_generation_cannot_replay(self):
        artifact = dict(self.record, session_id=str(uuid4()))
        path = self.recon.spool.write(artifact)
        self.assertEqual(1, self.recon.scan(wait=1)["invalid"])
        self.assertTrue(path.exists())
        self.assertEqual(("running", 0, 0), (self._readback()[0][0], *map(len, self._readback()[1:])))
        with closing(sqlite3.connect(self.db)) as con:
            con.execute("UPDATE items SET attempt=2 WHERE id=?", (self.item,))
            con.commit()
        self.assertEqual(1, self.recon.scan(wait=1)["invalid"])
        self.assertEqual(("running", 0, 0), (self._readback()[0][0], *map(len, self._readback()[1:])))

    def test_timeout_then_status_checks_pending_without_losing_ack(self):
        self.recon.spool.write(self.record)
        first = self.recon.scan(wait=0)
        self.assertEqual(1, first["pending"] + first["recorded"])
        for _ in range(20):
            if not self.recon.spool.pending():
                break
            time.sleep(.02)
            self.recon.scan(wait=0)
        self.assertFalse(self.recon.spool.pending())
        self.assertEqual((1, 1), tuple(map(len, self._readback()[1:])))

    def test_scan_does_not_race_legacy_worker_return(self):
        request = self.record["request_id"]
        self.recon.active_returns.enter(request)
        path = self.recon.spool.write(self.record)
        self.assertEqual(1, self.recon.scan(wait=1)["pending"])
        self.assertTrue(path.exists())
        self.assertEqual(("running", 0, 0), (self._readback()[0][0], *map(len, self._readback()[1:])))
        self.recon.active_returns.exit(request)
        self.assertEqual(1, self.recon.scan(wait=1)["recorded"])


    def test_public_board_snapshot_does_not_acquire_sqlite_writer(self):
        from bridge import call, public_board
        from unittest.mock import patch
        tagged = self.store.create_task("Board task one", "Fixture board", project_tag="project-snapshot")["id"]
        other = self.store.create_task("Board task two", "Fixture board", project_tag="project-snapshot")["id"]
        first = self.store.add_item(tagged, "first", "Board original")["id"]
        second = self.store.add_item(other, "second", "Board second")["id"]
        config = self.db.with_suffix(".json")
        config.write_text(json.dumps({"queue": tagged, "db": str(self.db),
                                      "workspace": str(self.db.parent)}), encoding="utf-8")
        with self.hold_writer() as proc:
            try:
                with patch.object(Store, "get_task", side_effect=AssertionError("legacy writer projection")):
                    board = public_board(self.store, {"queue": tagged, "board_project_tag": "project-snapshot"})
                    cli_board = call(config, "board", {})
                self.assertEqual(board, cli_board)
                self.assertEqual({first, second}, {row["id"] for row in board["rows"]})
                self.assertEqual({"Queued"}, {row["state"] for row in board["rows"]})
            finally:
                proc.stdin.write("\n")
                proc.stdin.flush()
                self.assertEqual(0, proc.wait(timeout=5))

    def test_exact_large_validated_return_fits_only_opted_in_local_handler(self):
        from ledger_commands import CommandHandler
        if "max_params_bytes" not in CommandHandler.__dataclass_fields__:
            self.skipTest("A's handler-specific local payload budget is not integrated")
        receipt = {**self.record["receipt"], "annotation": "fixture" * 50_000}
        doc = {**self.record, "receipt": receipt}
        self.recon.spool.write(doc)
        self.assertEqual(1, self.recon.scan(wait=1)["recorded"])
        self.assertEqual(receipt, json.loads(self._readback()[0][1])["receipt"])


class TerminalReviewDiscoveryTests(TerminalFixture):
    exit_code = 1
    project_tag = 'SAMPLE-Private'

    def test_completed_exit_witness_wakes_only_current_granted_original_after_cursor(self):
        from sample_return_wake import deliver, read_batch_details
        from provider_capacity import reconcile_attempt
        from supervisor_return_ack import original_return_identity
        workspace = str(self.db.parent)
        target = 'workspace:' + workspace
        grant = {(self.task, self.item)}
        with self.store.tx() as con:
            con.execute('INSERT INTO dsh_provider_routes(queue_id,scope,updated) VALUES(?,?,?)',
                        (self.task,json.dumps({'workspace':workspace,'project_tag':self.project_tag,'queue':self.task}),time.time()))
        self.recon.spool.write(self.record)
        self.assertEqual(1, self.recon.scan(wait=1)['review'])
        def scan(grants=grant, route=workspace):
            with self.store.read_snapshot() as con:
                seq = con.execute('SELECT max(seq) FROM events').fetchone()[0]
            return read_batch_details(self.db, seq, workspace=route, spool_grants=grants)[1]
        self.assertEqual([], scan())
        self.store.attempt_finish(self.request, 'unknown', dict(self.detail,status='unknown'))
        self.store.abandon(self.item, self.claim['claim_token'], 'Check prior effects')
        self.assertEqual([], scan())  # Receipt and claim cleanup alone do not prove exit.
        with self.store.tx() as con:
            self.assertTrue(reconcile_attempt(con,self.request,dict(self.detail,status='failed',returncode=1)))
        original, = scan()
        self.assertTrue(original['spooled_return'])
        self.assertEqual([], scan(set()))
        self.assertEqual([], scan(route=workspace+'-other'))
        self.store.set_pause(self.task, True)
        self.assertEqual([], scan())
        self.store.set_pause(self.task, False)
        with self.store.read_snapshot() as con:
            identity=original_return_identity(con,self.task,self.item,1)
            self.assertEqual((self.request,original['seq']), (identity['request_id'],identity['seq']))
            after=con.execute('SELECT max(seq) FROM events').fetchone()[0]
        cursor=self.db.with_suffix('.cursor')
        cursor.write_text(str(after),encoding='ascii')
        binding=self.db.with_suffix('.json')
        binding.write_text(json.dumps({'workspace_return_review':{'enabled':True,'target_id':target,
            'allowed_originals':[{'task_id':self.task,'item_id':self.item}]}}),encoding='utf8')
        sent=[]
        def transport(*args,**kwargs):
            sent.append(True)
            return {'stdout':f'Codex workspace fixture: thread {uuid4()}, turn {uuid4()}'}
        params=dict(binding=binding,deliver_fn=transport)
        delivered=deliver(self.db,cursor,None,target,**params)
        self.assertEqual([identity['seq']],delivered['seqs'])
        self.assertTrue(delivered['delivered'])
        self.assertFalse(deliver(self.db,cursor,None,target,**params)['delivered'])
        self.assertEqual([True],sent)
        self.assertEqual('needs_verification',self._readback()[0][0])
