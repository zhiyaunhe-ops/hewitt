"""Concurrency and lifetime regressions for the shared YonCode execution pool."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import subprocess
import uuid

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import provider_capacity as capacity
from runtime import Store


class ProviderCapacityTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path=Path(self.temp.name)/"ledger.sqlite3"
        self.store=Store(self.path)
        with self.store.tx() as con:
            capacity.schema(con)

    def item(self, label="fixture"):
        task=self.store.create_task(label,"Capacity fixture only")["id"]
        return self.store.add_item(task,label,label)

    def claim(self,item,worker="DSH / YonCode"):
        return self.store.claim(item["task_id"],worker,item_key=item["key"])

    def snapshot(self):
        with self.store.tx() as con:
            return capacity.status(con)

    def attempt(self,claim):
        return self.store.attempt_start(claim["id"],claim["claim_token"],"yoncode")

    def observe(self,attempt,detail,status="unknown"):
        return self.store.attempt_finish(attempt["id"],status,detail)

    def _assert_live_capacity_scan_while_peer_writes(self, journal):
        from process_identity import capture_process
        with closing(sqlite3.connect(self.path)) as db:
            mode=db.execute('PRAGMA journal_mode='+journal).fetchone()[0]
            self.assertEqual(journal,mode)
        child_code="""
