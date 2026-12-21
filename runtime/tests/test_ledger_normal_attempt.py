"""Isolated current-attempt lifecycle against actual SQLite and a native child."""
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import uuid

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from ledger_commands import CommandAuthority, LedgerCommand, LedgerCommandExecutor
from attempt_evidence import AttemptTraceCollector
from ledger_normal_attempt import (build_normal_attempt_handlers,build_normal_prelaunch_cancel_handler,
                                   build_normal_trace_evidence_handler,prepare_normal_trace_metadata)
from process_identity import capture_process
import provider_capacity
from runtime import Store


class NormalAttemptTests(unittest.TestCase):
    def setUp(self):
        root=tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.store=Store.bootstrap(Path(root.name)/'ledger.sqlite3')
        self.task=self.store.create_task('Native normal pipeline','fixture only')['id']
        item=self.store.add_item(self.task,'one','Independent')
        self.claim=self.store.claim(self.task,'DSH / YonCode',item_key=item['key'])
        with self.store.tx() as con:
            provider_capacity.mark_managed_prelaunch(con,self.claim,'normal')
        self.attempt=self.store.attempt_start(item['id'],self.claim['claim_token'],'yoncode')
        self.auth=CommandAuthority('test-owner','normal fixture',frozenset((self.task,)))
        self.allow_invoke=False
        self.allow_cleanup=False

    def executor(self):
        return LedgerCommandExecutor(self.store,build_normal_attempt_handlers(
            self.store,authorize=lambda _db,auth,_cmd: auth == self.auth,
            authorize_invoke=lambda _db,_auth,_cmd:self.allow_invoke,
            authorize_cleanup=lambda _db,_auth,_cmd:self.allow_cleanup),owner_guard=lambda:True)

    def cmd(self, kind, **params):
        return LedgerCommand(kind,str(uuid.uuid4()),self.task,self.claim['id'],self.claim['attempt'],
                              self.attempt['id'],{'claim_token':self.claim['claim_token'],**params},
                              expected_goal_revision=1,expected_plan_revision=0)

    def event(self, **fields):
        return {'request_id':self.attempt['id'],'item_id':self.claim['id'],
                'generation':self.claim['attempt'],'provider':'yoncode',**fields}

    def observation(self):
        with self.store.read_snapshot() as con:
            identity=con.execute('SELECT * FROM provider_execution_identity WHERE request_id=?',
                                 (self.attempt['id'],)).fetchone()
            return dict(identity),provider_capacity.status(con)['occupied']

    def test_final_invoke_is_separate_and_cleanup_never_accepts_business(self):
        with self.executor() as ex:
            event=self.event(status='starting',provider_invoked=True,launch_stage='invoke_committed')
            # Metadata alone cannot set the invocation boundary.
            self.assertEqual('rejected',ex.submit(self.cmd('normal_attempt_event',event=event),self.auth,wait=2).status)
            self.assertEqual(0,self.observation()[0]['invocation_possible'])
            first=self.cmd('normal_invoke_boundary',event=event)
            self.assertEqual('rejected',ex.submit(first,self.auth,wait=2).status)
            self.allow_invoke=True
            self.store.pause_task(self.task)
            self.assertEqual('rejected',ex.submit(first,self.auth,wait=2).status)
            self.store.resume_task(self.task)
            result=ex.submit(first,self.auth,wait=2)
            self.assertEqual('committed',result.status)
            self.assertEqual('invoke_boundary_committed',result.value['stage'])
            self.assertIsNone(self.observation()[0]['process_id'])
            # A repeated operation yields the historical durable acknowledgement;
            # a fresh ID cannot represent a second invocation.
            self.assertEqual(result.value,ex.submit(first,self.auth,wait=2).value)
            self.assertEqual('rejected',ex.submit(self.cmd('normal_invoke_boundary',event=event),self.auth,wait=2).status)
            child=subprocess.Popen([sys.executable,'-c','import sys;sys.stdin.read()'],
                                   stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE)
            try:
                identity=capture_process(child)
                self.assertIsNotNone(identity)
                live={**event,'status':'running','process_id':child.pid,'process_identity':identity,
                      'provider_session_id':'native-fixture-session'}
                touch=self.cmd('normal_attempt_event',event=live)
                self.assertEqual('committed',ex.submit(touch,self.auth,wait=2).status)
                saved=ex.submit(self.cmd('normal_checkpoint',checkpoint={'observed':'isolated fixture'},
                                         lease_seconds=120),self.auth,wait=2)
                self.assertEqual('checkpoint_recorded',saved.value['stage'])
                self.assertEqual(1,self.observation()[1])
            finally:
                if child.poll() is None:
                    child.communicate(b'',timeout=5)
            self.assertEqual(0,child.returncode)
            details={**live,'status':'finished','returncode':child.returncode}
            self.assertEqual('rejected',ex.submit(self.cmd('normal_attempt_event',event=details),
                                                self.auth,wait=2).status)
            cleanup=self.cmd('normal_attempt_finish',detail=details)
            self.assertEqual('rejected',ex.submit(cleanup,self.auth,wait=2).status)
            self.assertEqual(1,self.observation()[1])
            self.allow_cleanup=True
            completed=ex.submit(cleanup,self.auth,wait=2)
            self.assertEqual('attempt_cleanup_recorded',completed.value['stage'])
            self.assertEqual('unknown',completed.value['attempt_status'])
            self.assertEqual(0,self.observation()[1])
            final_checkpoint=self.cmd('normal_checkpoint',checkpoint={'observed':'isolated fixture; returned'},
                                      lease_seconds=120)
            self.assertEqual('committed',ex.submit(final_checkpoint,self.auth,wait=2).status)
            state=ex.submit(self.cmd('normal_attempt_abandon',note='Read actual effects before retry'),
                            self.auth,wait=2)
            self.assertEqual('needs_verification',state.value['state'])
            self.assertEqual('rejected',ex.submit(self.cmd('normal_checkpoint',checkpoint={'changed':'never'},
                                                        lease_seconds=120),self.auth,wait=2).status)
            view=self.store.get_task(self.task)['items'][0]
            self.assertEqual('needs_verification',view['state'])
            self.assertEqual({'observed':'isolated fixture; returned'},view['checkpoint'])
            self.assertNotIn('claim_token',completed.value)

    def test_uninvoked_cleanup_requires_exact_positive_proof_and_matches_generation(self):
        with self.executor() as ex:
            self.allow_cleanup=True
            no_invoke=self.event(status='not_started',provider_invoked=False,launch_stage='prelaunch_no_invoke')
            mismatched={**no_invoke,'generation':self.claim['attempt']+1}
            self.assertEqual('rejected',ex.submit(self.cmd('normal_attempt_finish',detail=mismatched),
                                                self.auth,wait=2).status)
            self.assertEqual(1,self.observation()[1])
            clean=ex.submit(self.cmd('normal_attempt_finish',detail=no_invoke),self.auth,wait=2)
            self.assertEqual('committed',clean.status)
            self.assertEqual(0,self.observation()[1])
            self.assertEqual(0,self.observation()[0]['invocation_possible'])
            self.assertEqual('running',self.store.get_task(self.task)['items'][0]['state'])

    def test_redacted_trace_pointer_persists_once_without_durable_receipt_payload(self):
        collector=AttemptTraceCollector(item_id=self.claim['id'],attempt=self.claim['attempt'])
        collector.record_update({'sessionUpdate':'tool_call','toolCallId':'test-call','title':'fixture',
                                 'arguments':{'claim_token':'fixture-sensitive','field':'opaque-data'}})
        raw=collector.finalize(db_path=self.store.db,stop_reason='claim_token=hidden-fixture')
        prepared=prepare_normal_trace_metadata(self.store,self.claim['id'],self.claim['attempt'],raw)
        with self.assertRaisesRegex(ValueError,'collector scope'):
            outside=Path(self.store.db).with_name(f"attempt-{self.claim['attempt']:03d}-out.jsonl")
            outside.write_text('fixture',encoding='utf-8')
            prepare_normal_trace_metadata(self.store,self.claim['id'],self.claim['attempt'],
                                          {**raw,'trace_path':str(outside)})
        self.assertNotIn('fixture-sensitive',Path(prepared['trace_path']).read_text(encoding='utf-8'))
        handler=build_normal_trace_evidence_handler(self.store,authorize=lambda _db,auth,_cmd:auth==self.auth)
        with LedgerCommandExecutor(self.store,{'normal_attempt_evidence':handler},owner_guard=lambda:True) as ex:
            wrong=self.cmd('normal_attempt_evidence',trace_meta={**prepared,'session_id':'other-sid'})
            self.assertEqual('rejected',ex.submit(wrong,self.auth,wait=2).status)
            command=self.cmd('normal_attempt_evidence',trace_meta=prepared)
            result=ex.submit(command,self.auth,wait=2)
            self.assertEqual('committed',result.status)
            self.assertEqual(result.value,ex.submit(command,self.auth,wait=2).value)
            self.assertNotIn('trace_path',result.value)
            self.assertNotIn('summary',result.value)
            self.assertNotIn('claim_token',result.value)
        saved=self.store.get_attempt_evidence(self.claim['id'],attempt=self.claim['attempt'])['attempts']
        self.assertEqual(1,len(saved))
        self.assertIn('[REDACTED]',saved[0]['summary']['stop_reason'])
        self.assertEqual(result.value['id'],saved[0]['id'])

    def test_prelaunch_cancel_known_unstarted_is_atomic_and_cannot_touch_registered_attempt(self):
        task=self.store.create_task('Prelaunch host fixture','isolated only')['id']
        item=self.store.add_item(task,'noinvoke','No worker thread started')
        claim=self.store.claim(task,'DSH / YonCode',item_key=item['key'])
        with self.store.tx() as con:
            provider_capacity.mark_managed_prelaunch(con,claim,'normal')
        allowed=CommandAuthority('fixture host','exact prelaunch',frozenset((self.task,task)))
        handler=build_normal_prelaunch_cancel_handler(self.store,
            authorize=lambda _db,auth,_cmd:auth==allowed and self.allow_cleanup)
        def cancel(owner):
            return LedgerCommand('normal_prelaunch_cancel',str(uuid.uuid4()),owner['task_id'],owner['id'],
                                 owner['attempt'],params={'claim_token':owner['claim_token'],'reason':'known unopened fixture'})
        with LedgerCommandExecutor(self.store,{'normal_prelaunch_cancel':handler},owner_guard=lambda:True) as ex:
            first=cancel(claim)
            self.assertEqual('rejected',ex.submit(first,allowed,wait=2).status)
            self.assertEqual(2,self.observation()[1])
            self.allow_cleanup=True
            self.assertEqual('rejected',ex.submit(cancel(self.claim),allowed,wait=2).status)
            self.assertEqual(2,self.observation()[1])
            result=ex.submit(first,allowed,wait=2)
            self.assertEqual('committed',result.status)
            self.assertEqual('needs_verification',result.value['state'])
            self.assertTrue(result.value['released'])
            self.assertEqual(result.value,ex.submit(first,allowed,wait=2).value)
        self.assertEqual('needs_verification',self.store.get_task(task)['items'][0]['state'])
        self.assertEqual(1,self.observation()[1])
