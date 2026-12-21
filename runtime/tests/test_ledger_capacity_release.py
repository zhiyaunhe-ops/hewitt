"""Exact native physical exit only, while a newer business generation remains live."""
from pathlib import Path
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
import uuid

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from ledger_capacity_release import build_bound_capacity_release_handler,prepare_bound_capacity_observation
from ledger_commands import CommandAuthority,LedgerCommand,LedgerCommandExecutor
from ledger_writer_fence import WriterFence,snapshot_manifest
from process_identity import capture_process,observe_process
from runtime import Store, TaskError
import provider_capacity


class BoundCapacityTests(unittest.TestCase):
    def test_real_live_pid_not_released_and_exact_older_exit_leaves_newer_owner(self):
        with tempfile.TemporaryDirectory() as root:
            store=Store.bootstrap(Path(root)/'fenced.db')
            task=store.create_task('Capacity fixture','isolated test only')['id']
            item=store.add_item(task,'live','Synthetic work only')
            old=store.claim(task,'DSH / YonCode',item_key=item['key'])
            attempt=store.attempt_start(old['id'],old['claim_token'],'yoncode')
            artifact=Path(root)/'old-attempt'; artifact.mkdir()
            child=subprocess.Popen([sys.executable,'-c','import sys;sys.stdin.read()'],
                                   stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE)
            try:
                process_identity=capture_process(child)
                self.assertIsNotNone(process_identity)
                run={'request_id':attempt['id'],'item_id':old['id'],'generation':old['attempt'],
                     'provider':'yoncode','status':'running','provider_invoked':True,'process_id':child.pid,
                     'process_identity':process_identity,'provider_session_id':'native-old-fixture',
                     'artifact_dir':str(artifact),'output':'must not persist in capacity receipt'}
                store.attempt_event(attempt['id'],run)
                file=artifact/'run.json'
                file.write_text(json.dumps({**run,'status':'finished','returncode':0}),encoding='utf-8')
                self.assertIsNone(prepare_bound_capacity_observation(store,attempt['id'],(task,)))
                store.abandon(old['id'],old['claim_token'],'Isolated owner deliberately detached')
                store.resolve(old['id'],'retry','Fixture verified no business side effects')
                new=store.claim(task,'DSH / YonCode',item_key=item['key'])
                self.assertGreater(new['attempt'],old['attempt'])
                # Original worker exited but never persisted a terminal receipt.
                file.write_text(json.dumps(run),encoding='utf-8')
            finally:
                if child.poll() is None:
                    child.communicate(b'',timeout=5)
            self.assertIsNone(prepare_bound_capacity_observation(store,attempt['id'],()))
            prepared=prepare_bound_capacity_observation(store,attempt['id'],(task,))
            self.assertIsNotNone(prepared)
            self.assertEqual('local_process_exit',prepared.mode)
            self.assertNotIn('output',prepared.compact_run)
            auth=CommandAuthority('local fixture owner','exact physical capacity',frozenset((task,)))
            guard=lambda:True
            fence=WriterFence(store,guard)
            handler=build_bound_capacity_release_handler(store,authorize=lambda _db,a,_cmd:a==auth,
                                                          prepared_for=lambda _cmd:prepared)
            with LedgerCommandExecutor(store,{'bound_capacity_release':handler},owner_guard=guard,
                                       connection_setup=fence.setup) as writer:
                fence.activate(writer,expected_manifest=snapshot_manifest(store.db),permit_first_fence=True)
                wrong=LedgerCommand('bound_capacity_release',str(uuid.uuid4()),task,
                    params={**prepared.command_params(),'generation':new['attempt']})
                self.assertEqual('rejected',writer.submit(wrong,auth,wait=2).status)
                correct=LedgerCommand('bound_capacity_release',str(uuid.uuid4()),task,params=prepared.command_params())
                result=writer.submit(correct,auth,wait=2)
                self.assertEqual('committed',result.status)
                self.assertTrue(result.value['released'])
                self.assertEqual(old['attempt'],result.value['generation'])
                self.assertEqual(result.value,writer.submit(correct,auth,wait=2).value)
            view=store.get_task(task)['items'][0]
            self.assertEqual('running',view['state'])
            self.assertEqual(new['claim_token'],view['claim_token'])
            with store.read_snapshot() as con:
                self.assertEqual(1,provider_capacity.status(con)['occupied'])
                old_detail=json.loads(con.execute('SELECT terminal_detail FROM provider_slots WHERE request_id=?',
                                                   (attempt['id'],)).fetchone()[0])
                self.assertEqual('local_process_exited',old_detail['status'])
                self.assertNotIn('returncode',old_detail)

    def _sessionless_fixture(self,root):
        store=Store.bootstrap(Path(root)/'sessionless.db')
        task=store.create_task('Sessionless fixture','isolated test only')['id']
        item=store.add_item(task,f'sessionless-{uuid.uuid4()}','Synthetic work only')
        claimed=store.claim(task,'DSH / YonCode',item_key=item['key'])
        attempt=store.attempt_start(claimed['id'],claimed['claim_token'],'yoncode')
        artifact=Path(root)/'attempt'; artifact.mkdir()
        child=subprocess.Popen([sys.executable,'-c','import sys;sys.stdin.read()'],
                               stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE)
        try:
            identity=capture_process(child)
            self.assertIsNotNone(identity)
            native=time.time()
        finally:
            child.communicate(b'',timeout=5)
        finished_run=time.time()
        run={'request_id':attempt['id'],'item_id':claimed['id'],
             'generation':claimed['attempt'],'provider':'yoncode','status':'finished',
             'returncode':0,'provider_invoked':True,'launch_stage':'invoke_committed',
             'provider_session_id':None,'process_id':child.pid,'process_identity':identity,
             'started_at':attempt['started'],'native_spawned_at':native,
             'finished_at':finished_run,'observed_at':finished_run,
             'terminal_receipt_scope':[item['key']],'artifact_dir':str(artifact),
             'recovery_purpose':'verify'}
        metadata={'request_id':attempt['id'],'item_id':claimed['id'],
                  'generation':claimed['attempt'],'provider':'yoncode',
                  'provider_invoked':True,'launch_stage':'invoke_committed',
                  'provider_session_id':None,'started_at':attempt['started'],
                  'terminal_receipt_scope':[item['key']],'artifact_dir':str(artifact),
                  'status':'starting'}
        store.attempt_event(attempt['id'],metadata)
        (artifact/'run.json').write_text(json.dumps(run),encoding='utf-8')
        trace_dir=Path(store.db).parent/'attempt-evidence'/claimed['id']
        trace_dir.mkdir(parents=True,exist_ok=True)
        trace=trace_dir/f"attempt-{claimed['attempt']:03d}-fixture.jsonl"
        trace.write_text(json.dumps({'at':time.time(),'kind':'adapter_error',
            'error':'Typed ordinary ledger acknowledgement pending: normal_attempt_event'})+'\n',
            encoding='utf-8')
        evidence=store.record_attempt_evidence(claimed['id'],attempt=claimed['attempt'],
            session_id=None,adapter='yoncode',trace_status='captured',trace_path=str(trace),
            tool_call_count=0,error_count=1,artifact_refs=[],
            summary={'trace_status':'captured','event_count':1,'dropped_events':0,
                     'gap_note':None,'stop_reason':None})
        store.attempt_finish(attempt['id'],'unknown',metadata)
        store.abandon(claimed['id'],claimed['claim_token'],
                      'Dispatch interrupted; verify its effects before retry.')
        return {'store':store,'task':task,'item':claimed,'attempt':attempt,'run':run,
                'artifact':artifact,'trace':trace,'evidence':evidence}

    def test_sessionless_terminal_releases_only_exact_slot_and_preserves_verification(self):
        with tempfile.TemporaryDirectory() as root:
            fx=self._sessionless_fixture(root)
            store,task,claimed,attempt=fx['store'],fx['task'],fx['item'],fx['attempt']
            with store.read_snapshot() as con:
                slot=con.execute('SELECT state FROM provider_slots WHERE request_id=?',
                                 (attempt['id'],)).fetchone()
                self.assertEqual('unknown',slot['state'])
            prepared=prepare_bound_capacity_observation(store,attempt['id'],(task,))
            self.assertIsNotNone(prepared)
            self.assertEqual('sessionless_terminal_artifact',prepared.mode)
            self.assertEqual(fx['evidence']['id'],prepared.sessionless_proof['attempt_evidence_id'])
            with store.tx() as con:
                self.assertFalse(provider_capacity.reconcile_attempt(con,attempt['id'],fx['run']))
            auth=CommandAuthority('local fixture owner','exact physical capacity',frozenset((task,)))
            guard=lambda:True
            fence=WriterFence(store,guard)
            handler=build_bound_capacity_release_handler(store,authorize=lambda _db,a,_cmd:a==auth,
                                                          prepared_for=lambda _cmd:prepared)
            with LedgerCommandExecutor(store,{'bound_capacity_release':handler},owner_guard=guard,
                                       connection_setup=fence.setup) as writer:
                fence.activate(writer,expected_manifest=snapshot_manifest(store.db),permit_first_fence=True)
                command=LedgerCommand('bound_capacity_release',str(uuid.uuid4()),task,
                                      params=prepared.command_params())
                result=writer.submit(command,auth,wait=2)
                self.assertEqual('committed',result.status)
                self.assertTrue(result.value['released'])
                self.assertEqual('sessionless_terminal_artifact',result.value['proof_type'])
                self.assertEqual(result.value,writer.submit(command,auth,wait=2).value)
            with store.read_snapshot() as con:
                slot=con.execute('SELECT * FROM provider_slots WHERE request_id=?',
                                 (attempt['id'],)).fetchone()
                self.assertEqual('released',slot['state'])
                self.assertIsNotNone(slot['released_at'])
                detail=json.loads(slot['terminal_detail'])
                self.assertEqual('sessionless_terminal_artifact',detail['status'])
                self.assertEqual(fx['evidence']['id'],detail['proof']['attempt_evidence_id'])
                item=con.execute('SELECT * FROM items WHERE id=?',(claimed['id'],)).fetchone()
                self.assertEqual('needs_verification',item['state'])
                self.assertIsNone(item['claim_token'])
                self.assertEqual(claimed['attempt'],item['attempt'])
                attempt_row=con.execute('SELECT * FROM attempts WHERE id=?',(attempt['id'],)).fetchone()
                self.assertEqual('unknown',attempt_row['status'])
                self.assertIsNone(attempt_row['provider_session_id'])
                self.assertFalse((fx['artifact']/'result.json').exists())
            previous = dict(attempt_row)
            for purpose in (None, 'continue'):
                with self.assertRaises(TaskError):
                    store._review_execution(previous, purpose)
            inspection, _ = store._review_execution(previous, 'verify')
            with store.read_snapshot() as con:
                store._assert_recovery_chain_current(con, inspection)
            (fx['artifact']/'result.json').write_text('{}', encoding='utf-8')
            with store.read_snapshot() as con, self.assertRaises(TaskError):
                store._assert_recovery_chain_current(con, inspection)

    def test_sessionless_verify_claim_and_launch_recheck(self):
        with tempfile.TemporaryDirectory() as root:
            fx = self._sessionless_fixture(root)
            store, request = fx['store'], fx['attempt']['id']
            with store.read_snapshot() as con:
                previous = dict(con.execute('SELECT * FROM attempts WHERE id=?', (request,)).fetchone())
            with self.assertRaises(TaskError):
                store._review_execution(previous, 'verify')
            prepared = prepare_bound_capacity_observation(store, request, (fx['task'],))
            with store.tx() as con:
                self.assertTrue(provider_capacity.reconcile_sessionless_attempt(
                    con, store, request, fx['run'], prepared.sessionless_proof))
            claimed = store._resume_item(fx['item']['id'], 'fixture reviewer', 'only verify',
                                         previous['generation'], review_purpose='verify')
            self.assertEqual(previous['generation'] + 1, claimed['attempt'])
            inspection, _ = store._review_execution(previous, 'verify')
            with store.read_snapshot() as con:
                store._assert_recovery_chain_current(con, inspection)

    def test_sessionless_rejects_tool_trace(self):
        with tempfile.TemporaryDirectory() as root:
            fx=self._sessionless_fixture(root)
            event=json.loads(fx['trace'].read_text(encoding='utf-8'))
            event['kind']='tool_call'
            fx['trace'].write_text(json.dumps(event)+'\n',encoding='utf-8')
            self.assertIsNone(prepare_bound_capacity_observation(fx['store'],fx['attempt']['id'],
                                                                 (fx['task'],)))

    def test_sessionless_rejects_nonzero_tool_count_or_artifact_refs(self):
        with tempfile.TemporaryDirectory() as root:
            fx=self._sessionless_fixture(root)
            with fx['store'].tx() as con:
                con.execute('UPDATE attempt_evidence SET tool_call_count=1 WHERE id=?',
                            (fx['evidence']['id'],))
            self.assertIsNone(prepare_bound_capacity_observation(fx['store'],fx['attempt']['id'],
                                                                 (fx['task'],)))
        with tempfile.TemporaryDirectory() as root:
            fx=self._sessionless_fixture(root)
            with fx['store'].tx() as con:
                con.execute('UPDATE attempt_evidence SET artifact_refs=? WHERE id=?',
                            ('["C:/tmp/business.json"]',fx['evidence']['id']))
            self.assertIsNone(prepare_bound_capacity_observation(fx['store'],fx['attempt']['id'],
                                                                 (fx['task'],)))

    def test_sessionless_requires_exited_original_process(self):
        with tempfile.TemporaryDirectory() as root:
            fx=self._sessionless_fixture(root)
            seen=observe_process(os.getpid())
            self.assertIsNotNone(seen.get('identity'))
            run={**fx['run'],'process_id':os.getpid(),'process_identity':seen['identity']}
            (fx['artifact']/'run.json').write_text(json.dumps(run),encoding='utf-8')
            self.assertIsNone(prepare_bound_capacity_observation(fx['store'],fx['attempt']['id'],
                                                                 (fx['task'],)))

    def test_sessionless_requires_no_result_or_returned_receipt(self):
        with tempfile.TemporaryDirectory() as root:
            fx=self._sessionless_fixture(root)
            (fx['artifact']/'result.json').write_text('{}',encoding='utf-8')
            self.assertIsNone(prepare_bound_capacity_observation(fx['store'],fx['attempt']['id'],
                                                                 (fx['task'],)))
        with tempfile.TemporaryDirectory() as root:
            fx=self._sessionless_fixture(root)
            (fx['artifact']/'returned-receipt.json').write_text('{}',encoding='utf-8')
            self.assertIsNone(prepare_bound_capacity_observation(fx['store'],fx['attempt']['id'],
                                                                 (fx['task'],)))

    def test_sessionless_rejects_item_not_needs_verification(self):
        with tempfile.TemporaryDirectory() as root:
            fx=self._sessionless_fixture(root)
            with fx['store'].tx() as con:
                con.execute("UPDATE items SET state='pending' WHERE id=?",(fx['item']['id'],))
            self.assertIsNone(prepare_bound_capacity_observation(fx['store'],fx['attempt']['id'],
                                                                 (fx['task'],)))

    def test_sessionless_tamper_after_prepare_returns_unreleased(self):
        with tempfile.TemporaryDirectory() as root:
            fx=self._sessionless_fixture(root)
            store,task,attempt=fx['store'],fx['task'],fx['attempt']
            prepared=prepare_bound_capacity_observation(store,attempt['id'],(task,))
            self.assertIsNotNone(prepared)
            fx['trace'].write_text(fx['trace'].read_text(encoding='utf-8').replace(
                'normal_attempt_event','tampered_event'),encoding='utf-8')
            auth=CommandAuthority('local fixture owner','exact physical capacity',frozenset((task,)))
            guard=lambda:True
            fence=WriterFence(store,guard)
            handler=build_bound_capacity_release_handler(store,authorize=lambda _db,a,_cmd:a==auth,
                                                          prepared_for=lambda _cmd:prepared)
            with LedgerCommandExecutor(store,{'bound_capacity_release':handler},owner_guard=guard,
                                       connection_setup=fence.setup) as writer:
                fence.activate(writer,expected_manifest=snapshot_manifest(store.db),permit_first_fence=True)
                command=LedgerCommand('bound_capacity_release',str(uuid.uuid4()),task,
                                      params=prepared.command_params())
                result=writer.submit(command,auth,wait=2)
                self.assertEqual('committed',result.status)
                self.assertFalse(result.value['released'])
            with store.read_snapshot() as con:
                slot=con.execute('SELECT state,terminal_detail FROM provider_slots WHERE request_id=?',
                                 (attempt['id'],)).fetchone()
                self.assertEqual('unknown',slot['state'])
                self.assertIsNone(slot['terminal_detail'])