import sqlite3,sys
con=sqlite3.connect(sys.argv[1],timeout=5,isolation_level=None)
assert sys.stdin.readline().strip()=='lock'
con.execute('BEGIN IMMEDIATE')
con.execute('UPDATE tasks SET title=? WHERE id=?',('uncommitted fixture marker',sys.argv[2]))
print('locked',flush=True)
sys.stdin.readline()
con.rollback()
"""
        unbound=self.claim(self.item('live-unbound'))
        with self.store.tx() as db:
            capacity.mark_managed_prelaunch(db,unbound,'normal')
        bound=self.claim(self.item('live-bound'))
        attempt=self.attempt(bound)
        peer=subprocess.Popen([sys.executable,'-c',child_code,str(self.path),unbound['task_id']],
                              stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE,
                              text=True,encoding='utf-8')
        try:
            identity=capture_process(peer)
            self.assertIsNotNone(identity)
            native=Path(self.temp.name)/'native-attempt'
            native.mkdir()
            data={'request_id':attempt['id'],'item_id':bound['id'],'generation':bound['attempt'],
                  'provider':'yoncode','status':'running','process_id':peer.pid,'process_identity':identity,
                  'provider_session_id':'fixture-native-session','artifact_dir':str(native)}
            self.store.attempt_event(attempt['id'],data)
            (native/'run.json').write_text(json.dumps(data),encoding='utf-8')
            peer.stdin.write('lock\n')
            peer.stdin.flush()
            self.assertEqual('locked',peer.stdout.readline().strip())
            start=time.monotonic()
            result=capacity.reconcile(self.store)
            self.assertLess(time.monotonic()-start,4.0)
            self.assertEqual(2,result['capacity']['occupied'])
            self.assertEqual('executor_termination_unproven',result['results'][0]['reason'])
            self.assertEqual('current_claim_still_owned',result['unbound_results'][0]['reason'])
            self.assertTrue(all(not r['released'] for r in result['results']+result['unbound_results']))
            self.assertFalse(result['provider_called'])
            with self.store.read_snapshot() as db:
                row=db.execute('SELECT title FROM tasks WHERE id=?',(unbound['task_id'],)).fetchone()
                self.assertEqual('live-unbound',row[0])
                self.assertEqual(0,db.execute("SELECT COUNT(*) FROM events WHERE action='unstarted_capacity_released'").fetchone()[0])
        finally:
            if peer.poll() is None:
                try:
                    peer.communicate('release\n',timeout=5)
                except subprocess.TimeoutExpired:
                    peer.terminate()
                    peer.communicate(timeout=5)
            for stream in (peer.stdin,peer.stdout,peer.stderr):
                if not stream.closed:
                    stream.close()

    def test_live_capacity_scan_uses_no_writer_in_rollback_journal(self):
        self._assert_live_capacity_scan_while_peer_writes('delete')

    def test_live_capacity_scan_uses_no_writer_in_wal(self):
        self._assert_live_capacity_scan_while_peer_writes('wal')

    def test_v1_ceiling_migration_preserves_business_and_active_slots(self):
        running = self.claim(self.item("running"))
        live = self.attempt(running)
        unknown = self.claim(self.item("unproven"))
        old = self.attempt(unknown)
        self.observe(old, {"status": "unknown"})
        with self.store.tx() as con:
            for name in ("yoncode_capacity_claim_guard", "yoncode_capacity_attempt_guard"):
                con.execute(f"DROP TRIGGER {name}")
            con.execute("DROP TABLE provider_limits")
            con.execute("""CREATE TABLE provider_limits (
                provider TEXT PRIMARY KEY, max_active INTEGER NOT NULL
                CHECK(max_active BETWEEN 1 AND 10))""")
            con.execute("INSERT INTO provider_limits VALUES('yoncode',7)")
            with self.assertRaises(sqlite3.IntegrityError):
                con.execute("UPDATE provider_limits SET max_active=11")
            con.execute("DELETE FROM provider_capacity_migrations WHERE version='yoncode-capacity-ceiling-v2'")
            for statement in capacity._trigger_statements():
                con.execute(statement)
            names = ("tasks", "items", "attempts", "provider_slots", "events", "item_resources")
            def rows(db):
                return {n:[tuple(r) for r in db.execute(f"SELECT * FROM {n} ORDER BY rowid")] for n in names}
            before = rows(con)
            capacity.schema(con)
            self.assertEqual(before, rows(con))
            self.assertEqual(7, capacity.status(con)["limit"])
            self.assertEqual(2, capacity.status(con)["occupied"])
            for limit in range(11, 16):
                self.assertEqual(limit, capacity.set_limit(con, limit)["limit"])
            with self.assertRaises(ValueError):
                capacity.set_limit(con,16)
            with self.assertRaises(sqlite3.IntegrityError):
                con.execute("UPDATE provider_limits SET max_active=16")
            capacity.schema(con)
            self.assertEqual(before, rows(con))
        peer = Store(self.path)
        with peer.tx() as con:
            self.assertEqual(15, capacity.status(con)["limit"])
            self.assertEqual(2, capacity.status(con)["occupied"])
            self.assertEqual(1, con.execute("SELECT count(*) FROM provider_capacity_migrations WHERE version='yoncode-capacity-ceiling-v2'").fetchone()[0])

    def test_admission_at_fifteen_and_one_external_seat(self):
        with self.store.tx() as con:
            capacity.set_limit(con, capacity.MAX_LIMIT - 1)
        for n in range(14):
            self.assertIsNotNone(self.claim(self.item(f"managed-{n}")))
        held_for_external = self.item("external-seat")
        self.assertIsNone(self.claim(held_for_external))
        with self.store.tx() as con:
            capacity.set_limit(con, capacity.MAX_LIMIT)
        self.assertIsNotNone(self.claim(held_for_external))
        extra = self.item("sixteenth")
        self.assertIsNone(self.claim(extra))
        self.assertEqual(15, self.snapshot()["occupied"])
        self.assertEqual("pending", self.store.get_task(extra["task_id"])["items"][0]["state"])

    def test_ten_concurrent_claims_across_independent_queues_and_connections(self):
        items=[self.item(str(i)) for i in range(24)]
        barrier=threading.Barrier(len(items))

        def take(item):
            peer=Store(self.path)
            barrier.wait(timeout=10)
            try:
                return peer.claim(item["task_id"],"DSH / YonCode",item_key=item["key"])
            except sqlite3.IntegrityError as error:
                self.assertTrue(capacity.is_capacity_error(error),str(error))
                return None

        with ThreadPoolExecutor(max_workers=len(items)) as pool:
            claims=list(pool.map(take,items))
        self.assertEqual(10,sum(claim is not None for claim in claims))
        self.assertEqual(10,self.snapshot()["occupied"])
        self.assertEqual("capacity_full",self.snapshot()["reason"])
        self.assertEqual(14,sum(self.store.get_task(i["task_id"])["items"][0]["state"]=="pending" for i in items))

    def test_normal_one_shot_recovery_and_direct_attempt_share_one_budget(self):
        workers=["DSH / YonCode","DSH / YonCode one-shot","DSH / YonCode recovery"]
        claims=[self.claim(self.item(str(i)),workers[i%3]) for i in range(9)]
        external=self.claim(self.item("manual-managed-launch"),"manual launcher")
        self.attempt(external)
        self.assertEqual(10,self.snapshot()["occupied"])
        blocked=self.item("eleventh")
        try:
            result=self.claim(blocked)
        except sqlite3.IntegrityError as error:
            self.assertTrue(capacity.is_capacity_error(error))
        else:
            self.assertIsNone(result)
        self.assertEqual(10,self.snapshot()["occupied"])
        self.assertTrue(all(claims))

    def test_memory_policy_migrates_old_guards_and_rolls_back_without_releasing_unknown(self):
        held = self.claim(self.item("earlier-unknown"))
        attempt = self.attempt(held)
        self.observe(attempt, {"status": "unknown"})
        with self.store.tx() as con:
            # Represent an installed pre-policy release; even a non-default 9 is
            # kept for rollback, not treated as the new admission criterion.
            capacity.set_limit(con, 9)
            for name in ("yoncode_capacity_claim_guard", "yoncode_capacity_attempt_guard"):
                statement = next(s for s in capacity._trigger_statements() if "EXISTS " + name in s)
                con.execute("DROP TRIGGER " + name)
                con.execute(statement.replace("NOT " + capacity._MEMORY_SQL + " AND ", ""))
            before = self._capacity_business_rows(con)
            for _ in range(2):
                capacity.set_policy(con, "memory", 9)
                self.assertEqual(before, self._capacity_business_rows(con))
            with self.assertRaises(ValueError):
                capacity.set_limit(con, 10)
        items = [self.item("independent-" + str(i)) for i in range(16)]
        with patch("scheduler_pool.probe_memory", return_value={"available_mb": 3072}):
            for item in items:
                self.assertIsNotNone(self.claim(item))
            snapshot = self.snapshot()
            self.assertEqual((None, None, 17, True, 1), (snapshot["limit"], snapshot["available"],
                snapshot["occupied"], snapshot["can_start"], snapshot["states"]["unknown"]))
            self.assertIsNone(self.claim(held))
        with self.store.tx() as con:
            after = self._capacity_business_rows(con)
            rolled = capacity.set_policy(con, "fixed", 9)
            self.assertEqual((9, 17, False), (rolled["limit"], rolled["occupied"], rolled["can_start"]))
            self.assertEqual(after, self._capacity_business_rows(con))
        self.assertIsNone(self.claim(self.item("no-replay")))
        self.assertEqual(1, self.snapshot()["states"]["unknown"])

    @staticmethod
    def _capacity_business_rows(con):
        names = ("items","tasks","provider_slots","attempts","events","provider_execution_identity")
        return {name:[tuple(row) for row in con.execute("SELECT * FROM " + name + " ORDER BY rowid")]
                for name in names}

    def test_memory_reprobe_uses_exact_bytes_not_rounded_percentage_or_previous_headroom(self):
        from scheduler_pool import evaluate_admission
        with self.store.tx() as con:
            capacity.set_policy(con, "memory", 10)
        item = self.item("low")
        with patch("scheduler_pool.probe_memory") as probe:
            for value in (3071, 3072 - 1/1048576, None, float("inf"), True):
                probe.return_value = {"available_mb": value}
                self.assertIsNone(self.claim(item))
                self.assertFalse(self.snapshot()["can_start"])
            probe.side_effect = OSError("unavailable")
            self.assertIsNone(self.claim(item))
            probe.side_effect = None
            probe.return_value = {"available_mb": 3072, "used_percent": 99}
            for pool in ("browser", "non_browser"):
                snapshot = evaluate_admission(self.store, pool=pool, memory_probe=probe)
                self.assertTrue(snapshot["admitted"])
                self.assertTrue(snapshot["limits"]["memory_gate"])
                self.assertIsNone(snapshot["limits"]["max_yoncode_executions"])
            self.assertEqual(1, self.claim(item)["attempt"])

    def test_windows_commit_headroom_independent_of_available_ram(self):
        for free, reason in [(None, "commit_unavailable"), (16383.9, "low_commit_memory"), (16384, None)]:
            sample = dict(available_mb=3072, commit_free_mb=free)
            self.assertEqual(capacity.memory_admission(sample), (3072, reason))
        with self.store.tx() as con:
            capacity.set_policy(con, "memory", 10)
        with patch("scheduler_pool.probe_memory", return_value=dict(available_mb=12000, commit_free_mb=400)):
            status = self.snapshot()
            self.assertFalse(status["can_start"])
            self.assertEqual(capacity.waiting_reason(status)["resource"], "commit_memory")

    def test_one_memory_mode_original_claim_wins_under_concurrency(self):
        with self.store.tx() as con:
            capacity.set_policy(con, "memory", 10)
        item = self.item("race")
        start = threading.Barrier(6)
        def take(_):
            start.wait(10)
            return Store.open_existing(self.path).claim(item["task_id"], "DSH / YonCode", item_key=item["key"])
        with patch("scheduler_pool.probe_memory", return_value={"available_mb": 3072}):
            with ThreadPoolExecutor(max_workers=6) as pool:
                self.assertEqual(1, sum(result is not None for result in pool.map(take, range(6))))
            self.assertEqual(1, self.snapshot()["occupied"])

    @unittest.skipUnless(sys.platform == "win32", "Native DSH lock is Windows-only")
    def test_memory_policy_cli_rejects_live_owner_and_mismatched_binding(self):
        binding = self.path.with_suffix(".json")
        task = self.item()["task_id"]
        script = Path(__file__).resolve().parents[1] / "capacity_external.py"
        cmd = [sys.executable, str(script), str(self.path), "policy", "memory", "--binding", str(binding),
               "--expect-limit", "10"]
        def operate():
            return subprocess.run(cmd, capture_output=True, text=True, timeout=15)
        binding.write_text(json.dumps({"db":str(binding), "queue":task}))
        self.assertIn("must match", operate().stderr)
        binding.write_text(json.dumps({"db":str(self.path), "queue":task}))
        import msvcrt
        with self.path.with_suffix(".dsh-worker.lock").open("a+b") as lock:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            self.assertIn("owner still active", operate().stderr)
        self.assertEqual("fixed", self.snapshot()["mode"])
        result = operate()
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual("memory", json.loads(result.stdout)["mode"])
        self.assertEqual("memory", self.snapshot()["mode"])

    def test_policy_rejects_a_different_budget_or_an_unrecognized_guard(self):
        with self.store.tx() as con:
            with self.assertRaisesRegex(ValueError, "Stored YonCode limit changed"):
                capacity.set_policy(con, "memory", 8)
            con.execute("DROP TRIGGER yoncode_capacity_attempt_guard")
        with self.assertRaisesRegex(ValueError, "unrecognized provider guard"):
            with self.store.tx() as con:
                capacity.set_policy(con, "memory", 10)
        self.assertEqual("fixed", self.snapshot()["mode"])

    def test_legacy_sql_claim_and_attempt_cannot_exceed_limit(self):
        with self.store.tx() as con:
            capacity.set_limit(con,1)
        held=self.claim(self.item("held"))
        old=self.item("legacy")
        with self.assertRaisesRegex(sqlite3.IntegrityError,"capacity is full"):
            with self.store.tx() as con:
                con.execute("UPDATE items SET state='running',worker='DSH / YonCode',attempt=1,claim_token='old',lease_until=? WHERE id=?",
                            (time.time()+300,old["id"]))
        manual=self.claim(old,"old manual launcher")
        with self.assertRaisesRegex(sqlite3.IntegrityError,"capacity is full"):
            self.attempt(manual)
        self.assertEqual(1,self.snapshot()["occupied"])
        self.assertEqual(held["id"],self.store.get_task(held["task_id"])["items"][0]["id"])

    def test_terminal_executor_frees_slot_but_business_lock_is_retained(self):
        item=self.item("uncertain-business")
        conflict=self.item("same-template")
        for row in (item,conflict):
            self.store.set_resources(row["id"],["template:held"])
        claim=self.claim(item)
        attempt=self.attempt(claim)
        self.observe(attempt,{"status":"finished","returncode":0,"process_id":123})
        self.store.abandon(item["id"],claim["claim_token"],"Result still needs business review")
        self.assertEqual(0,self.snapshot()["occupied"])
        current=self.store.get_task(item["task_id"])["items"][0]
        self.assertEqual("needs_verification",current["state"])
        self.assertEqual(conflict["id"], self.claim(conflict)["id"])
        self.assertIsNotNone(self.claim(self.item("independent")))

    def test_unknown_or_boolean_returncode_does_not_release_capacity(self):
        for detail in ({"status":"unknown"}, {"status":"finished","returncode":True},
                       {"status":"not_started","process_id":123}):
            claim=self.claim(self.item(str(detail)))
            attempt=self.attempt(claim)
            self.observe(attempt,detail)
            self.store.abandon(claim["id"],claim["claim_token"],"Executor exit not proved")
        self.assertEqual(3,self.snapshot()["occupied"])
        self.assertEqual(3,self.snapshot()["states"]["unknown"])

    def test_expired_claim_with_no_attempt_is_not_automatically_released(self):
        claim=self.claim(self.item())
        with self.store.tx() as con:
            con.execute("UPDATE items SET lease_until=? WHERE id=?",(time.time()-5,claim["id"]))
        self.store.scheduler_tick()
        self.assertEqual(1,self.snapshot()["occupied"])
        with self.store.tx() as con:
            capacity.schema(con)
        self.assertEqual(1,self.snapshot()["occupied"])

    def test_abandoned_managed_prelaunch_reconciles_without_business_mutation(self):
        claim=self.claim(self.item("managed-prelaunch"))
        with self.store.tx() as con:
            capacity.mark_managed_prelaunch(con,claim,"normal")
        self.assertFalse(capacity.reconcile(self.store)["unbound_results"][0]["released"])
        with self.store.tx() as con:
            con.execute("UPDATE items SET lease_until=? WHERE id=?",(time.time()-5,claim["id"]))
        self.store.scheduler_tick()
        with self.store.tx() as con:
            before=dict(con.execute("SELECT * FROM items WHERE id=?",(claim["id"],)).fetchone())
        result=capacity.reconcile(self.store)
        self.assertTrue(result["unbound_results"][0]["released"])
        self.assertEqual(0,result["capacity"]["occupied"])
        with self.store.tx() as con:
            self.assertEqual(before,dict(con.execute("SELECT * FROM items WHERE id=?",(claim["id"],)).fetchone()))
            self.assertEqual(1,con.execute("SELECT count(*) FROM events WHERE action='unstarted_capacity_released'").fetchone()[0])
        self.assertEqual([],capacity.reconcile(self.store)["unbound_results"])
        self.assertIsNotNone(self.claim(self.item("next-independent")))

    def test_unmarked_historical_prelaunch_is_not_released_by_expiration(self):
        claim=self.claim(self.item("historical-unproven"))
        with self.store.tx() as con:
            con.execute("UPDATE items SET lease_until=? WHERE id=?",(time.time()-5,claim["id"]))
        self.store.scheduler_tick()
        result=capacity.reconcile(self.store)
        self.assertEqual("historical_prelaunch_provenance_missing",result["unbound_results"][0]["reason"])
        self.assertEqual(1,result["capacity"]["occupied"])

    def test_exact_historical_preattempt_failure_releases_after_owner_expires(self):
        claim=self.claim(self.item("historical-failed"))
        directory=Path(self.store.db).parent/"dsh-preattempt-failures"
        directory.mkdir()
        receipt={"item_id":claim["id"],"generation":claim["attempt"],"stage":"attempt_start",
                 "observed_at":time.time(),"provider_invoked":False,"attempt_recording":"not_confirmed",
                 "reservation_release":"unconfirmed","cleanup_error":{"operation":"cancel_unstarted"}}
        path=directory/f"{claim['id']}-g{claim['attempt']}-fixture.json"
        path.write_text(json.dumps(receipt),encoding="utf-8")
        self.assertFalse(capacity.reconcile(self.store)["unbound_results"][0]["released"])
        with self.store.tx() as con:
            con.execute("UPDATE items SET lease_until=? WHERE id=?",(time.time()-5,claim["id"]))
        self.store.scheduler_tick()
        self.assertTrue(capacity.reconcile(self.store)["unbound_results"][0]["released"])

    def _historical_proof(self, claim, **override):
        directory=Path(self.store.db).parent/'dsh-preattempt-failures'
        directory.mkdir(exist_ok=True)
        evidence={'item_id':claim['id'],'generation':claim['attempt'],'stage':'attempt_start',
                  'observed_at':time.time(),'provider_invoked':False,'attempt_recording':'not_confirmed',
                  'reservation_release':'unconfirmed','cleanup_error':{'operation':'cancel_unstarted'}}
        path=directory/f"{claim['id']}-g{claim['attempt']}-fixture.json"
        path.write_text(json.dumps({**evidence,**override}),encoding='utf-8')

    def test_legacy_no_proof_skips_writer_and_consumes_late_exact_marker_next_tick(self):
        with closing(sqlite3.connect(self.path)) as con:
            self.assertEqual('wal',con.execute('PRAGMA journal_mode=WAL').fetchone()[0])
        claim=self.claim(self.item('historical-with-late-proof'))
        self.store.abandon(claim['id'],claim['claim_token'],'Fixture owner ended without a known effect')
        child_code="""
