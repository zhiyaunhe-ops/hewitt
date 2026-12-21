"""Native SQLite process tests for ADR #49 slice A (all disposable ledgers)."""
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
from threading import Event
import time
import unittest
import uuid
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from ledger_commands import CommandAuthority, CommandHandler, LedgerCommand, LedgerCommandExecutor, _sqlite_kind
from ledger_connections import LEDGER_SCHEMA_VERSION, apply_schema_sql, read_snapshot, schema_version
from runtime import Store
from ledger_task_commands import (bind_reserved_heartbeat, bind_running_heartbeat, build_normal_claim_handler,
                                  build_provider_start_handler, build_reserved_heartbeat_handler,
                                  build_task_handlers)
from ledger_writer_fence import WriterFence, snapshot_manifest


_PEER_LOCK = """
import sqlite3,sys
c=sqlite3.connect(sys.argv[1],timeout=5,isolation_level=None)
c.execute('BEGIN '+sys.argv[2])
if len(sys.argv)>3:
    c.execute('UPDATE tasks SET title=? WHERE id=?',('Peer title',sys.argv[3]))
print('locked',flush=True)
sys.stdin.readline()
c.commit()
"""


class LedgerOwnerContract(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.db = Path(self.dir.name) / "ledger.sqlite3"
        self.store = Store.bootstrap(self.db)
        self.task = self.store.create_task("Original", "Keep actual worker fences")["id"]
        self.item = self.store.add_item(self.task, "one", "First item")
        self.authority = CommandAuthority("verified user", "same owner adapter", frozenset((self.task,)))

    def peer(self, mode="IMMEDIATE", *, update=False):
        args = [sys.executable, "-c", _PEER_LOCK, str(self.db), mode]
        if update:
            args.append(self.task)
        proc = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True)
        self.addCleanup(self.release, proc)
        self.assertEqual("locked", proc.stdout.readline().strip())
        return proc

    def release(self, proc):
        if proc.poll() is None:
            proc.communicate("\n", timeout=10)
        self.assertEqual(0, proc.returncode, proc.stderr.read() if not proc.stderr.closed else "")

    def cli(self, action, args, db=None):
        return subprocess.run([sys.executable, str(ROOT/"app.py"), "--db", str(db or self.db), "call", action],
                              input=json.dumps(args), capture_output=True, text=True, encoding="utf-8",
                              timeout=6)

    def executor(self, action=None, **kwargs):
        def apply(con, auth, cmd):
            if action:
                action(con, auth, cmd)
            title = cmd.params["title"]
            con.execute("UPDATE tasks SET title=? WHERE id=?", (title, cmd.task_id))
            Store.event(con, cmd.task_id, cmd.item_id, "test_command_applied", {})
            return {"title": title}
        self.authorized = True
        self.is_owner = True
        ex = LedgerCommandExecutor(self.store, {"fixture_set_title": CommandHandler(
            apply, lambda con, auth, cmd: self.authorized)}, owner_guard=lambda: self.is_owner, **kwargs)
        self.addCleanup(ex.close)
        return ex

    def cmd(self, operation="op", title="Fixed", **kwargs):
        return LedgerCommand("fixture_set_title", operation, self.task, params={"title": title}, **kwargs)

    def test_queued_renewals_precede_maintenance_and_preserve_fifo(self):
        entered, release = Event(), Event()
        order = []
        def apply(con, auth, cmd):
            order.append(cmd.operation_id)
            if cmd.operation_id == "hold":
                entered.set()
                release.wait(5)
        handler = CommandHandler(apply, lambda *_: True)
        kinds = ("maintenance", "task_heartbeat", "reserved_heartbeat")
        with LedgerCommandExecutor(self.store, dict.fromkeys(kinds, handler), owner_guard=lambda: True) as ex:
            ex.submit(LedgerCommand(kinds[0], "hold", self.task), self.authority)
            self.assertTrue(entered.wait(3))
            try:
                for kind, op in zip((kinds[0], kinds[1], kinds[0], kinds[2]), ("a", "hb1", "b", "hb2")):
                    ex.submit(LedgerCommand(kind, op, self.task), self.authority)
            finally:
                release.set()
        self.assertEqual(["hold", "hb1", "hb2", "a", "b"], order)

    def test_waiting_writes_share_commit_but_not_validation_or_rollback(self):
        entered, release = Event(), Event()
        connections = []

        def apply(con, auth, cmd):
            if cmd.operation_id == "hold":
                entered.set()
                release.wait(5)
            else:
                connections.append(con)
                if cmd.operation_id == "bad":
                    Store.event(con, cmd.task_id, None, "must_rollback", {})
                    raise ValueError("reject only this original")

        writer = self.executor(apply)
        writer.submit(self.cmd("hold"), self.authority)
        self.assertTrue(entered.wait(3))
        try:
            for op in ("first", "bad", "last"):
                writer.submit(self.cmd(op, op), self.authority)
        finally:
            release.set()
        writer.close(timeout=5)
        self.assertEqual(3, len(connections))
        self.assertIs(connections[0], connections[2])
        self.assertEqual(["committed", "rejected", "committed"],
                         [writer.status(op, self.authority).status for op in ("first", "bad", "last")])
        with self.store.read_snapshot() as con:
            self.assertIsNone(con.execute("SELECT 1 FROM events WHERE action='must_rollback'").fetchone())
            self.assertEqual("last", self.store.row(con, "tasks", self.task)["title"])

    def test_real_process_wal_readers_and_fresh_cli_never_wait_for_writer(self):
        with closing(sqlite3.connect(self.db)) as con:
            self.assertEqual("wal", con.execute("PRAGMA journal_mode=WAL").fetchone()[0])
        with self.store.tx() as con:
            con.execute("UPDATE items SET state='running',attempt=1,lease_until=0,claim_token='old' WHERE id=?",
                        (self.item["id"],))
            con.execute("DELETE FROM task_versions WHERE task_id=?", (self.task,))
        held = self.peer(update=True)
        results = {}
        for action, args in (("get_task", {"task_id": self.task}), ("state", {}),
                             ("list_tasks", {}), ("get_provider_admission", {"item_id": self.item["id"]})):
            p = self.cli(action, args)
            self.assertEqual(0, p.returncode, p.stderr)
            results[action] = json.loads(p.stdout)["data"]
        # Official entrypoints see committed data while a real process writes.
        self.assertEqual("Original", results["get_task"]["title"])
        self.assertEqual("Original", results["list_tasks"][0]["title"])
        self.assertEqual("running", results["get_task"]["items"][0]["state"])
        self.assertTrue(results["get_task"]["items"][0]["lease_reconciliation_pending"])
        self.assertEqual([self.item["id"]], results["state"]["lease_reconciliation_pending"])
        with read_snapshot(self.db) as con:
            self.assertEqual(1, con.execute("PRAGMA query_only").fetchone()[0])
            self.assertEqual(None, con.execute("SELECT 1 FROM task_versions WHERE task_id=?", (self.task,)).fetchone())
            self.assertEqual(0, con.execute("SELECT COUNT(*) FROM events WHERE action='lease_expired'").fetchone()[0])
            with self.assertRaises(sqlite3.OperationalError):
                con.execute("DELETE FROM tasks")
        self.release(held)
        self.assertEqual("Peer title", self.store.get_task(self.task)["title"])
        self.assertEqual("running", self.store.get_task(self.task)["items"][0]["state"])
        self.assertEqual(1, self.store.recover()["recovered"])
        self.assertEqual("needs_verification", self.store.get_task(self.task)["items"][0]["state"])

    def test_no_implicit_schema_bootstrap_for_pure_cli_or_versioned_construction(self):
        missing = Path(self.dir.name)/"missing"/"ledger.sqlite3"
        proc = self.cli("state", {}, db=missing)
        self.assertNotEqual(0, proc.returncode)
        self.assertEqual("ledger_unavailable", json.loads(proc.stderr)["code"])
        self.assertFalse(missing.parent.exists())
        with patch.object(Store, "_bootstrap_schema", side_effect=AssertionError("ran migration")):
            self.assertEqual("Original", Store(self.db).get_task(self.task)["title"])

    def test_capacity_pool_and_workbench_probes_do_not_write_or_expire_while_locked(self):
        from scheduler_pool import evaluate_admission,pool_status
        from workbench_runner import WorkbenchRunner
        from types import SimpleNamespace
        with closing(sqlite3.connect(self.db)) as con:
            self.assertEqual('wal',con.execute('PRAGMA journal_mode=WAL').fetchone()[0])
        claim=self.store.claim(self.task,'DSH / YonCode',lease_seconds=30)
        with self.store.tx() as con:
            con.execute('UPDATE items SET lease_until=0 WHERE id=?',(claim['id'],))
        lock=self.peer(update=True)
        status=pool_status(self.store,memory_probe=lambda:{'used_percent':83})
        self.assertEqual(1,status['provider_capacity']['occupied'])
        self.assertEqual(83,status['metrics']['peak_memory_percent'])
        self.assertEqual(1,evaluate_admission(self.store,memory_probe=lambda:{})['provider_capacity']['occupied'])
        self.assertIn('available',WorkbenchRunner.status(SimpleNamespace(store=self.store)))
        external=subprocess.run([sys.executable,str(ROOT/'capacity_external.py'),str(self.db),'status'],
                                capture_output=True,text=True,timeout=4)
        self.assertEqual(0,external.returncode,external.stderr)
        self.assertEqual(1,json.loads(external.stdout)['occupied'])
        with self.store.read_snapshot() as con:
            self.assertEqual(0,con.execute('SELECT COUNT(*) FROM scheduler_metrics').fetchone()[0])
            self.assertEqual('running',con.execute('SELECT state FROM items WHERE id=?',(claim['id'],)).fetchone()[0])
            self.assertEqual(0,con.execute("SELECT COUNT(*) FROM events WHERE action='lease_expired'").fetchone()[0])
        self.release(lock)

    def test_knowledge_lookup_keeps_verified_paths_and_coach_under_peer_lock(self):
        self.store.record_verified_path('known-uat-path','expense','v2','uat','expense field',
                                        'Existing configuration','Use readback','fixture/png',
                                        'offline test','Only exact role')
        manifest=Path(self.dir.name)/'knowledge.json'
        manifest.write_text(json.dumps({'sources':[{'id':'Coach', 'title':'Expense Coach',
              'kind':'product_ai','locator':'fixture://coach', 'query_hint':'Check expense fields',
              'modules':['expense'],'versions':['v2']}]}),encoding='utf-8')
        with closing(sqlite3.connect(self.db)) as con:
            self.assertEqual('wal',con.execute('PRAGMA journal_mode=WAL').fetchone()[0])
        lock=self.peer(update=True)
        p=self.cli('knowledge_lookup',{'module':'expense','manifest_path':str(manifest)})
        self.assertEqual(0,p.returncode,p.stderr)
        lookup=json.loads(p.stdout)['data']
        self.assertEqual('known-uat-path',lookup['verified_paths'][0]['key'])
        self.assertEqual('Coach',lookup['sources'][0]['id'])
        self.release(lock)

    def test_capacity_reconcile_does_not_request_writer_for_two_live_shapes(self):
        import provider_capacity
        from process_identity import capture_process
        peer=subprocess.Popen([sys.executable,'-c','import time;time.sleep(45)'])
        self.addCleanup(lambda: (peer.terminate(),peer.wait(timeout=5)) if peer.poll() is None else None)
        with closing(sqlite3.connect(self.db)) as con:
            self.assertEqual('wal',con.execute('PRAGMA journal_mode=WAL').fetchone()[0])
        unbound=self.store.claim(self.task,'DSH / YonCode')
        with self.store.tx() as con:
            provider_capacity.mark_managed_prelaunch(con,unbound,'normal')
        boundtask=self.store.create_task('Native process','Fixture')
        self.store.add_item(boundtask['id'],'second','Called but not returned')
        bound=self.store.claim(boundtask['id'],'DSH / YonCode')
        attempt=self.store.attempt_start(bound['id'],bound['claim_token'],'yoncode')
        native=Path(self.dir.name)/'bound-attempt'
        native.mkdir()
        identity=capture_process(peer)
        self.assertIsNotNone(identity)
        actual={'request_id': attempt['id'],'item_id':bound['id'],'generation':bound['attempt'],'provider':'yoncode',
                'process_id':peer.pid,'process_identity':identity,'provider_session_id':'fixture-native-session',
                'status':'running','artifact_dir':str(native)}
        self.store.attempt_event(attempt['id'],actual)
        (native/'run.json').write_text(json.dumps(actual),encoding='utf-8')
        lock=self.peer(update=True)
        with patch.object(self.store,'tx',side_effect=AssertionError('read-only candidate pass attempted a writer')):
            status=provider_capacity.reconcile(self.store)
        self.assertEqual(2,status['capacity']['occupied'])
        self.assertFalse(status['provider_called'])
        self.assertEqual('executor_termination_unproven',status['results'][0]['reason'])
        self.assertEqual('current_claim_still_owned',status['unbound_results'][0]['reason'])
        self.assertTrue(all(not row['released'] for row in status['results']+status['unbound_results']))
        self.release(lock)

    def test_migration_exception_rolls_back_base_schema_and_revision(self):
        new = Path(self.dir.name)/"failure.sqlite3"
        def fail(con):
            con.execute("CREATE TABLE temporary_probe(x INTEGER)")
            raise RuntimeError("fixture migration interrupted")
        with patch("runtime.migrate_provider_intents", side_effect=fail):
            with self.assertRaisesRegex(RuntimeError, "fixture migration"):
                Store.bootstrap(new)
        with read_snapshot(new) as con:
            self.assertEqual(0, schema_version(con))
            self.assertEqual([], con.execute("SELECT name FROM sqlite_schema WHERE type='table'").fetchall())
        Store.bootstrap(new)
        with read_snapshot(new) as con:
            self.assertEqual(LEDGER_SCHEMA_VERSION, schema_version(con))

    def test_explicit_v1_to_v2_preserves_existing_dsh_recovery_history(self):
        claim=self.store.claim(self.task,'fixture')
        attempt=self.store.attempt_start(self.item['id'],claim['claim_token'],'fixture')
        with self.store.tx() as con:
            con.execute('DROP TABLE dsh_recovery_dispatch')
            con.execute('DROP TABLE dsh_recovery_request_history')
            con.execute('''CREATE TABLE dsh_recovery_dispatch (
                id TEXT PRIMARY KEY,task_id TEXT NOT NULL REFERENCES tasks(id),
                item_id TEXT NOT NULL REFERENCES items(id),expected_attempt INTEGER NOT NULL,
                previous_request_id TEXT NOT NULL REFERENCES attempts(id),note TEXT NOT NULL,
                state TEXT NOT NULL CHECK(state IN ('queued','claimed','rejected')),
                created_at REAL NOT NULL,decided_at REAL,generation INTEGER,session_id TEXT,error TEXT,
                UNIQUE(item_id,expected_attempt))''')
            con.execute('INSERT INTO dsh_recovery_dispatch VALUES(?,?,?,?,?,?,?,?,NULL,NULL,NULL,NULL)',
                        ('old',self.task,self.item['id'],claim['attempt'],attempt['id'],'historical note','rejected',1))
            con.execute('PRAGMA user_version=1')
        with self.assertRaisesRegex(ValueError,'explicit offline init'):
            Store(self.db)
        self.assertEqual(self.task,Store.open_existing(self.db).get_task(self.task)['id'])
        with self.store.read_snapshot() as con:
            self.assertEqual(1,schema_version(con))
        proc=subprocess.run([sys.executable,str(ROOT/'app.py'),'--db',str(self.db),'init'],
                            capture_output=True,text=True,timeout=8)
        self.assertEqual(0,proc.returncode,proc.stderr)
        with self.store.read_snapshot() as con:
            self.assertEqual(2,schema_version(con))
            row=con.execute('SELECT note,state,revision,purpose,permission_mode FROM dsh_recovery_dispatch').fetchone()
            self.assertEqual(('historical note','rejected',0,'legacy_plan','PLAN'),tuple(row))
            self.assertEqual(0,con.execute('SELECT COUNT(*) FROM dsh_recovery_request_history').fetchone()[0])

    def test_existing_v2_installs_conductor_ownership_only_on_explicit_bootstrap(self):
        with self.store.tx() as con:
            con.execute("DROP TABLE conductor_direct_runs")
        current = Store.open_existing(self.db)
        with current.read_snapshot() as con:
            self.assertEqual(2, schema_version(con))
            self.assertIsNone(con.execute("SELECT 1 FROM sqlite_master WHERE name='conductor_direct_runs'").fetchone())
        Store.bootstrap(self.db)
        with current.read_snapshot() as con:
            self.assertEqual(2, schema_version(con))
            self.assertEqual([], con.execute("SELECT item_id FROM conductor_direct_runs").fetchall())

    def test_compound_sql_parser_never_implicitly_commits(self):
        with self.store.tx() as con:
            apply_schema_sql(con, """
                CREATE TABLE marker(txt TEXT);
                CREATE TRIGGER append_marker AFTER INSERT ON marker
                  BEGIN
                    UPDATE marker SET txt=txt||';literal';
                    UPDATE marker SET txt=txt||';last';
                  END;
            """)
            self.assertTrue(con.in_transaction)
            con.execute("INSERT INTO marker VALUES('before')")
            self.assertEqual("before;literal;last", con.execute("SELECT txt FROM marker").fetchone()[0])

    def test_busy_is_bounded_then_exact_id_resumes_after_release(self):
        ex = self.executor()
        held = self.peer()
        t0 = time.monotonic()
        result = ex.submit(self.cmd(), self.authority, wait=2)
        self.assertLess(time.monotonic()-t0, 1.5)
        self.assertEqual(("contended", "sqlite_busy"), (result.status, result.code))
        self.assertGreater(result.retry_at, time.time()-0.25)
        self.assertEqual("contended", ex.status("op", self.authority).status)
        self.assertEqual("Original", self.store.get_task(self.task)["title"])
        self.release(held)
        self.assertEqual("committed", ex.submit(self.cmd(), self.authority, wait=2).status)
        self.assertEqual({"title": "Fixed"}, ex.status("op", self.authority).value)
        self.assertEqual("committed", ex.submit(self.cmd(), self.authority, wait=2).status)
        self.assertEqual("conflict", ex.submit(self.cmd(title="Changed"), self.authority, wait=2).status)
        events = self.store.get_task(self.task)["events"]
        self.assertEqual(1, sum(x["action"] == "test_command_applied" for x in events))

    def test_pending_async_conflict_reports_real_contention_after_rollback(self):
        ex = self.executor()
        held = self.peer()
        self.assertEqual("pending", ex.submit(self.cmd(), self.authority, wait=0).status)
        end = time.monotonic()+2
        while time.monotonic() < end:
            state = ex.status("op", self.authority)
            if state.status == "contended":
                break
            time.sleep(.02)
        self.assertEqual(("contended", "sqlite_busy"), (state.status, state.code))
        self.assertEqual({"contended": 1}, ex.health()["results_by_status"])
        self.release(held)
        self.assertEqual("committed", ex.submit(self.cmd(), self.authority, wait=2).status)
        self.assertEqual("committed", ex.status("op", self.authority).status)

    def test_pending_ack_backpressure_scope_and_revalidation(self):
        gate, got = Event(), Event()
        def hold(con, _auth, cmd):
            if cmd.operation_id == "slow":
                got.set()
                if not gate.wait(2):
                    raise AssertionError("fixture gate timed out")
        ex = self.executor(hold, max_pending=1)
        self.addCleanup(gate.set)
        self.assertEqual("pending", ex.submit(self.cmd("slow"), self.authority).status)
        self.assertTrue(got.wait(1))
        self.assertEqual("pending", ex.submit(self.cmd("slotted"), self.authority).status)
        self.assertEqual("backpressure", ex.submit(self.cmd("other"), self.authority).status)
        self.assertEqual("pending", ex.submit(self.cmd("slow"), self.authority).status)
        self.assertEqual("conflict", ex.submit(self.cmd("slow", title="different"), self.authority).status)
        wrong = CommandAuthority("Other user", self.authority.scope, frozenset((self.task,)))
        self.assertEqual("rejected", ex.status("slow", wrong).status)
        self.authorized = False  # queued command must recheck new authorization
        gate.set()
        self.assertTrue(ex.close())
        self.assertEqual("committed", ex.status("slow", self.authority).status)
        self.assertEqual("rejected", ex.status("slow", wrong).status)
        self.assertEqual("rejected", ex.status("slotted", self.authority).status)

    def test_generation_revision_and_live_owner_fences(self):
        ex = self.executor()
        invalid = self.cmd(item_id=self.item["id"], expected_generation=1)
        stale_revision = self.cmd("revision", expected_goal_revision=7)
        self.assertEqual("stale_command_fence", ex.submit(invalid, self.authority, wait=2).code)
        self.assertEqual("stale_command_fence", ex.submit(stale_revision, self.authority, wait=2).code)
        missing_request = self.cmd("missing", item_id=self.item["id"], expected_generation=0,
                                   request_id="missing")
        self.assertEqual("stale_command_fence", ex.submit(missing_request, self.authority, wait=2).code)
        self.is_owner = False
        self.assertEqual("owner_not_current", ex.submit(self.cmd(), self.authority, wait=2).code)
        self.assertEqual("Original", self.store.get_task(self.task)["title"])

    def test_fresh_status_after_owner_restart_keeps_exact_once_receipt(self):
        ex = self.executor()
        self.assertEqual("committed", ex.submit(self.cmd(), self.authority, wait=2).status)
        self.assertTrue(ex.close())
        reopened = self.executor()
        self.assertEqual({"title": "Fixed"}, reopened.status("op", self.authority).value)
        self.assertEqual("committed", reopened.submit(self.cmd(), self.authority, wait=2).status)
        self.assertEqual(1, sum(x["action"] == "test_command_applied"
                                for x in self.store.get_task(self.task)["events"]))

    def test_real_pause_and_heartbeat_commands_use_original_fences(self):
        claim = self.store.claim(self.task, "fixture", lease_seconds=30)
        attempt = self.store.attempt_start(self.item["id"], claim["claim_token"], "fixture")
        heartbeat = LedgerCommand("task_heartbeat", "hb1", self.task, self.item["id"], claim["attempt"],
                                  attempt["id"], {"claim_token": claim["claim_token"], "lease_seconds": 90})
        op = str(uuid.uuid4())
        pause = LedgerCommand("task_pause", op, self.task,
                              params={"paused": True, "expected_pause_seq": 0})
        handler = build_task_handlers(self.store, allow_pause=lambda *_: True, allow_heartbeat=lambda *_: True)
        with LedgerCommandExecutor(self.store, handler, owner_guard=lambda: True) as ex:
            extended = ex.submit(heartbeat, self.authority, wait=2)
            self.assertEqual("committed", extended.status)
            self.assertGreater(extended.value["lease_until"], claim["lease_until"])
            self.assertNotIn("claim_token", extended.value)
            self.assertEqual(extended.value, ex.submit(heartbeat, self.authority, wait=2).value)
            result = ex.submit(pause, self.authority, wait=2)
            self.assertEqual("committed", result.status)
            self.assertEqual(op, self.store.pause_status(self.task)["pause_transition_id"])
            self.assertEqual(1, self.store.pause_status(self.task)["paused"])
            stale = LedgerCommand("task_pause", str(uuid.uuid4()), self.task,
                                  params={"paused": False, "expected_pause_seq": 0})
            self.assertEqual("rejected", ex.submit(stale, self.authority, wait=2).status)
            with self.store.tx() as con:
                con.execute("UPDATE items SET lease_until=? WHERE id=?", (time.time()-1, self.item["id"]))
            expired = LedgerCommand("task_heartbeat", "hb2", self.task, self.item["id"], claim["attempt"],
                                    attempt["id"], {"claim_token": claim["claim_token"], "lease_seconds": 90})
            self.assertEqual("rejected", ex.submit(expired, self.authority, wait=2).status)
            self.assertTrue(self.store.get_task(self.task)["items"][0]["lease_reconciliation_pending"])

    def test_heartbeat_adapter_reuses_pending_op_under_global_epoch(self):
        claim = self.store.claim(self.task, 'fixture', lease_seconds=30)
        attempt = self.store.attempt_start(self.item['id'], claim['claim_token'], 'fixture')
        guard = lambda: True
        fence = WriterFence(self.store,guard)
        base = build_task_handlers(self.store,allow_pause=lambda *_: False,allow_heartbeat=lambda *_: True)['task_heartbeat']
        reached, publish = Event(), Event()

        def held(con, auth, command):
            reached.set()
            if not publish.wait(2):
                raise ValueError('fixture did not release writer')
            return base.apply(con,auth,command)

        with LedgerCommandExecutor(self.store, {'task_heartbeat': CommandHandler(held,base.authorize)},
                                   owner_guard=guard,connection_setup=fence.setup) as writer:
            fence.activate(writer,expected_manifest=snapshot_manifest(self.db),permit_first_fence=True)
            heartbeat = bind_running_heartbeat(writer,self.authority,task_id=self.task,item_id=self.item['id'],
                                               generation=claim['attempt'],claim_token=claim['claim_token'],
                                               request_id=attempt['id'],lease_seconds=120)
            pending = heartbeat(wait=0)
            self.assertEqual('pending',pending.status)
            self.assertTrue(reached.wait(1))
            self.assertEqual(pending.operation_id,heartbeat(wait=0).operation_id)
            publish.set()
            renewed = heartbeat(wait=2)
            self.assertEqual('committed',renewed.status)
            self.assertEqual(pending.operation_id,renewed.operation_id)
            self.assertGreater(renewed.value['lease_until'],claim['lease_until'])
            invalid = bind_running_heartbeat(writer,self.authority,task_id=self.task,item_id=self.item['id'],
                                             generation=claim['attempt'],claim_token='wrong token',
                                             request_id=attempt['id'],lease_seconds=120)
            self.assertEqual('rejected',invalid(wait=2).status)
            with self.store.read_snapshot() as con:
                receipts = con.execute('SELECT result FROM ledger_command_receipts').fetchall()
                self.assertEqual(1,len(receipts))
                self.assertNotIn(claim['claim_token'],receipts[0]['result'])

    def test_authorized_provider_attempt_records_once_without_invoking(self):
        claim = self.store.claim(self.task, 'DSH fixture', lease_seconds=30)
        guard=lambda: True
        fence=WriterFence(self.store,guard)
        handler=build_provider_start_handler(self.store,authorize=lambda con,a,c: a == self.authority,
                                             allowed_providers=('yoncode',))
        with LedgerCommandExecutor(self.store, {'provider_attempt_start': handler}, owner_guard=guard,
                                   connection_setup=fence.setup) as writer:
            fence.activate(writer,expected_manifest=snapshot_manifest(self.db),permit_first_fence=True)
            def cmd(*, operation=None, provider='yoncode', generation=claim['attempt']):
                return LedgerCommand('provider_attempt_start',operation or str(uuid.uuid4()),self.task,
                                     self.item['id'],generation,
                                     params={'claim_token':claim['claim_token'],'provider':provider})
            self.assertEqual('rejected',writer.submit(cmd(provider='invalid'),self.authority,wait=2).status)
            self.assertEqual('stale_command_fence',
                             writer.submit(cmd(generation=claim['attempt']+1),self.authority,wait=2).code)
            first=cmd()
            result=writer.submit(first,self.authority,wait=2)
            self.assertEqual('committed',result.status)
            self.assertEqual('durable_attempt_recorded_only',result.value['stage'])
            self.assertEqual(result.value,writer.submit(first,self.authority,wait=2).value)
            self.assertEqual('rejected',writer.submit(cmd(),self.authority,wait=2).status)
            with self.store.read_snapshot() as con:
                rows=con.execute('SELECT id,provider_session_id FROM attempts').fetchall()
                self.assertEqual([(result.value['id'],None)],[tuple(row) for row in rows])
                identity = con.execute('SELECT process_id,process_identity,session_id,invocation_possible '
                                       'FROM provider_execution_identity WHERE request_id=?',
                                       (result.value['id'],)).fetchone()
                self.assertEqual((None,None,None,0),tuple(identity))
                self.assertEqual(1,con.execute('SELECT COUNT(*) FROM ledger_command_receipts').fetchone()[0])
                self.assertNotIn(claim['claim_token'],json.dumps(result.value))

    def test_normal_claim_output_preflight_cas_no_filesystem_inside_writer(self):
        stale = self.store.prepare_claim_output(self.task)
        folder = Path(self.dir.name)/'alternate'
        self.store.set_output_folder(self.task,str(folder))
        current = self.store.prepare_claim_output(self.task)
        self.assertTrue(folder.is_dir())
        selected = [stale]
        guard=lambda: True
        fence=WriterFence(self.store,guard)
        handler=build_normal_claim_handler(self.store,authorize=lambda con,a,c: a == self.authority,
                                           prepared_output_for=lambda c:selected[0],
                                           still_eligible=lambda con,c,i:i['id']==self.item['id'])
        with LedgerCommandExecutor(self.store, {'normal_claim':handler}, owner_guard=guard,
                                   connection_setup=fence.setup) as writer:
            fence.activate(writer,expected_manifest=snapshot_manifest(self.db),permit_first_fence=True)
            def cmd():
                return LedgerCommand('normal_claim',str(uuid.uuid4()),self.task,self.item['id'],0,
                                     expected_goal_revision=1,expected_plan_revision=0)
            with patch('task_outputs.Path.mkdir',side_effect=AssertionError('writer filesystem access')):
                self.assertEqual('rejected',writer.submit(cmd(),self.authority,wait=2).status)
                self.assertEqual('pending',self.store.get_task(self.task)['items'][0]['state'])
                selected[0]=current
                first=cmd()
                result=writer.submit(first,self.authority,wait=2)
                self.assertEqual('committed',result.status)
                self.assertEqual({'item_id':self.item['id'],'generation':1,'disposition':'claimed'},result.value)
                self.assertEqual(result.value,writer.submit(first,self.authority,wait=2).value)
            self.assertEqual('running',self.store.get_task(self.task)['items'][0]['state'])
            with self.store.read_snapshot() as con:
                self.assertEqual('normal',con.execute('SELECT route FROM provider_managed_prelaunch').fetchone()[0])
                self.assertEqual('reserved',con.execute('SELECT state FROM provider_slots').fetchone()[0])
                self.assertEqual(0,con.execute('SELECT COUNT(*) FROM attempts').fetchone()[0])

    def test_reserved_heartbeat_cannot_cross_attempt_registration(self):
        import provider_capacity
        claim = self.store.claim(self.task,'DSH / YonCode',lease_seconds=30)
        with self.store.tx() as con:
            provider_capacity.mark_managed_prelaunch(con,claim,'normal')
        guard=lambda: True
        scope=lambda con,a,c: a == self.authority
        fence=WriterFence(self.store,guard)
        handlers=build_task_handlers(self.store,allow_pause=lambda *_:False,allow_heartbeat=scope)
        handlers['reserved_heartbeat']=build_reserved_heartbeat_handler(self.store,authorize=scope)
        handlers['provider_attempt_start']=build_provider_start_handler(self.store,authorize=scope,
                                                                        allowed_providers=('yoncode',))
        with LedgerCommandExecutor(self.store,handlers,owner_guard=guard,connection_setup=fence.setup) as writer:
            fence.activate(writer,expected_manifest=snapshot_manifest(self.db),permit_first_fence=True)
            bind={'task_id':self.task,'item_id':self.item['id'],'generation':claim['attempt'],
                  'claim_token':claim['claim_token']}
            heartbeat=bind_reserved_heartbeat(writer,self.authority,**bind,lease_seconds=60)
            renewed=heartbeat(wait=2)
            self.assertGreater(renewed.value['lease_until'],claim['lease_until'])
            self.assertEqual('managed_prelaunch_only',renewed.value['stage'])
            start=LedgerCommand('provider_attempt_start',str(uuid.uuid4()),**{
                'task_id': self.task,'item_id':self.item['id'],'expected_generation':claim['attempt'],
                'params':{'provider':'yoncode','claim_token':claim['claim_token']}})
            registered=writer.submit(start,self.authority,wait=2)
            self.assertEqual('committed',registered.status)
            self.assertEqual('rejected',heartbeat(wait=2).status)
            running=bind_running_heartbeat(writer,self.authority,**bind,
                                           lease_seconds=90,request_id=registered.value['id'])
            self.assertGreater(running(wait=2).value['lease_until'],renewed.value['lease_until'])
            with self.store.read_snapshot() as con:
                self.assertEqual(0,con.execute('SELECT invocation_possible FROM provider_execution_identity').fetchone()[0])
                self.assertEqual(1,con.execute('SELECT COUNT(*) FROM attempts').fetchone()[0])

    def test_native_process_exit_after_commit_without_ack(self):
        source = """
import os, sys
sys.path.insert(0, sys.argv[1])
from ledger_commands import CommandHandler, CommandAuthority, LedgerCommand, LedgerCommandExecutor
from runtime import Store
db, task = sys.argv[2:]
def apply(con, auth, cmd):
    con.execute("UPDATE tasks SET title=? WHERE id=?", ("Fixed", task))
    Store.event(con, task, None, "test_command_applied", {})
    return {"title": "Fixed"}
authority = CommandAuthority("verified user", "same owner adapter", frozenset((task,)))
executor = LedgerCommandExecutor(Store.open_existing(db),
    {"fixture_set_title": CommandHandler(apply, lambda *_: True)}, owner_guard=lambda: True)
result = executor.submit(LedgerCommand("fixture_set_title", "op", task, params={"title":"Fixed"}),
                         authority, wait=2)
os._exit(91 if result.status == "committed" else 92)
"""
        p = subprocess.run([sys.executable, "-c", source, str(ROOT), str(self.db), self.task],
                           capture_output=True, timeout=8)
        self.assertEqual(91, p.returncode, p.stderr)
        self.assertEqual(b"", p.stdout)
        ex = self.executor()
        self.assertEqual({"title": "Fixed"}, ex.status("op", self.authority).value)
        self.assertEqual("committed", ex.submit(self.cmd(), self.authority, wait=2).status)
        self.assertEqual(1, sum(x["action"] == "test_command_applied"
                                for x in self.store.get_task(self.task)["events"]))

    def test_native_process_exit_before_migration_commit(self):
        new = Path(self.dir.name) / "aborted.sqlite3"
        source = """
import os,sys
from unittest.mock import patch
sys.path.insert(0, sys.argv[1])
from runtime import Store
def kill(con):
    con.execute("CREATE TABLE before_exit(ident)")
    os._exit(91)
with patch("runtime.migrate_provider_intents", side_effect=kill):
    Store.bootstrap(sys.argv[2])
"""
        p = subprocess.run([sys.executable, "-c", source, str(ROOT), str(new)],
                           capture_output=True, timeout=8)
        self.assertEqual(91, p.returncode, p.stderr)
        # Open after SQLite's hot journal is cleanly reconciled by the normal
        # writer, then assert no partial tables or user version escaped.
        with closing(sqlite3.connect(new)) as con:
            self.assertEqual(0, con.execute("PRAGMA user_version").fetchone()[0])
            self.assertEqual([], con.execute("SELECT name FROM sqlite_schema WHERE type='table'").fetchall())

    @unittest.skipUnless(os.environ.get("HEWITT_LONG_LOCK_SECONDS"),
                         "opt-in native sustained contention timing")
    def test_sustained_lock_no_duplicate_then_single_commit_in_same_owner(self):
        seconds = float(os.environ["HEWITT_LONG_LOCK_SECONDS"])
        self.assertGreaterEqual(seconds, 60)
        ex = self.executor()
        held = self.peer()
        t0 = time.monotonic()
        probes = 0
        while time.monotonic()-t0 < seconds:
            result = ex.submit(self.cmd(), self.authority, wait=2)
            self.assertEqual("contended", result.status)
            probes += 1
            time.sleep(min(2, max(0, t0+seconds-time.monotonic())))
        self.assertGreaterEqual(probes, 5)
        self.assertEqual("contended", ex.status("op", self.authority).status)
        self.assertEqual("Original", self.store.get_task(self.task)["title"])
        released = time.monotonic()
        self.release(held)
        self.assertEqual("committed", ex.submit(self.cmd(), self.authority, wait=2).status)
        self.assertLess(time.monotonic()-released, 10)
        self.assertEqual(1, sum(x["action"] == "test_command_applied"
                                for x in self.store.get_task(self.task)["events"]))

    def test_sqlite_locked_and_extended_busy_are_distinct(self):
        busy = sqlite3.OperationalError("any")
        busy.sqlite_errorcode = sqlite3.SQLITE_BUSY_SNAPSHOT
        locked = sqlite3.OperationalError("any")
        locked.sqlite_errorcode = sqlite3.SQLITE_LOCKED_SHAREDCACHE
        self.assertEqual("sqlite_busy", _sqlite_kind(busy))
        self.assertEqual("sqlite_locked", _sqlite_kind(locked))


if __name__ == "__main__":
    unittest.main()