import sqlite3,sys
con=sqlite3.connect(sys.argv[1],timeout=5,isolation_level=None)
con.execute('BEGIN IMMEDIATE')
con.execute('UPDATE tasks SET title=? WHERE id=?',('uncommitted old owner probe',sys.argv[2]))
print('locked',flush=True)
sys.stdin.readline()
con.rollback()
"""
        peer=subprocess.Popen([sys.executable,'-c',child_code,str(self.path),claim['task_id']],
                              stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True)
        try:
            self.assertEqual('locked',peer.stdout.readline().strip())
            started=time.monotonic()
            absent=capacity.reconcile(self.store)['unbound_results'][0]
            self.assertLess(time.monotonic()-started,4.0)
            self.assertEqual('historical_prelaunch_provenance_missing',absent['reason'])
            self.assertFalse(absent['released'])
            self._historical_proof(claim,provider_invoked=True)
            wrong=capacity.reconcile(self.store)['unbound_results'][0]
            self.assertEqual(absent,wrong)
            # The valid file arrives while the unrelated writer is still alive.
            # Release is tested only after it relinquishes SQLite, next tick.
            self._historical_proof(claim)
            self.assertIsNone(peer.poll())
        finally:
            if peer.poll() is None:
                try:
                    peer.communicate('release\n',timeout=5)
                except subprocess.TimeoutExpired:
                    peer.terminate()
                    peer.communicate(timeout=5)
            for stream in (peer.stdin,peer.stdout,peer.stderr):
                if not stream.closed:
                    stream.close()
        self.assertEqual(0,peer.returncode)
        settled=capacity.reconcile(self.store)['unbound_results'][0]
        self.assertTrue(settled['released'])
        self.assertTrue(settled['reason'].startswith('exact_dsh_preattempt_failure:'))
        self.assertEqual(claim['attempt'],settled['generation'])
        self.assertEqual([],capacity.reconcile(self.store)['unbound_results'])
        self.assertEqual('needs_verification',self.store.get_task(claim['task_id'])['items'][0]['state'])

    def test_late_marker_cannot_free_running_sid_but_next_tick_after_owner_can(self):
        item=self.item('prelaunch-sid-still-live')
        claim=self.store.claim(item['task_id'],'DSH / YonCode',session_id='fixture.active-sid',item_key=item['key'])
        self._historical_proof(claim)
        live=capacity.reconcile(self.store)['unbound_results'][0]
        self.assertEqual('current_claim_still_owned',live['reason'])
        self.assertFalse(live['released'])
        with self.store.read_snapshot() as con:
            observed=con.execute('SELECT state,session_id,attempt FROM items WHERE id=?',(claim['id'],)).fetchone()
            self.assertEqual(('running','fixture.active-sid',claim['attempt']),tuple(observed))
        self.store.abandon(claim['id'],claim['claim_token'],'Known fixture owner exited; keep business unverified')
        released=capacity.reconcile(self.store)['unbound_results'][0]
        self.assertTrue(released['released'])
        self.assertEqual(claim['attempt'],released['generation'])
        self.assertEqual('needs_verification',self.store.get_task(item['task_id'])['items'][0]['state'])

    def test_managed_prelaunch_with_registered_attempt_is_not_reclaimed(self):
        claim=self.claim(self.item("managed-started"))
        with self.store.tx() as con:
            capacity.mark_managed_prelaunch(con,claim,"normal")
        self.attempt(claim)
        with self.store.tx() as con:
            con.execute("UPDATE items SET lease_until=? WHERE id=?",(time.time()-5,claim["id"]))
        self.store.scheduler_tick()
        result=capacity.reconcile(self.store)
        self.assertEqual([],result["unbound_results"])
        self.assertEqual(1,result["capacity"]["occupied"])

    def test_explicit_thread_start_failure_releases_only_unstarted_generation(self):
        claim=self.claim(self.item())
        with self.store.tx() as con:
            self.assertFalse(capacity.cancel_unstarted(con,claim["id"],claim["attempt"],"wrong-token","Thread never started"))
            self.assertTrue(capacity.cancel_unstarted(con,claim["id"],claim["attempt"],claim["claim_token"],"Thread never started"))
        self.assertEqual(0,self.snapshot()["occupied"])
        claim2=self.claim(self.item("started"))
        self.attempt(claim2)
        with self.store.tx() as con:
            self.assertFalse(capacity.cancel_unstarted(con,claim2["id"],claim2["attempt"],claim2["claim_token"],"No guessed release"))
        self.assertEqual(1,self.snapshot()["occupied"])

    def test_stale_executor_callback_cannot_release_a_new_generation(self):
        item=self.item()
        first=self.claim(item)
        old=self.attempt(first)
        self.observe(old,{"status":"finished","returncode":0})
        self.store.abandon(item["id"],first["claim_token"],"Fixture needs another turn")
        self.store.resolve(item["id"],"retry","Fixture reviewer requests next turn")
        second=self.claim(item)
        new=self.attempt(second)
        self.assertEqual(1,self.snapshot()["occupied"])
        # Delayed legacy callback updates the original immutable request only.
        with self.store.tx() as con:
            con.execute("UPDATE attempts SET detail=? WHERE id=?",(json.dumps({"status":"failed","returncode":7}),old["id"]))
        self.assertEqual(1,self.snapshot()["occupied"])
        with self.store.tx() as con:
            current=con.execute("SELECT * FROM provider_slots WHERE request_id=?",(new["id"],)).fetchone()
        self.assertEqual("starting",current["state"])
        self.assertEqual(second["attempt"],current["generation"])

    def test_old_client_terminal_update_requires_exact_positive_no_invoke_witness(self):
        claim=self.claim(self.item())
        attempt=self.attempt(claim)
        with self.store.tx() as con:
            con.execute("UPDATE attempts SET status='unknown',detail=? WHERE id=?",
                        (json.dumps({"status":"not_started","process_id":None}),attempt["id"]))
        self.assertEqual(1,self.snapshot()["occupied"])
        witness={"request_id":attempt["id"],"item_id":claim["id"],"generation":claim["attempt"],
                 "provider":"yoncode","status":"not_started","provider_invoked":False,
                 "launch_stage":"prelaunch_no_invoke","process_id":None}
        for wrong in ({"generation":True},{"provider_invoked":0},{"launch_stage":"starting"},
                      {"request_id":"wrong"},{"item_id":"wrong"}):
            with self.store.tx() as con:
                con.execute("UPDATE attempts SET detail=? WHERE id=?",
                            (json.dumps({**witness,**wrong}),attempt["id"]))
            self.assertEqual(1,self.snapshot()["occupied"])
        with self.store.tx() as con:
            con.execute("UPDATE attempts SET detail=? WHERE id=?",
                        (json.dumps(witness),attempt["id"]))
        self.assertEqual(0,self.snapshot()["occupied"])
        # Old metadata must not revive a released reservation.
        with self.store.tx() as con:
            con.execute("UPDATE attempts SET detail=? WHERE id=?",(json.dumps({"status":"running"}),attempt["id"]))
        self.assertEqual(0,self.snapshot()["occupied"])

    def test_real_live_process_cannot_be_freed_by_false_no_start_either_path(self):
        from process_identity import capture_process
        child=subprocess.Popen([sys.executable,"-c","import time; time.sleep(60)"])
        try:
            claim=self.claim(self.item("real-live"))
            attempt=self.attempt(claim)
            directory=Path(self.temp.name)/"live"
            directory.mkdir()
            identity=capture_process(child)
            self.assertIsNotNone(identity)
            known={"request_id":attempt["id"],"item_id":claim["id"],"generation":claim["attempt"],
                   "provider":"yoncode","status":"running","process_id":child.pid,
                   "process_identity":identity,"provider_session_id":"native-live",
                   "artifact_dir":str(directory)}
            # Reproduce the Windows reviewer's legacy PID-only counterexample
            # before recording a creation identity or normalized session ID.
            legacy={key:value for key,value in known.items()
                    if key not in ("process_identity","provider_session_id")}
            path=directory/"run.json"
            with self.store.tx() as con:
                con.execute("UPDATE attempts SET detail=? WHERE id=?",(json.dumps(legacy),attempt["id"]))
            old_false={**legacy,"status":"not_started","process_id":None}
            path.write_text(json.dumps(old_false),encoding="utf-8")
            self.assertFalse(capacity.reconcile(self.store)["results"][0]["released"])
            with self.store.tx() as con:
                con.execute("UPDATE attempts SET detail=? WHERE id=?",(json.dumps(old_false),attempt["id"]))
            self.assertEqual(1,self.snapshot()["occupied"])
            self.assertIsNone(child.poll())
            # Include the legacy detail SID even if the normalized SID column
            # was never populated.
            with self.store.tx() as con:
                con.execute("UPDATE attempts SET detail=? WHERE id=?",(json.dumps(known),attempt["id"]))
            false_receipt={**known,"status":"not_started","process_id":None,
                           "process_identity":None,"provider_session_id":None,
                           "provider_invoked":False,"launch_stage":"prelaunch_no_invoke"}
            path=directory/"run.json"
            path.write_text(json.dumps(false_receipt),encoding="utf-8")
            self.assertFalse(capacity.reconcile(self.store)["results"][0]["released"])
            self.assertEqual(1,self.snapshot()["occupied"])
            # An intermediate callback with missing identity cannot erase the
            # stored positive evidence, nor can a restart of Store.
            erased={"status":"unknown","artifact_dir":str(directory)}
            with self.store.tx() as con:
                con.execute("UPDATE attempts SET detail=? WHERE id=?",(json.dumps(erased),attempt["id"]))
            self.store=Store(self.path)
            self.assertFalse(capacity.reconcile(self.store)["results"][0]["released"])
            with self.store.tx() as con:
                con.execute("UPDATE attempts SET status='unknown',detail=? WHERE id=?",
                            (json.dumps(false_receipt),attempt["id"]))
                evidence=con.execute("SELECT * FROM provider_execution_identity WHERE request_id=?",
                                     (attempt["id"],)).fetchone()
                self.assertEqual(child.pid,evidence["process_id"])
                self.assertEqual(identity,evidence["process_identity"])
                self.assertEqual("native-live",evidence["session_id"])
            self.assertEqual(1,self.snapshot()["occupied"])
            self.assertIsNone(child.poll())
            self.assertFalse(capacity.reconcile(self.store)["results"][0]["released"])
        finally:
            if child.poll() is None:
                child.terminate()
            child.wait(timeout=10)
        # A real terminal receipt for the original identity still releases.
        terminal={**known,"status":"finished" if child.returncode==0 else "failed",
                  "returncode":child.returncode}
        path.write_text(json.dumps(terminal),encoding="utf-8")
        self.assertTrue(capacity.reconcile(self.store)["results"][0]["released"])
        self.assertEqual(0,self.snapshot()["occupied"])

    def test_exact_positive_no_invoke_artifact_releases_bound_prelaunch(self):
        claim=self.claim(self.item("prelaunch-artifact"))
        attempt=self.attempt(claim)
        directory=Path(self.temp.name)/"not-started"
        directory.mkdir()
        base={"request_id":attempt["id"],"item_id":claim["id"],"generation":claim["attempt"],
              "provider":"yoncode","artifact_dir":str(directory)}
        self.store.attempt_event(attempt["id"],{**base,"status":"preparing"})
        path=directory/"run.json"
        path.write_text(json.dumps({**base,"status":"not_started","process_id":None}),encoding="utf-8")
        self.assertFalse(capacity.reconcile(self.store)["results"][0]["released"])
        path.write_text(json.dumps({**base,"status":"not_started","provider_invoked":False,
                    "launch_stage":"prelaunch_no_invoke","process_id":None}),encoding="utf-8")
        self.assertTrue(capacity.reconcile(self.store)["results"][0]["released"])
        self.assertEqual(0,self.snapshot()["occupied"])

    def test_conflicting_nonnull_identity_never_replaces_original(self):
        claim=self.claim(self.item("identity-conflict"))
        attempt=self.attempt(claim)
        base={"request_id":attempt["id"],"item_id":claim["id"],"generation":claim["attempt"],"provider":"yoncode"}
        first={**base,"status":"running","process_id":100,"process_identity":"birth-one",
               "provider_session_id":"legacy-one"}
        second={**first,"process_id":200,"process_identity":"birth-two","provider_session_id":"legacy-two"}
        with self.store.tx() as con:
            for record in (first,second,{"status":"unknown"}):
                con.execute("UPDATE attempts SET detail=? WHERE id=?",(json.dumps(record),attempt["id"]))
            terminal={**first,"status":"finished","returncode":0}
            self.assertFalse(capacity.reconcile_attempt(con,attempt["id"],terminal))
            con.execute("UPDATE attempts SET detail=? WHERE id=?",(json.dumps(terminal),attempt["id"]))
            sticky=con.execute("SELECT * FROM provider_execution_identity WHERE request_id=?",(attempt["id"],)).fetchone()
            self.assertEqual((100,"birth-one","legacy-one",1),
                             (sticky["process_id"],sticky["process_identity"],sticky["session_id"],sticky["conflict"]))
        self.assertEqual(1,self.snapshot()["occupied"])

    def test_invocation_boundary_without_pid_is_sticky(self):
        claim=self.claim(self.item("invocation-possible"))
        attempt=self.attempt(claim)
        known={"request_id":attempt["id"],"item_id":claim["id"],"generation":claim["attempt"],
               "provider":"yoncode"}
        self.store.attempt_event(attempt["id"],{**known,"status":"starting",
                                 "launch_stage":"invoke_committed","provider_invoked":True})
        with self.store.tx() as con:
            con.execute("UPDATE attempts SET detail=? WHERE id=?",
                        (json.dumps({"status":"unknown"}),attempt["id"]))
            witness={**known,"status":"not_started","provider_invoked":False,
                     "launch_stage":"prelaunch_no_invoke"}
            self.assertFalse(capacity.reconcile_attempt(con,attempt["id"],witness))
            con.execute("UPDATE attempts SET detail=? WHERE id=?",(json.dumps(witness),attempt["id"]))
        self.assertEqual(1,self.snapshot()["occupied"])

    def test_terminal_proof_for_another_request_or_generation_is_not_credited(self):
        claim=self.claim(self.item())
        attempt=self.attempt(claim)
        for wrong in ({"request_id":"some-other-request"}, {"generation":claim["attempt"]+1},
                      {"item_id":"some-other-item"}, {"generation":True}):
            with self.store.tx() as con:
                con.execute("UPDATE attempts SET detail=? WHERE id=?",
                            (json.dumps({"status":"finished","returncode":0,**wrong}),attempt["id"]))
            self.assertEqual(1,self.snapshot()["occupied"])
        with self.store.tx() as con:
            con.execute("UPDATE attempts SET detail=? WHERE id=?",
                        (json.dumps({"status":"finished","returncode":0,"request_id":attempt["id"],
                                     "item_id":claim["id"],"generation":claim["attempt"]}),attempt["id"]))
        self.assertEqual(0,self.snapshot()["occupied"])

    def test_reservation_is_idempotent_and_rolls_back_with_the_claim_transaction(self):
        item=self.item()
        token=str(uuid.uuid4())
        try:
            with self.store.tx() as con:
                self.assertTrue(capacity.reserve(con,item["id"],1,token))
                self.assertTrue(capacity.reserve(con,item["id"],1,token))
                self.assertFalse(capacity.reserve(con,item["id"],1,"different-token"))
                self.assertEqual(1,capacity.status(con)["occupied"])
                raise RuntimeError("Fixture rollback")
        except RuntimeError:
            pass
        self.assertEqual(0,self.snapshot()["occupied"])

    def test_migration_counts_recorded_executors_not_review_only_items(self):
        other=Store(Path(self.temp.name)/"old-ledger.sqlite3")
        task=other.create_task("legacy","Legacy recorded executors")["id"]
        for index,detail in enumerate(({"status":"running"},{"status":"finished","returncode":0},None)):
            item=other.add_item(task,str(index),str(index))
            claim=other.claim(task,"DSH / YonCode",item_key=item["key"])
            if detail is not None:
                attempt=other.attempt_start(item["id"],claim["claim_token"],"yoncode")
                other.attempt_finish(attempt["id"],"unknown",detail)
            other.abandon(item["id"],claim["claim_token"],"Business review remains")
        with other.tx() as con:
            # Reproduce installation on an older ledger without this module.
            for row in con.execute("SELECT name FROM sqlite_master WHERE type='trigger' AND name LIKE 'yoncode_capacity_%'").fetchall():
                con.execute('DROP TRIGGER "'+row["name"]+'"')
            con.execute("DROP TABLE IF EXISTS provider_slots")
            con.execute("DROP TABLE IF EXISTS provider_limits")
            con.execute("DROP TABLE IF EXISTS provider_capacity_migrations")
            capacity.schema(con)
            view=capacity.status(con)
        self.assertEqual(1,view["occupied"])
        self.assertEqual(1,view["states"]["unknown"])
        self.assertTrue(all(i["state"]=="needs_verification" for i in other.get_task(task)["items"]))

    def test_archived_attempts_are_diagnostics_not_current_capacity(self):
        item=self.item("archived")
        claim=self.claim(item)
        attempt=self.attempt(claim)
        self.observe(attempt,{"status":"unknown"})
        with self.store.tx() as con:
            con.execute("UPDATE items SET state='completed' WHERE id=?",(item["id"],))
            # Known post-upgrade executor still holds its slot.
            self.assertEqual(1,capacity.status(con)["occupied"])
            for row in con.execute("SELECT name FROM sqlite_master WHERE type='trigger' AND name LIKE 'yoncode_capacity_%'").fetchall():
                con.execute('DROP TRIGGER "'+row["name"]+'"')
            con.execute("DROP TABLE provider_slots")
            con.execute("DELETE FROM provider_capacity_migrations")
            capacity.schema(con)
            view=capacity.status(con)
        self.assertEqual(0,view["occupied"])
        self.assertEqual(1,view["historical_unconfirmed_count"])

    def test_later_terminal_artifact_reconciles_only_matching_process(self):
        item=self.item()
        claim=self.claim(item)
        attempt=self.attempt(claim)
        directory=Path(self.temp.name)/"attempt"
        directory.mkdir()
        self.store.attempt_event(attempt["id"],{"status":"running","process_id":321,
            "provider_session_id":"native-fixture-session","artifact_dir":str(directory)})
        self.store.attempt_finish(attempt["id"],"unknown",{"status":"unknown"})
        self.store.abandon(item["id"],claim["claim_token"],"Leave original business review untouched")
        run={"request_id":attempt["id"],"item_id":item["id"],"generation":claim["attempt"],
             "provider":"yoncode","provider_session_id":"native-fixture-session",
             "status":"finished","returncode":0,"process_id":999}
        (directory/"run.json").write_text(json.dumps(run))
        self.assertFalse(capacity.reconcile(self.store)["results"][0]["released"])
        self.assertEqual(1,self.snapshot()["occupied"])
        run["process_id"]=321
        (directory/"run.json").write_text(json.dumps(run))
        result=capacity.reconcile(self.store)
        self.assertTrue(result["results"][0]["released"])
        self.assertEqual(0,self.snapshot()["occupied"])
        self.assertEqual("needs_verification",self.store.get_task(item["task_id"])["items"][0]["state"])

    def test_registered_external_process_consumes_one_real_seat_then_releases(self):
        # The production implementation must observe the actual OS process,
        # not a fabricated PID or arbitrary elapsed-time threshold.
        process=subprocess.Popen([sys.executable,"-c","import time; time.sleep(60)"])
        try:
            with self.store.tx() as con:
                capacity.set_limit(con,1)
            registered=capacity.register_external(self.store,process.pid,"external fixture")
            self.assertEqual(1,registered["capacity"]["external_occupied"])
            self.assertEqual(1,registered["capacity"]["occupied"])
            self.assertEqual(0,registered["capacity"]["available"])
            self.assertEqual(registered["identity"],capacity.register_external(self.store,process.pid,"same fixture")["identity"])
            self.assertIsNone(self.claim(self.item("blocked-by-external")))
            self.assertFalse(capacity.reconcile(self.store)["external_results"][0]["released"])
        finally:
            if process.poll() is None:
                process.terminate()
            process.wait(timeout=10)
        result=capacity.reconcile(self.store)
        self.assertTrue(result["external_results"][0]["released"])
        self.assertEqual(0,result["capacity"]["occupied"])
        self.assertIsNotNone(self.claim(self.item("after-external-exit")))

    def test_same_process_managed_and_external_is_counted_once(self):
        claim=self.claim(self.item("managed-external"))
        attempt=self.attempt(claim)
        seen={"state":"live","host":"fixture","identity":"fixture:123:birth"}
        with patch.object(capacity,"observe_process",return_value=seen):
            capacity.register_external(self.store,123,"external fixture")
            self.assertEqual(2,self.snapshot()["occupied"])
            self.store.attempt_event(attempt["id"],{"status":"running","process_id":123,
                "process_identity":seen["identity"],"provider_session_id":"sid"})
            current=self.snapshot()
            self.assertEqual(1,current["occupied"])
            self.assertEqual(0,current["external_occupied"])
            self.assertEqual(1,current["managed_occupied"])

    def test_lost_terminal_receipt_releases_only_exact_local_process_after_owner_ends(self):
        claim=self.claim(self.item("lost-exit"))
        attempt=self.attempt(claim)
        directory=Path(self.temp.name)/"lost-exit"
        directory.mkdir()
        run={"request_id":attempt["id"],"item_id":claim["id"],"generation":claim["attempt"],
             "provider":"yoncode","provider_session_id":"sid","status":"running",
             "process_id":123,"process_identity":"fixture:123:old","artifact_dir":str(directory)}
        self.store.attempt_event(attempt["id"],run)
        (directory/"run.json").write_text(json.dumps(run),encoding="utf-8")
        gone={"state":"live","host":"fixture","identity":"fixture:123:new"}
        with patch.object(capacity,"observe_process",return_value=gone):
            self.assertFalse(capacity.reconcile(self.store)["results"][0]["released"])
        self.store.abandon(claim["id"],claim["claim_token"],"business effects still uncertain")
        with self.store.tx() as con:
            before=dict(con.execute("SELECT * FROM attempts WHERE id=?",(attempt["id"],)).fetchone())
        for seen in ({"state":"unknown","host":"fixture","identity":None},
                     {"state":"exited","host":"another-host","identity":None}):
            with patch.object(capacity,"observe_process",return_value=seen):
                self.assertFalse(capacity.reconcile(self.store)["results"][0]["released"])
        with patch.object(capacity,"observe_process",return_value=gone):
            result=capacity.reconcile(self.store)
        self.assertTrue(result["results"][0]["released"])
        self.assertEqual(0,result["capacity"]["occupied"])
        with self.store.tx() as con:
            self.assertEqual(before,dict(con.execute("SELECT * FROM attempts WHERE id=?",(attempt["id"],)).fetchone()))
        self.assertEqual("needs_verification",self.store.get_task(claim["task_id"])["items"][0]["state"])

    def test_limit_is_shared_persistent_and_never_above_fifteen(self):
        with self.store.tx() as con:
            capacity.set_limit(con,3)
            for invalid in (0,16,True,1.5):
                with self.assertRaises(ValueError):
                    capacity.set_limit(con,invalid)
        peer=Store(self.path)
        with peer.tx() as con:
            capacity.schema(con)
            self.assertEqual(3,capacity.status(con)["limit"])

    def test_full_capacity_keeps_recovery_intent_queued(self):
        sys.path.insert(0,str(Path(__file__).resolve().parents[2]/"dsh"))
        import recovery_dispatch
        item=self.item("recovery")
        self.store.set_resources(item["id"],["template:recovery"])
        prior=self.claim(item)
        attempt=self.attempt(prior)
        directory=Path(self.temp.name)/"recovery-attempt"
        directory.mkdir()
        run={"request_id":attempt["id"],"item_id":item["id"],"generation":prior["attempt"],
             "provider":"yoncode","provider_session_id":"native-recovery-session",
             "status":"finished","returncode":0,"process_id":321,"artifact_dir":str(directory)}
        (directory/"run.json").write_text(json.dumps(run))
        self.observe(attempt,run)
        self.store.abandon(item["id"],prior["claim_token"],"Actual business result still uncertain")
        queued=recovery_dispatch.enqueue(self.store,item["task_id"],item["id"],prior["attempt"],
                                          "Reconcile saved original before writing")
        with self.store.tx() as con:
            capacity.set_limit(con,1)
        self.claim(self.item("occupies-capacity"))
        result=recovery_dispatch.claim_requested(self.store,{"queue":item["task_id"]},eligible=lambda con,item:True)
        self.assertIsNone(result)
        current=recovery_dispatch.status(self.store,item["id"])
        self.assertEqual(queued["id"],current["id"])
        self.assertEqual("queued",current["state"])
        self.assertIsNone(current["error"])

    def test_terminal_callback_after_business_reconciliation_frees_its_slot(self):
        item=self.item("completed-before-executor-cleanup")
        claim=self.claim(item)
        attempt=self.attempt(claim)
        metadata={"request_id":attempt["id"],"item_id":item["id"],"generation":claim["attempt"],
                  "provider":"yoncode","provider_session_id":"native-cleanup-session",
                  "status":"running","process_id":321}
        self.store.attempt_event(attempt["id"],metadata)
        # Another legitimate business-result consumer settles the item before
        # the provider context manager has returned its process exit code.
        with self.store.tx() as con:
            con.execute("UPDATE items SET state='completed' WHERE id=?",(item["id"],))
        # Observation must not implicitly reconcile the provider attempt.
        self.store.get_task(item["task_id"])
        self.assertEqual("running",self.store.list_attempts(item["task_id"])[0]["status"])
        self.store.recover()
        self.assertEqual("reconciled",self.store.list_attempts(item["task_id"])[0]["status"])
        self.assertEqual(1,self.snapshot()["occupied"])
        metadata.update(status="finished",returncode=0)
        self.store.attempt_finish(attempt["id"],"unknown",metadata)
        self.assertEqual(0,self.snapshot()["occupied"])
        self.assertEqual("completed",self.store.get_task(item["task_id"])["items"][0]["state"])


if __name__=="__main__":
    unittest.main()
