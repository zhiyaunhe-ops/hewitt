import json
from pathlib import Path
from contextlib import closing
import sqlite3
import sys
import tempfile
import time
import unittest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
sys.path.insert(0,str(Path(__file__).resolve().parents[2]/'dsh'))
from runtime import Store, TaskError
from supervisor_return_ack import original_return_identity, observe_return_reviews
from hud_wake import WakeJournal, send_journaled_wake
from sample_return_wake import fixed_work_message, reconcile_return_reviews

THREAD='11000000-1000-4000-8000-000000000011'
TURN='12000000-1000-4000-8000-000000000012'


class ReturnAckTest(unittest.TestCase):
    def setUp(self):
        td=tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        root=Path(td.name)
        self.root=root
        self.db=root/'source.sqlite'
        self.journal_path=root/'journal.sqlite'
        self.store=Store(self.db)
        self.journal=WakeJournal(self.journal_path)
        self.task=self.store.create_task('review','read independent evidence')
        self.tid=self.task['id']

    @unittest.skipUnless(sys.platform == 'win32', 'Windows native watcher notification')
    def test_live_watcher_owns_delivery_and_absent_watcher_keeps_worker_entry(self):
        from return_signal import listener
        from sample_return_wake import trigger_from_config
        from unittest.mock import patch
        import subprocess
        cursor=self.root/'status.cursor'
        cfg={'db': str(self.db), 'sample_return_wake': {'cursor': str(cursor),
             'codex':'fixture', 'target_id':'workspace:'+str(self.root)}}
        with patch('sample_return_wake.deliver', return_value={'delivered':True}) as send:
            with listener(cursor) as wait:
                self.assertTrue(trigger_from_config(cfg)['watcher_owns_delivery'])
                self.assertTrue(wait(0))
                script = "import sys;sys.path.insert(0,sys.argv[1]);from return_signal import notify;assert notify(sys.argv[2])"
                subprocess.run([sys.executable, '-c', script, str(Path(__file__).resolve().parents[2]/'dsh'),
                                str(cursor)], check=True)
                self.assertTrue(wait(0))
                self.assertFalse(wait(0))
                send.assert_not_called()
            self.assertTrue(trigger_from_config(cfg)['delivered'])
            send.assert_called_once()

    def test_fixed_dispatch_references_original_instead_of_copying_payload(self):
        original = self.returned('short')
        original['evidence'] = 'private report' * 500
        for mode in ({}, {'authorized': True}, {'pending': True}, {'capacity': True}):
            msg = fixed_work_message(original, **mode)
            self.assertIn(original['item_id'], msg)
            self.assertIn(f"#{original['seq']}", msg)
            self.assertIn(f"第{original['generation']}代", msg)
            self.assertLess(len(msg), 240)
            self.assertNotIn('private report', msg)
            self.assertEqual('可提交监督决定' in msg, bool(mode.get('authorized')))

    def returned(self, key):
        i=self.store.add_item(self.tid,key,key)
        item=self.store.claim(self.tid,'fixture',item_key=key)
        a=self.store.attempt_start(i['id'],item['claim_token'],'yoncode')
        self.store.checkpoint(i['id'],item['claim_token'],
          {'yoncode_session':'fixture','request_id':a['id'],'returned':time.time(),
           'error':'synthetic previous return','generation':item['attempt']})
        artifact=self.root/a['id']
        artifact.mkdir()
        run={'provider':'yoncode','request_id':a['id'],'item_id':i['id'],
             'generation':item['attempt'],'process_id':424242,
             'provider_session_id':'fixture','status':'finished','returncode':0,
             'artifact_dir':str(artifact)}
        (artifact/'run.json').write_text(json.dumps(run),encoding='utf8')
        self.store.attempt_event(a['id'],run)
        self.store.attempt_finish(a['id'],'unknown',run)
        self.store.abandon(i['id'],item['claim_token'],'must independently read')
        with self.store.tx() as c:
            return original_return_identity(c,self.tid,i['id'],item['attempt'])

    def deliver(self, originals):
        return send_journaled_wake(self.journal,target_harness='codex',target_id='workspace:fixture',
          message='fixture transport only',seqs=[x['seq'] for x in originals],return_reviews=originals,
          deduplicate_events=True,deliver_fn=lambda *a,**kw:{'stdout':f'Codex workspace fixture: thread {THREAD}, turn {TURN}'})

    def reconcile(self,journal=None,turn='completed'):
        return reconcile_return_reviews(self.db,journal or self.journal,'workspace:fixture',None,
                                       read_turn=lambda _,thread,t:turn if (thread,t)==(THREAD,TURN) else None)

    def decide_help(self, identity):
        self.store.scan_supervision([self.tid])
        job=self.store.claim_supervision('fixture named reviewer',[self.tid])
        self.assertEqual(identity,job['packet']['source_return'])
        self.store.finish_supervision(job['id'],job['claim_token'],'need_help','Wait for an identifiable external event',
           {'next_action':'Read signed reference when available','evidence':{'source':'original readback'},
            'wait_for':{'kind':'external'}})

    def technical_route(self, error, *, receipt=None):
        from sample_return_wake import deliver
        from types import SimpleNamespace
        from unittest.mock import Mock
        from routing import registry
        self.store.task_classify(self.tid, project_tag='SAMPLE-Private')
        a = self.returned('network')
        workspace = str(self.root.resolve())
        target = 'workspace:' + workspace
        route = dict(target_id=target, review_thread_id=THREAD, pending_review=True)
        binding = self.root/'binding.json'
        cfg = dict(db=str(self.db.resolve()), queue=self.tid, workspace=workspace,
                   resident_terminal_recovery=True, sample_return_wake=route, yoncode_permission_mode='ASK')
        binding.write_text(json.dumps(cfg))
        with self.store.tx() as con:
            registry(con)
            scope = dict(queue=self.tid, workspace=workspace, project_tag='SAMPLE-Private')
            con.execute("INSERT INTO dsh_provider_routes VALUES(?,?,?)", (self.tid,json.dumps(scope),0))
            cp = json.loads(self.store.row(con,'items',a['item_id'])['checkpoint'])
            cp['error'] = error
            if receipt:
                cp.update(receipt=receipt,reply='valid partial')
            con.execute("UPDATE items SET checkpoint=? WHERE id=?", (json.dumps(cp),a['item_id']))
        cursor = self.root/'cursor'
        cursor.write_text(str(a['seq']-1))
        bg = SimpleNamespace(target=target,busy=lambda *_:False,
            submit=Mock(return_value={'ok':True,'stdout':f'Codex workspace fixture: thread {THREAD}, turn {TURN}'}))
        def scan():
            return deliver(self.db,cursor,None,target,binding=binding,journal_db=self.journal_path,background=bg)
        return a,bg,scan

    def test_technical_interrupt_queues_one_exact_verification_without_codex(self):
        a,bg,scan = self.technical_route('YonCode exited awaiting session/prompt')
        self.assertFalse(scan()['delivered'])
        self.assertFalse(scan()['delivered'])
        bg.submit.assert_not_called()
        self.assertEqual([], self.journal.technical_waits(bg.target))
        with self.store.read_snapshot() as con:
            rows = con.execute("SELECT previous_request_id,purpose,state,permission_mode FROM dsh_recovery_dispatch").fetchall()
            self.assertEqual([(a['request_id'],'verify','queued','ASK')], list(map(tuple,rows)))

    def test_login_failure_waits_and_never_retries_on_timer(self):
        a,bg,scan = self.technical_route('YongGPT 需要有效登录身份')
        scan()
        scan()
        bg.submit.assert_not_called()
        self.assertEqual('login:await_provider_recovery',self.journal.technical_waits(bg.target)[0]['detail'])
        with self.store.read_snapshot() as con:
            self.assertFalse(con.execute('SELECT 1 FROM dsh_recovery_dispatch').fetchone())

        # A later successful business turn, not just another process exit, releases the wait.
        other = self.returned('health')
        with self.store.tx() as con:
            con.execute("UPDATE items SET state='completed' WHERE id=?", (other['item_id'],))
            con.execute("UPDATE attempts SET detail=json_set(detail,'$.turn_returned_at',?) WHERE id=?",
                        (time.time(),other['request_id']))
            self.store.event(con,self.tid,other['item_id'],'checkpoint',dict(
                request_id=other['request_id'],generation=other['generation'],receipt={'results':[{'outcome':'observed'}]}))
        from technical_returns import last_success
        with self.store.read_snapshot() as con:
            self.assertTrue(last_success(con,self.tid))
        scan()
        with self.store.read_snapshot() as con:
            self.assertEqual(['verify'],[r[0] for r in con.execute(
                'SELECT purpose FROM dsh_recovery_dispatch WHERE item_id=?',(a['item_id'],))])
        bg.submit.assert_not_called()

    def test_permission_error_in_exact_trace_cannot_trigger_retry(self):
        a,bg,scan = self.technical_route('unknown')
        path = self.root/'attempt-evidence'/a['item_id']/'errors.jsonl'
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps(dict(kind='error',message='Failed to connect: 403')))
        self.store.record_attempt_evidence(a['item_id'],attempt=a['generation'],
            session_id='fixture',trace_status='captured',trace_path=str(path))
        scan()
        bg.submit.assert_not_called()
        self.assertEqual('permission',self.journal.technical_waits(bg.target)[0]['detail'])

    def test_malformed_receipt_and_missing_executor_exit_do_not_launch(self):
        a,bg,scan = self.technical_route('failure')
        with self.store.tx() as con:
            con.execute("""UPDATE items SET checkpoint=json_set(json_remove(checkpoint,'$.error'),
                '$.receipt_error','Malformed JSON','$.reply','invalid') WHERE id=?""",(a['item_id'],))
            con.execute("UPDATE attempts SET detail=json_set(detail,'$.status','running') WHERE id=?",(a['request_id'],))
        scan()
        self.assertEqual('exit_pending',self.journal.technical_waits(bg.target)[0]['detail'])
        bg.submit.assert_not_called()

    def test_partial_receipt_still_goes_to_reviewer(self):
        a,bg,scan = self.technical_route('transport diagnostic',receipt={'results':[{'outcome':'partial'}]})
        self.assertTrue(scan()['delivered'])
        bg.submit.assert_called_once()

    def test_direction_points_at_matched_worker_advice_and_latest_plan_only(self):
        from sample_return_wake import review_context, workspace_brief
        import planning
        a,bg,_ = self.technical_route('partial')
        plan = self.store.create_task('working plan','check')['id']
        with self.store.tx() as con:
            planning.schema(con)
            con.execute("INSERT INTO dsh_item_plans VALUES(?,?)", (a["item_id"], plan))
            con.execute("INSERT INTO dsh_workspace_queues VALUES(?,?,?)",
                        (str(self.root.resolve()),'SAMPLE-Private',self.tid))
            receipt = dict(assignment_id=a["item_id"], results=[
                dict(key="other",next="other proposal"),
                dict(key="network",handoff=dict(next_action="worker proposal"))])
            con.execute("UPDATE items SET checkpoint=json_set(checkpoint,'$.receipt',json(?)) WHERE id=?",
                        (json.dumps(receipt),a['item_id']))
        self.store.ingest_event(plan,"note","handoff",{"note":"private note"})
        self.store.ingest_event(self.tid,"unrelated","handoff",{"note":"other note"})
        with self.store.read_snapshot() as con:
            seq=con.execute("SELECT MAX(seq) FROM events WHERE task_id=?", (plan,)).fetchone()[0]
        for pending in (True,False):
            hint = review_context(self.db,a,bg.target,pending=pending,authorized=False)
            self.assertIn("checkpoint.receipt.results[1].handoff.next_action",hint)
            self.assertIn(f"回传后又有交接 #{seq}",hint)
            self.assertNotIn("【本轮方向/上轮结果】",hint)
            self.assertNotIn("proposal",hint)
            self.assertNotIn("private note",hint)
            self.assertNotIn("other note",hint)
        brief = workspace_brief(self.db,[dict(a,state='needs_verification',item_key='network')])
        self.assertIn("worker proposal",brief)
        self.assertNotIn("other proposal",brief)

    def test_bound_verify_only_queues_exact_action_and_reads_back_without_retry(self):
        a,bg,_ = self.technical_route('unknown effect', receipt={'results':[{'outcome':'partial'}]})
        binding = self.root/'binding.json'
        cfg = json.loads(binding.read_text())
        from sample_return_wake import review_context
        with self.store.tx() as con:
            con.execute("INSERT INTO dsh_workspace_queues VALUES(?,?,?)",
                        (str(self.root.resolve()),'SAMPLE-Private',self.tid))
        hint = review_context(self.db,a,bg.target,pending=False,authorized=True)
        self.assertIn('"key": "network"',hint)
        self.assertIn(a['request_id'],hint)
        self.assertIn('verify_only',hint)
        self.assertFalse(review_context(self.db,a,'workspace:other',pending=False,authorized=True))
        cfg['workspace_return_review'] = dict(enabled=True, target_id=bg.target,
            allowed_originals=[dict(task_id=self.tid,item_id=a['item_id'])])
        binding.write_text(json.dumps(cfg))
        ref = self.store.record_attempt_evidence(a['item_id'], attempt=a['generation'],
            session_id='fixture',trace_status='captured',tool_call_count=2)['id']
        job = send_journaled_wake(self.journal,target_harness='codex',target_id=bg.target,
            message='review',seqs=[a['seq']],return_reviews=[a],apply_allowed_seqs=[a['seq']],
            deliver_fn=lambda *a,**k:{'stdout':f'Codex workspace fixture: thread {THREAD}, turn {TURN}'})
        details = dict(verify_only=True, previous_request_id=a['request_id'], reason='timeout',
                       gap='no response', next_action='look up exact document number',
                       next_owner='original executor', prerequisite='read-only', criteria='id and status')
        proposal = dict(original=a, verdict='not_completed', note='no replay', details=details,
                        evidence=dict(native_result_reference=ref,source='run',summary='timeout',
                                      expected='saved',observed='unconfirmed'))
        from workspace_return_review import parse_proposals
        def packet(change):
            return json.dumps(dict(version=1,reviews=[dict(proposal,details={**details,**change})]))
        for bad in (dict(ready_to_retry=True),dict(previous_request_id='other'),dict(criteria=''),
                    dict(wait_for={'event_id':'x','event_type':'x'}),dict(verify_only=1)):
            self.assertFalse(parse_proposals(packet(bad),[a]))
        def read(_,thread,turn):
            return dict(status='completed',thread_id=thread,turn_id=turn,effective_tool_items=['read'],
                        effective_tool_references={ref:['read']},hewitt_result_references={ref:['read']},
                        final_text=packet({}))
        from workspace_return_review import submit_bound_proposal
        native = read(None, THREAD, TURN)
        def submit(turn):
            return submit_bound_proposal(self.store,a,proposal,cfg,bg.target,turn,binding_file=binding)
        self.assertEqual('missing_verification_witness',submit(dict(native,hewitt_result_references={}))['status'])
        binding.write_text(json.dumps({**cfg,'workspace_return_review':{}}))
        self.assertEqual('verification_rejected',submit(native)['status'])
        with self.store.read_snapshot() as con:
            self.assertFalse(con.execute('SELECT 1 FROM dsh_recovery_dispatch').fetchone())
        binding.write_text(json.dumps(cfg))
        for _ in range(2):
            reconcile_return_reviews(self.db,self.journal,bg.target,None,read_turn=read,binding=binding)
        result, = self.journal.get_return_reviews(job['entry']['id'])
        self.assertEqual('已排只读核验',result['verdict'],result)
        with self.store.read_snapshot() as con:
            request, = con.execute("SELECT * FROM dsh_recovery_dispatch").fetchall()
            self.assertEqual(('queued','verify',a['request_id'],details['next_action'],'id and status'),
                             tuple(request[k] for k in ('state','purpose','previous_request_id','objective','criteria')))
            self.assertEqual(self.store.row(con,'items',a['item_id'])['state'],'needs_verification')

    def test_shared_proof_wakes_each_subscriber_once_without_authorizing_dispatch(self):
        from sample_return_wake import current_evidence, pending_action
        from receipt_disposition import record_and_read
        from review_evidence import related_evidence
        p = self.returned('producer')
        a,b,other = [self.returned(k) for k in ('one','two','unrelated')]
        binding = self.root/'route.json'
        target='workspace:fixture'
        binding.write_text(json.dumps({'sample_return_wake':{'review_thread_id':THREAD,'target_id':target}}))
        link=dict(kind='workflow',item_id=p['item_id'],generation=p['generation'])
        for original in (a,b,other):
            ref=self.store.record_attempt_evidence(original['item_id'],attempt=1,session_id='fixture',
                                                    trace_status='captured',tool_call_count=1)['id']
            self.deliver([original])
            blocker=dict(owner='reviewer',condition='compare configuration',
                         evidence=dict(id=ref,observed='configuration pending'))
            if original != other:
                self.assertIsNone(record_and_read(self.store,original,{},
                    reviewed_blocker=dict(blocker,dependency=dict(link,kind='employee'))))
                blocker['dependency']=link
            self.assertIsNotNone(record_and_read(self.store,original,{},reviewed_blocker=blocker))
            reconcile_return_reviews(self.db,self.journal,target,None,read_turn=lambda *_:'completed',binding=binding)
        def due():
            evidence = current_evidence(self.db, self.journal.dependency_receipts(target))
            return self.journal.reviews_with_new_evidence(target, THREAD, evidence)
        self.assertFalse(due())
        proof=dict(item_id=p['item_id'], generation=1, request_id=p['request_id'],
                   source='independent read', summary='version', expected='7',observed='7')
        self.store.resolve(p['item_id'],'verified','read',proof)
        self.assertCountEqual([a,b],due())
        with self.store.tx() as con:
            con.execute("UPDATE items SET attempt=attempt+1 WHERE id=?",(p['item_id'],))
        self.assertFalse(due())
        with self.store.tx() as con:
            con.execute("UPDATE items SET attempt=attempt-1 WHERE id=?",(p['item_id'],))
            self.assertEqual('Pending',pending_action(con,a))
            self.assertFalse(con.execute('SELECT 1 FROM dsh_recovery_dispatch').fetchone())
            for o in (a,p):
                con.execute("UPDATE items SET payload=? WHERE id=?",
                            (json.dumps(dict(business_objects=['workflow:7'])),o['item_id']))
            self.assertEqual(p['item_id'],related_evidence(con,a['item_id'])[0]['item_id'])
            self.assertFalse(related_evidence(con,other['item_id']))
            con.execute("UPDATE items SET payload=json_set(payload,'$.environment','different') WHERE id=?",
                        (a['item_id'],))
            self.assertFalse(related_evidence(con,a['item_id']))
            con.execute("UPDATE items SET payload=json_remove(payload,'$.environment') WHERE id=?",(a['item_id'],))
        for o in due():
            send_journaled_wake(self.journal,target_harness='codex',target_id=target,
                message='followup',mode='pending_review',seqs=[o['seq']],return_reviews=[o],
                deduplicate=False, deduplicate_events=False,
                deliver_fn=lambda *a,**k:{'stdout':f'Codex workspace fixture: thread {THREAD}, turn {TURN}'})
            reconcile_return_reviews(self.db,self.journal,target,None,read_turn=lambda *_:'completed',binding=binding)
        self.assertFalse(due())

    def test_ephemeral_native_events_survive_restart_without_desktop_history(self):
        from ephemeral_review import collect_turn
        from queue import Queue
        a = self.returned('background')
        self.store.record_attempt_evidence(a['item_id'], attempt=a['generation'],
            session_id='fixture', trace_status='captured', tool_call_count=3)
        body = self.store.get_attempt_evidence(a['item_id'], a['generation'], include_events=False)
        ref = body['attempts'][0]['id']
        proposal = dict(seq=a['seq'], owner='original supervisor', condition='need original sample',
                        observed='no eligible sample available', evidence_id=ref)
        stream = Queue()
        tool = dict(type='mcpToolCall', status='completed', server='yonclaw_tasks', tool='task_call',
                    result={'content':[{'type':'text', 'text':json.dumps(body)}]})
        for tid, turn, name in [('other', TURN, 'foreign'), (THREAD, 'other', 'older'), (THREAD, TURN, 'real')]:
            stream.put(dict(threadId=tid, turnId=turn, item=dict(tool, id=name)))
        stream.put(dict(threadId=THREAD, turnId=TURN, item=dict(id='answer', type='agentMessage',
                        phase='final_answer', text=json.dumps(proposal))))
        stream.put(dict(threadId=THREAD, turn={'id':TURN,'status':'completed'}))
        result = collect_turn(THREAD, TURN, stream)
        self.assertEqual({ref:['real']}, result['hewitt_result_references'])
        self.assertNotIn('tool_call_count', json.dumps(result))
        route_id = '10000000-1000-4000-8000-000000000099'
        binding = self.root/'route.json'
        target = 'workspace:fixture'
        binding.write_text(json.dumps({'sample_return_wake':{'review_thread_id':route_id,'target_id':target}}))
        wake = self.deliver([a])['entry']['id']
        self.journal.bind_ephemeral(wake, route_id, THREAD, TURN,
                                    f'Codex ephemeral fixture: thread {THREAD}, turn {TURN}')
        with self.assertRaises(ValueError):
            self.journal.finish_ephemeral(wake, dict(result, turn_id='other'))
        self.journal.finish_ephemeral(wake, result)
        journal = WakeJournal(self.journal_path)
        journal.interrupt_previous_reviews(target)
        from unittest.mock import patch
        with patch('receipt_disposition.record_and_read', return_value=None):
            reconcile_return_reviews(self.db, journal, target, None, binding=binding)
        self.assertEqual('review_unconsumed', journal.get_return_reviews(wake)[0]['status'])
        self.assertFalse(journal.missing_fixed_reviews(target, route_id, []))
        reconcile_return_reviews(self.db, journal, target, None,
                                 read_turn=lambda *_:self.fail('read desktop chat'), binding=binding)
        self.assertEqual('待自动接续', journal.get_return_reviews(wake)[0]['verdict'])
        from sample_return_wake import current_evidence
        self.assertFalse(journal.reviews_with_new_evidence(target, route_id, current_evidence(self.db)))

    def test_imported_and_fresh_returns_reopen_only_for_new_evidence(self):
        from sample_return_wake import deliver
        from types import SimpleNamespace
        target = 'workspace:fixture'
        self.store.task_classify(self.tid, project_tag='SAMPLE-Private')
        old, fresh = self.returned('old'), self.returned('fresh')
        binding = self.root/'route.json'
        binding.write_text(json.dumps({'sample_return_wake':{'review_thread_id':THREAD,
            'target_id':target, 'pending_review':True, 'import_review_seqs':[old['seq']]}}))
        cursor = self.root/'cursor'
        cursor.write_text(str(fresh['seq']-1))
        def submit(wake, item, message):
            return {'ok':True,'stdout':f'Codex workspace fixture: thread {THREAD}, turn {TURN}'}
        background = SimpleNamespace(target=target,busy=lambda *_:False, submit=submit)
        def scan():
            return deliver(self.db, cursor, None, target, journal_db=self.journal_path,
                           binding=binding, background=background)
        self.assertEqual([old['seq']], scan()['seqs'])
        self.assertEqual(str(fresh['seq']-1), cursor.read_text())
        self.assertEqual([fresh['seq']], scan()['seqs'])
        self.assertFalse(scan()['delivered'])
        self.reconcile()
        self.reconcile()
        from unittest.mock import patch
        with patch('time.time',return_value=time.time()+86400):
            self.assertFalse(scan()['delivered'])
        self.store.record_attempt_evidence(old['item_id'], attempt=old['generation'],
            session_id='other', trace_status='captured', tool_call_count=1)
        self.assertFalse(scan()['delivered'])
        self.store.record_attempt_evidence(old['item_id'], attempt=old['generation'],
            session_id='fixture', trace_status='captured', tool_call_count=1)
        self.assertEqual([old['seq']], scan()['seqs'])
        self.reconcile()
        self.assertFalse(scan()['delivered'])

    def test_ephemeral_disconnect_is_not_a_receipt(self):
        target = 'workspace:fixture'
        a = self.returned('interrupted')
        wake = self.deliver([a])['entry']['id']
        binding = self.root/'binding.json'
        binding.write_text(json.dumps({'sample_return_wake':{'review_thread_id':'policy','target_id':target}}))
        self.journal.bind_ephemeral(wake, 'policy', THREAD, TURN,
                                    f'Codex ephemeral fixture: thread {THREAD}, turn {TURN}')
        def scan():
            return reconcile_return_reviews(self.db, self.journal, target, None,
                     read_turn=lambda *_:self.fail('read desktop chat'), binding=binding)
        self.assertFalse(scan())
        self.journal.interrupt_previous_reviews(target)
        scan()
        self.assertEqual('review_unconsumed', self.journal.get_return_reviews(wake)[0]['status'])
        self.assertEqual([a['seq']], self.journal.missing_fixed_reviews(target, 'policy', []))

    def test_fixed_receipt_requires_matching_native_attempt_and_is_idempotent(self):
        from codex_workspace import _attempt_refs
        a = self.returned('blocked')
        record = self.store.record_attempt_evidence(a['item_id'], attempt=a['generation'],
            session_id='fixture', trace_status='captured', tool_call_count=3)
        body = self.store.get_attempt_evidence(a['item_id'], a['generation'], include_events=False)
        refs = list(_attempt_refs({'content': [{'type':'text', 'text':json.dumps(body)}]}))
        self.assertEqual(refs, [record['id']])
        binding = self.root/'route.json'
        target = 'workspace:fixture'
        binding.write_text(json.dumps({'sample_return_wake':{'review_thread_id':THREAD,'target_id':target}}))
        proposal = dict(seq=a['seq'], owner='snapshot owner', condition='scope check passes',
                        observed='scope check failed on another form', evidence_id=refs[0])
        turn = dict(status='completed', thread_id=THREAD, turn_id=TURN, effective_tool_items=['tool'],
                    hewitt_result_references={refs[0]:['tool']}, final_text=json.dumps(proposal))
        wake = self.deliver([a])['entry']['id']
        def scan():
            reconcile_return_reviews(self.db, self.journal, target, None,
                                     read_turn=lambda *args:turn, binding=binding)
            return self.journal.get_return_reviews(wake)[0]
        row = scan()
        self.assertEqual(row['verdict'], '待自动接续')
        with self.assertRaises(TaskError):
            self.store.acknowledge_receipt(a, '需要人协助')
        self.assertEqual(scan()['decision_seq'], row['decision_seq'])
        self.assertEqual(self.store.acknowledge_receipt(a, '明确阻塞')['event_seq'], row['decision_seq'])
        from sample_return_wake import pending_action
        from sample_return_wake import current_evidence
        def due(route=THREAD):
            return self.journal.reviews_with_new_evidence(target, route, current_evidence(self.db))
        self.assertFalse(due())
        self.store.record_attempt_evidence(a['item_id'], attempt=a['generation'],
            session_id='fixture', trace_status='captured', tool_call_count=4)
        self.assertEqual([a], due())
        self.assertFalse(due(TURN))
        with self.store.read_snapshot() as con:
            self.assertEqual('Pending', pending_action(con, a))
            self.assertEqual(self.store.row(con, 'items', a['item_id'])['state'], 'needs_verification')
            self.assertEqual(con.execute("SELECT count(*) FROM events WHERE action='receipt_disposition_recorded'").fetchone()[0], 1)
            self.assertFalse(con.execute('SELECT 1 FROM dsh_recovery_dispatch').fetchone())
        job = send_journaled_wake(self.journal, target_harness='codex', target_id=target,
            message='pending', mode='pending_review', seqs=[a['seq']], return_reviews=[a],
            deliver_fn=lambda *args,**kw:{'stdout':f'Codex workspace fixture: thread {THREAD}, turn {TURN}'})
        self.assertFalse(due())
        scan()
        self.assertEqual('Pending', self.journal.get_return_reviews(job['entry']['id'])[0]['verdict'])
        self.assertFalse(due())
        interrupted = send_journaled_wake(self.journal, target_harness='codex', target_id=target,
            message='recheck', mode='pending_review', seqs=[a['seq']], return_reviews=[a],
            deliver_fn=lambda *args,**kw:{'stdout':f'Codex workspace fixture: thread {THREAD}, turn {TURN}'})
        reconcile_return_reviews(self.db,self.journal,target,None,read_turn=lambda *_:'interrupted',binding=binding)
        missed, = self.journal.get_return_reviews(interrupted['entry']['id'])
        self.assertEqual(('review_unconsumed','Pending'),(missed['status'],missed['verdict']))
        with self.store.tx() as con:
            con.execute('UPDATE tasks SET paused=1 WHERE id=?', (a['task_id'],))
            self.assertEqual('held', pending_action(con, a))

    def test_pending_review_reads_queue_and_done_instead_of_a_chat_claim(self):
        from sample_return_wake import pending_action
        a = self.returned('queue')
        with self.store.tx() as con:
            con.execute("""INSERT INTO dsh_recovery_dispatch
                (id,task_id,item_id,expected_attempt,previous_request_id,note,state,created_at)
                VALUES ('job',?,?,?,?,'verify','queued',?)""",
                (a['task_id'],a['item_id'],a['generation'],a['request_id'],time.time()))
            self.assertEqual('Queue', pending_action(con, a))
            self.assertNotEqual('Queue', pending_action(con, dict(a, request_id='foreign')))
            con.execute("UPDATE items SET state='completed' WHERE id=?", (a['item_id'],))
            self.assertEqual('Done', pending_action(con, a))

    def test_direct_verified_review_requires_matching_completion_evidence(self):
        from receipt_disposition import record_and_read
        for key in ('exact', 'wrong_request', 'wrong_generation', 'no_identity'):
            a = self.returned(key)
            evidence = dict(source='fixture', summary='independent read', expected='A', observed='A')
            if key != 'no_identity':
                evidence.update(item_id=a['item_id'], generation=a['generation'] + (key == 'wrong_generation'),
                                request_id='other' if key == 'wrong_request' else a['request_id'])
            self.store.resolve(a['item_id'], 'verified', 'read A', evidence)
            saved = record_and_read(self.store,a,{})
            if key != 'exact':
                self.assertIsNone(saved)
                continue
            self.assertEqual('验收通过',saved[1]['state'])
            self.assertEqual(saved[0], self.store.acknowledge_receipt(a,'验收通过')['event_seq'])

    def test_fixed_blocker_uses_last_read_of_same_evidence_row(self):
        from sample_return_wake import reviewed_blocker
        original = self.returned('drill-down')
        packet = dict(seq=original['seq'], owner='reviewer', condition='readback',
                      observed='missing', evidence_id='row')
        turn = dict(thread_id=THREAD, turn_id=TURN, final_text=json.dumps(packet),
                    effective_tool_items=['brief', 'detail'],
                    hewitt_result_references={'row': ['brief', 'detail']})
        self.assertEqual(reviewed_blocker(turn, original)['evidence']['native_tool_item_id'], 'detail')
        turn['effective_tool_items'] = ['brief']
        self.assertIsNone(reviewed_blocker(turn, original))

    def test_fixed_blocker_rejects_unproven_stale_and_foreign_evidence(self):
        from sample_return_wake import reviewed_blocker
        from receipt_disposition import record_and_read
        a, b = self.returned('a'), self.returned('b')
        ref = self.store.record_attempt_evidence(a['item_id'], attempt=a['generation'],
            session_id='fixture', trace_status='captured', tool_call_count=1)['id']
        packet = dict(seq=a['seq'], owner='reviewer', condition='readback', observed='missing', evidence_id=ref)
        turn = dict(thread_id=THREAD, turn_id=TURN, final_text=json.dumps(packet), effective_tool_items=['ok'])
        self.assertIsNone(reviewed_blocker(turn, a))
        turn['hewitt_result_references'] = {ref:['ok']}
        self.assertIsNone(reviewed_blocker(turn, b))
        blocker = reviewed_blocker(turn, a)
        self.assertIsNone(record_and_read(self.store, b, {}, reviewed_blocker=blocker))
        self.assertIsNone(record_and_read(self.store, dict(a, generation=99), {}, reviewed_blocker=blocker))
        self.assertIsNone(reviewed_blocker(dict(turn, final_text=json.dumps(dict(packet, owner=' '))), a))
        with self.assertRaises(TaskError):
            self.store.acknowledge_receipt(a, '明确阻塞')

    def test_no_chat_ack_and_native_termination_leaves_unconsumed(self):
        original=self.returned('a')
        result=self.deliver([original])
        self.assertEqual([],self.reconcile(turn='inProgress'))
        (wake, reviews),=self.reconcile()
        self.assertEqual(result['entry']['id'],wake)
        self.assertEqual('review_unconsumed',reviews[0]['status'])
        self.assertTrue(self.deliver([original])['duplicate'])

    def test_old_unconsumed_wake_does_not_spend_the_next_native_lookup(self):
        first = self.returned('old')
        old = self.deliver([first])['entry']['id']
        self.reconcile(turn='interrupted')
        fresh = self.deliver([self.returned('fresh')])['entry']['id']
        batch = self.journal.active_return_reviews('workspace:fixture', limit=1)
        self.assertEqual([(fresh,True),(old,False)], [(w['id'],w['needs_turn']) for w in batch])

    def test_durable_partial_batch_and_legitimate_wait(self):
        a=self.returned('a'); b=self.returned('b')
        self.deliver([a,b])
        self.decide_help(a)
        (_,reviews),=self.reconcile(WakeJournal(self.journal_path),turn='interrupted')
        self.assertEqual(['acknowledged','review_unconsumed'],[r['status'] for r in reviews])
        self.assertEqual('need_help',reviews[0]['disposition'])

    def test_legacy_note_and_wrong_generation_or_request_not_decisions(self):
        a=self.returned('a')
        with self.store.tx() as c:
            payload={'source_return':a,'generation':a['generation'],'note':'x','reviewer':'r',
                     'handoff_id':'f','disposition':'completed'}
            self.store.event(c,self.tid,a['item_id'],'event_received',payload)
            self.store.event(c,self.tid,a['item_id'],'supervision_decided',
                             {**payload,'source_return':{**a,'generation':a['generation']-1}})
            self.store.event(c,self.tid,a['item_id'],'supervision_decided',
                             {**payload,'source_return':{**a,'request_id':'other'}})
            self.assertEqual('review_unconsumed',observe_return_reviews(c,[a],True)[0]['status'])

    def test_typed_committed_pass_and_retry_dispositions_are_distinct(self):
        a=self.returned('a'); b=self.returned('b')
        evidence={'source':'fixture://verified','summary':'test readback',
                  'expected':{'value':17},'observed':{'value':17}}
        next_i=self.store.add_item(self.tid,'following','following',depends_on=[a['item_id']])
        self.store.scan_supervision([self.tid])
        scopes={'queue':self.tid}
        for original,action in [(a,'verified'),(b,'retry')]:
            job=self.store.claim_supervision('fixture reviewer',[self.tid])
            self.assertEqual(original,job['packet']['source_return'])
            details={} if action=='verified' else {
                'previous_request_id':original['request_id'],'readback':evidence,
                'reason':'mismatch','next_action':'bounded fixture repair'}
            self.store.apply_supervision_decision(job['id'],job['claim_token'],
                {'version':1,'handoff_id':job['id'],'action':action,'note':'independent result',
                 'evidence':evidence,'details':details},[self.tid],scope=scopes)
        with self.store.tx() as c:
            results=observe_return_reviews(c,[a,b],True)
            self.assertEqual('completed',self.store.row(c,'items',a['item_id'])['state'])
            self.assertEqual('pending',self.store.row(c,'items',b['item_id'])['state'])
            self.assertEqual('pending',self.store.row(c,'items',next_i['id'])['state'])
        self.assertEqual(['verified','retry'],[r['decision_action'] for r in results])
        self.assertEqual('completed',results[0]['disposition'])
        from work_handoff import supervisor_followup
        with self.store.read_snapshot() as con:
            next_item = dict(self.store.row(con,'items',b['item_id']))
            next_item['attempt'] += 1
            self.assertIn('bounded fixture repair',supervisor_followup(con,next_item))
            next_item['attempt'] += 1
            self.assertNotIn('bounded fixture repair',supervisor_followup(con,next_item))


    def test_later_durable_wait_resolves_gapped_review_without_waking_again(self):
        a=self.returned('a')
        wake=self.deliver([a])['entry']['id']
        self.reconcile()
        self.assertEqual('review_unconsumed',self.journal.get_return_reviews(wake)[0]['status'])
        self.decide_help(a)
        self.assertEqual([],self.reconcile(WakeJournal(self.journal_path),turn=None))
        self.assertEqual('acknowledged',self.journal.get_return_reviews(wake)[0]['status'])

    def test_exact_native_proposal_commits_only_authorized_original(self):
        other=self.returned('other')
        self.store.scan_supervision([self.tid])
        busy=self.store.claim_supervision('existing reviewer',[self.tid])
        self.assertEqual(other,busy['packet']['source_return'])
        a=self.returned('a'); b=self.returned('b')
        target='workspace:fixture'
        binding=self.root/'binding.json'
        def set_scope(originals):
            binding.write_text(json.dumps({'workspace_return_review':{'enabled':True,'target_id':target,
              'allowed_originals':[{'task_id':i['task_id'],'item_id':i['item_id']} for i in originals]}}),encoding='utf8')
        set_scope([a,b])
        result=send_journaled_wake(self.journal,target_harness='codex',target_id=target,
          message='fixture only',seqs=[a['seq'],b['seq']],return_reviews=[a,b],
          apply_allowed_seqs=[a['seq']],deduplicate_events=True,
          deliver_fn=lambda *args,**kw:{'stdout':f'Codex workspace fixture: thread {THREAD}, turn {TURN}'})
        proposal=lambda x:{'original':x,'verdict':'completed','note':'fixture evidence','details':{},
            'evidence':{'source':'fixture verified','summary':'same value','expected':{'x':1},'observed':{'x':1},'native_result_reference':THREAD}}
        packet={'version':1,'reviews':[proposal(a),proposal(b)]}
        def read(_,thread,turn):
            return {'status':'completed','thread_id':thread,'turn_id':turn,'effective_tool_items':['fixture tool witness'],'effective_tool_references':{THREAD:['fixture tool witness']},'final_text':json.dumps(packet)}
        reconcile_return_reviews(self.db,self.journal,target,None,read_turn=read,binding=binding)
        first=self.journal.get_return_reviews(result['entry']['id'])
        self.assertEqual(['awaiting_review_slot','review_unconsumed'],[r['status'] for r in first])
        self.assertEqual('supervisor_slot_busy',first[0]['cause'])
        self.store.finish_supervision(busy['id'],busy['claim_token'],'need_help','Await existing external event',
            {'next_action':'Read signed reference','evidence':{'source':'original readback'},
             'wait_for':{'kind':'external'}})
        reconcile_return_reviews(self.db,WakeJournal(self.journal_path),target,None,read_turn=read,binding=binding)
        rows=self.journal.get_return_reviews(result['entry']['id'])
        self.assertEqual(['acknowledged','review_unconsumed'],[r['status'] for r in rows])
        with self.store.tx() as c:
            self.assertEqual('completed',self.store.row(c,'items',a['item_id'])['state'])
            self.assertEqual('needs_verification',self.store.row(c,'items',b['item_id'])['state'])
            raw=c.execute("SELECT data FROM events WHERE item_id=? AND action='supervision_decided'",
                          (a['item_id'],)).fetchone()[0]
            self.assertNotIn(THREAD,raw)
            self.assertNotIn('native_result_reference',raw)

    def test_seven_legacy_unknowns_do_not_block_exact_readback_settlement(self):
        from workspace_return_review import submit_bound_proposal
        old = [self.returned(f'unknown-{i}') for i in range(7)]
        self.store.scan_supervision([self.tid])
        with self.store.tx() as con:
            self.assertEqual(7, con.execute("""
                UPDATE supervisor_handoffs SET state='unknown',worker='former review owner',
                    lease_until=1,execution_count=1
                WHERE task_id=? AND state='queued'""", (self.tid,)).rowcount)
        a = self.returned('independent')
        target = 'workspace:fixture'
        binding = {'workspace_return_review': {'target_id': target, 'enabled': True,
            'allowed_originals': [dict(task_id=self.tid,item_id=a['item_id'])]}}
        native = dict(status='completed',thread_id=THREAD,turn_id=TURN,effective_tool_items=['observed'])
        p = dict(original=a,verdict='completed',details={},note='fixture readback',
                 evidence=dict(source='fixture',summary='exact observation',expected=17,observed=17,
                               native_tool_item_id='observed'))
        retry = dict(p, verdict='not_completed', details={'ready_to_retry': True})
        self.assertEqual('supervisor_slot_busy',
                         submit_bound_proposal(self.store,a,retry,binding,target,native)['status'])
        self.assertEqual('outside_exact_review_scope',
                         submit_bound_proposal(self.store,a,p,{},target,native)['status'])
        self.assertEqual('outside_exact_review_scope', submit_bound_proposal(
            self.store,a,p,{**binding,'sample_return_wake':{'external_item_ids':[a['item_id']]}},target,native)['status'])
        self.assertEqual('native_turn_has_no_tool_witness',submit_bound_proposal(
            self.store,a,p,binding,target,{**native,'effective_tool_items': []})['status'])
        self.assertEqual('typed_decision_committed',
                         submit_bound_proposal(self.store,a,p,binding,target,native)['status'])
        with self.store.read_snapshot() as con:
            rows = list(con.execute("""SELECT item_id,state,provider_receipt,provider_started,
                provider_terminal,execution_count FROM supervisor_handoffs WHERE state='unknown'"""))
            self.assertEqual({r['item_id'] for r in old}, {r['item_id'] for r in rows})
            self.assertTrue(all(tuple(r)[1:] == ('unknown','{}',0,0,1) for r in rows))
            self.assertEqual('completed', self.store.row(con,'items',a['item_id'])['state'])
        self.assertNotEqual('typed_decision_committed', submit_bound_proposal(
            self.store,a,p,binding,target,native)['status'])

    def test_settlement_still_respects_possible_launch_relatedness_and_active_direct(self):
        other = self.returned('other')
        self.store.scan_supervision([self.tid])
        own = self.returned('own')
        with self.store.tx() as con:
            con.execute("UPDATE supervisor_handoffs SET state='unknown',provider_receipt=? WHERE item_id=?",
                        (json.dumps({'request_id':'maybe-started'}),other['item_id']))
        claim = lambda ident: self.store._claim_exact_return_review(ident, 'fixture', settle_only=True)
        def blocked():
            self.assertEqual({'deferred':'supervisor_slot_busy'},claim(own))
            self.assertIsNone(claim(other))
        blocked()
        with self.store.tx() as con:
            con.execute("UPDATE supervisor_handoffs SET provider_receipt='{}' WHERE item_id=?",
                        (other['item_id'],))
            con.executemany("INSERT INTO item_resources VALUES (?,'test:shared')",
                            ((other['item_id'],),(own['item_id'],)))
        blocked()
        with self.store.tx() as con:
            con.execute("DELETE FROM item_resources")
            con.execute("INSERT INTO item_waits VALUES (?,NULL,?,'explicit wait')",
                        (other['item_id'],'yoncode-followup:'+own['item_id']))
        blocked()
        with self.store.tx() as con:
            con.execute("DELETE FROM item_waits")
            con.execute("INSERT INTO item_waits VALUES (?,NULL,?,'reverse wait')",
                        (own['item_id'],'yoncode-followup:'+other['item_id']))
        blocked()
        with self.store.tx() as con:
            con.execute("DELETE FROM item_waits")
            con.execute("UPDATE items SET payload=? WHERE id=?",
                        (json.dumps({'target_item_id':own['item_id']}),other['item_id']))
        blocked()
        with self.store.tx() as con:
            con.execute("UPDATE items SET payload=? WHERE id=?",
                        (json.dumps({'target_item_id':[]}),other['item_id']))
        blocked()
        with self.store.tx() as con:
            con.execute("UPDATE items SET payload='{}'")
            con.execute("""INSERT INTO conductor_direct_runs(item_id,generation,provider,invoked)
                VALUES (?,?,'codex',1)""", (other['item_id'],other['generation']))
        blocked()

    def test_host_settlement_capability_cannot_invoke_provider_or_retry(self):
        item = self.returned('host-only')
        claim = self.store._claim_exact_return_review(item,'fixture',settle_only=True)
        for action in (
            lambda: self.store.validate_supervision_target(claim['id'],claim['claim_token']),
            lambda: self.store.bind_supervisor_provider(claim['id'],claim['claim_token'],'command'),
            lambda: self.store.observe_supervision(claim['id'],claim['claim_token'],
                dict(type='provider_invoking',provider='codex_workspace_return',request_id='must-not-launch')),
            lambda: self.store.finish_supervision(claim['id'],claim['claim_token'],'executable','must not release'),
            lambda: self.store.finish_supervision(claim['id'],claim['claim_token'],'need_help','must not queue',
                                                   details={'ready_to_retry':True}),
        ):
            with self.subTest(action=action), self.assertRaisesRegex(TaskError, 'host-only'):
                action()
        for action in ('retry','route','decompose'):
            with self.subTest(action=action), self.assertRaisesRegex(TaskError, 'host-only'):
                self.store.apply_supervision_decision(claim['id'],claim['claim_token'],
                    {'version':1,'handoff_id':claim['id'],'action':action,
                     'note':'must not write','details':{}},allowed_task_ids=[self.tid])

    def test_bound_native_receipt_fails_closed_after_revoke_or_wrong_turn(self):
        a=self.returned('a')
        target='workspace:fixture'
        r=send_journaled_wake(self.journal,target_harness='codex',target_id=target,
          message='fixture only',seqs=[a['seq']],return_reviews=[a],apply_allowed_seqs=[a['seq']],
          deliver_fn=lambda *args,**kw:{'stdout':f'Codex workspace fixture: thread {THREAD}, turn {TURN}'})
        packet={'version':1,'reviews':[{'original':a,'verdict':'not_completed','note':'only fixture',
          'evidence':{'source':'fixture'},'details':{'next_action':'read waiting record','wait_for':'result'}}]}
        def read(_,thread,turn):
            return {'status':'completed','thread_id':thread,'turn_id':turn,'effective_tool_items':['fixture tool witness'],'final_text':json.dumps(packet)}
        reconcile_return_reviews(self.db,self.journal,target,None,read_turn=read,binding=None)
        self.assertEqual('review_unconsumed',self.journal.get_return_reviews(r['entry']['id'])[0]['status'])
        with self.store.tx() as c:
            self.assertFalse(c.execute("SELECT 1 FROM supervisor_handoffs WHERE item_id=?",(a['item_id'],)).fetchone())

    def test_exact_missing_proposal_requests_existing_safe_review_only_once(self):
        a=self.returned('a'); b=self.returned('b')
        target='workspace:fixture'
        binding=self.root/'binding.json'
        binding.write_text(json.dumps({'workspace_return_review':{'enabled':True,'target_id':target,
            'allowed_originals':[{'task_id':a['task_id'],'item_id':a['item_id']}]},
            'supervisor':{'enabled':True,'task_ids':[self.tid]}}),encoding='utf8')
        r=send_journaled_wake(self.journal,target_harness='codex',target_id=target,message='fixture only',
            seqs=[a['seq'],b['seq']],return_reviews=[a,b],apply_allowed_seqs=[a['seq']],
            deliver_fn=lambda *args,**kw:{'stdout':f'Codex workspace fixture: thread {THREAD}, turn {TURN}'})
        for _ in range(2):
            reconcile_return_reviews(self.db,self.journal,target,None,binding=binding,
                read_turn=lambda _,thread,turn:{'status':'completed','thread_id':thread,'turn_id':turn,
                    'effective_tool_items':[],'final_text':'an answer, not a review'})
        reviews=self.journal.get_return_reviews(r['entry']['id'])
        self.assertEqual(['queued_existing_typed_supervision',''],[x['recovery'] for x in reviews])
        with self.store.tx() as c:
            self.assertEqual([(a['item_id'],'queued')],[tuple(x) for x in c.execute(
                "select item_id,state from supervisor_handoffs")])
            self.assertEqual(['needs_verification','needs_verification'],[store_row['state']
                for store_row in [self.store.row(c,'items',a['item_id']),self.store.row(c,'items',b['item_id'])]])

    def test_structured_chat_without_a_native_tool_witness_does_not_apply(self):
        a=self.returned('a')
        target='workspace:fixture'
        binding=self.root/'binding.json'
        binding.write_text(json.dumps({'workspace_return_review':{'enabled':True,'target_id':target,
            'allowed_originals':[{'task_id':a['task_id'],'item_id':a['item_id']}]}}),encoding='utf8')
        r=send_journaled_wake(self.journal,target_harness='codex',target_id=target,message='fixture only',
            seqs=[a['seq']],return_reviews=[a],apply_allowed_seqs=[a['seq']],
            deliver_fn=lambda *args,**kw:{'stdout':f'Codex workspace fixture: thread {THREAD}, turn {TURN}'})
        proposal={'original':a,'verdict':'not_completed','note':'this JSON was only typed by chat',
                  'evidence':{'source':'fixture','native_tool_item_id':'fixture'},'details':{'next_action':'read later','wait_for':{'event_type':'result','event_id':'reference-result'},'next_owner':'fixture support','gap':'sample missing',
                  'reason':'waiting for registered sample','prerequisite':'fixture emitted'}}
        reconcile_return_reviews(self.db,self.journal,target,None,binding=binding,
            read_turn=lambda _,thread,turn:{'status':'completed','thread_id':thread,'turn_id':turn,
               'effective_tool_items':[],'final_text':json.dumps({'version':1,'reviews':[proposal]})})
        row=self.journal.get_return_reviews(r['entry']['id'])[0]
        self.assertEqual(('review_unconsumed','native_turn_has_no_tool_witness'),(row['status'],row['cause']))

    def test_native_output_contract_applies_only_to_granted_verification(self):
        from contextlib import nullcontext
        from unittest.mock import patch
        from sample_return_wake import deliver
        from return_review_contract import verification_return_schema
        self.store.task_classify(self.tid, project_tag='SAMPLE-Private')
        a = self.returned('granted')
        b = self.returned('ungranted')
        target = 'workspace:' + str(self.root)
        binding = self.root / 'binding.json'
        binding.write_text(json.dumps({'workspace_return_review': {'enabled':True,'target_id':target,
            'allowed_originals':[{'task_id':self.tid,'item_id':a['item_id']}]}}), encoding='utf8')
        cursor = self.root / 'cursor'
        cursor.write_text('0')
        def native(method, params):
            if method == 'thread/start':
                return {'thread': {'id':THREAD, 'cwd':str(self.root)}}
            self.assertEqual('turn/start', method)
            schema = params['outputSchema']
            self.assertEqual(verification_return_schema([a]), schema)
            self.assertNotIn(b['request_id'], json.dumps(schema))
            self.assertIn('readback', schema['properties']['reviews']['items']['anyOf'][1]
                          ['properties']['details']['anyOf'][0]['required'])
            self.assertIn('summary', schema['$defs']['readback']['required'])
            return {'turn':{'id':TURN, 'status':'inProgress'}}
        with patch('codex_workspace.daemon', return_value=nullcontext(native)):
            result = deliver(self.db, cursor, 'fixture', target, journal_db=self.journal_path, binding=str(binding))
        self.assertTrue(result['delivered'])
        self.assertEqual({a['seq'], b['seq']}, set(result['seqs']))

    def test_repeated_structured_evidence_requires_exact_provider_attempt(self):
        from codex_workspace import project_turn
        from workspace_return_review import submit_bound_proposal

        a = self.returned("read-twice")
        b = self.returned("other-original")
        self.store.record_attempt_evidence(a["item_id"], attempt=a["generation"],
            session_id="fixture", trace_status="captured", tool_call_count=3)
        body = self.store.get_attempt_evidence(a["item_id"], a["generation"], include_events=False)
        ref = body["attempts"][0]["id"]
        target = "workspace:fixture"
        cfg = {"workspace_return_review":{"enabled":True, "target_id":target, "allowed_originals":[
            {"task_id":self.tid,"item_id":o["item_id"]} for o in (a,b)]}}
        def tool(tool_id, data):
            return dict(id=tool_id, type="mcpToolCall", status="completed", server="yonclaw_tasks",
                        tool="task_call", result={"content":[{"type":"text","text":json.dumps(data)}]})
        def decision(o, calls):
            turn = project_turn(THREAD, dict(id=TURN, status="completed", items=calls))
            proposal = dict(original=o, verdict="not_completed", note="wait for verification",
                evidence=dict(native_result_reference=ref, source="original", summary="read",
                              expected="done", observed="missing"),
                details=dict(reason="unknown", gap="sample", next_owner="owner",
                             prerequisite="sample", next_action="verify",
                             wait_for=dict(event_id="sample",event_type="ready")))
            return submit_bound_proposal(self.store, o, proposal, cfg, target, turn)["status"]
        mentions = [tool("first", {"ref":ref}), tool("second", {"ref":ref})]
        reads = [tool("brief", body), tool("detail", body)]
        self.assertEqual("native_evidence_not_from_this_turn", decision(a, mentions))
        self.assertEqual("native_evidence_not_from_this_turn", decision(b, reads))
        self.assertEqual("native_evidence_not_from_this_turn", decision(dict(a, request_id=TURN), reads))
        self.assertEqual("typed_decision_committed", decision(a, reads + mentions))
        with self.store.read_snapshot() as con:
            result = con.execute("SELECT data FROM events WHERE item_id=? AND action='supervision_decided'",
                                 (a["item_id"],)).fetchone()
            self.assertEqual("detail", json.loads(result[0])["details"]["evidence"]["native_tool_item_id"])

    def test_not_completed_ready_claims_same_original_next_generation(self):
        self.check_negative_review(mismatch=False)

    def test_not_completed_with_mismatched_readback_stays_on_original_without_retry(self):
        self.check_negative_review(mismatch=True)

    def check_negative_review(self, mismatch):
        from work_handoff import claim_work
        from receipt_disposition import record_and_read
        a=self.returned('a')
        scope={'queue':self.tid,'workspace':str(self.root),'project_tag':'fixture'}
        with self.store.tx() as c:
            c.execute('INSERT INTO dsh_provider_routes VALUES(?,?,0)',
                      (self.tid,json.dumps(scope)))
        target='workspace:fixture'
        binding=self.root/'binding.json'
        binding.write_text(json.dumps({'workspace_return_review':{'enabled':True,'target_id':target,
            'allowed_originals':[{'task_id':a['task_id'],'item_id':a['item_id']}]}}),encoding='utf8')
        result=send_journaled_wake(self.journal,target_harness='codex',target_id=target,message='fixture',
            seqs=[a['seq']],return_reviews=[a],apply_allowed_seqs=[a['seq']],
            deliver_fn=lambda *args,**kw:{'stdout':f'Codex workspace fixture: thread {THREAD}, turn {TURN}'})
        evidence={'source':'fixture://read','summary':'read original result',
                  'expected':{'value':1},'observed':{'value':1},'native_tool_item_id':'fixture'}
        proposal={'original':a,'verdict':'not_completed','note':'remaining bounded validation',
            'evidence':evidence,'details':{'gap':'fixture final validation missing',
                'reason':'first execution ended with incomplete acceptance','next_action':'rerun only guarded fixture verification',
                'next_owner':'fixture ordinary Executor','prerequisite':'previous execution terminated; readback saved',
                'ready_to_retry':True,'previous_request_id':a['request_id'],'readback':evidence}}
        proposal['evidence'] = {**evidence, 'expected': 'all acceptance criteria met', 'observed': 'remaining gap'}
        if mismatch:
            proposal['details']['readback'] = {**evidence,'observed':{'value':2}}
        reconcile_return_reviews(self.db,self.journal,target,None,binding=binding,
            read_turn=lambda _,thread,turn:{'status':'completed','thread_id':thread,'turn_id':turn,
                  'effective_tool_items':['fixture'], 'final_text':json.dumps({'version':1,'reviews':[proposal]})})
        receipt=self.journal.get_return_reviews(result['entry']['id'])[0]
        self.assertEqual(('acknowledged','not_completed'),(receipt['status'],receipt['verdict']))
        if mismatch:
            with self.store.read_snapshot() as c:
                self.assertEqual('needs_verification', self.store.row(c,'items',a['item_id'])['state'])
                row = c.execute('SELECT data FROM events WHERE seq=?',(receipt['decision_seq'],)).fetchone()
                self.assertEqual('prior_effect_readback_mismatch',json.loads(row[0])['details']['retry_held'])
                self.assertEqual([], list(self.store.workspace_continuations(c, [a['item_id']])))
                from unittest.mock import patch
                with patch('supervisor_state.time.time', return_value=time.time()+300):
                    action, = self.store.workspace_continuations(c, [a['item_id']])
                    self.assertEqual(receipt['decision_seq'], action['trigger'])
            self.assertEqual('待自动接续',record_and_read(self.store,a,receipt)[1]['state'])
            return
        with self.store.tx() as c:
            self.assertEqual('pending',self.store.row(c,'items',a['item_id'])['state'])
        claimed=claim_work(self.store,scope)
        self.assertEqual((a['item_id'],a['generation']+1),(claimed['id'],claimed['attempt']))
        with self.store.tx() as c:
            applied=c.execute("SELECT seq FROM events WHERE item_id=? AND action='supervisor_decision_applied'",
                              (a['item_id'],)).fetchone()[0]
            subsequent=c.execute("SELECT seq,data FROM events WHERE item_id=? AND action='claimed' ORDER BY seq DESC",
                              (a['item_id'],)).fetchone()
            self.assertLess(applied,receipt['decision_seq'])
            self.assertLess(receipt['decision_seq'],subsequent[0])
            self.assertEqual(a['generation']+1,json.loads(subsequent[1])['attempt'])
        # Even after the next generation starts, the ordinary retry is a
        # committed dispatch, not a missing dsh_recovery_dispatch request.
        self.assertIsNone(record_and_read(self.store,a,dict(receipt,decision_seq=applied)))
        saved = record_and_read(self.store,a,receipt)
        self.assertEqual('已排原单续作', saved[1]['state'])
        self.assertEqual(saved, record_and_read(self.store,a,receipt))

    def test_answer_resumes_only_the_exact_queued_verification_once(self):
        from unittest.mock import patch
        from uuid import uuid4
        from sample_return_wake import deliver, workspace_actions
        from codex_workspace import project_turn
        from recovery_dispatch import next_request, status
        from workspace_return_review import parse_proposals, submit_bound_proposal
        self.store.task_classify(self.tid, project_tag='SAMPLE-Private')
        a = self.returned('verify-answer')
        target, binding, cursor = 'workspace:' + str(self.root), self.root/'binding.json', self.root/'cursor'
        route = {'target_id': target, 'review_thread_id': THREAD}
        cfg = {'sample_return_wake':route, 'workspace_return_review':{
            'enabled': True, 'target_id':target, 'allowed_originals':[{'task_id':self.tid,'item_id':a['item_id']}]}}
        binding.write_text(json.dumps(cfg))
        job = self.store._claim_exact_return_review(a, 'reviewer')
        request = str(uuid4())
        self.store.finish_supervision(job['id'],job['claim_token'],'need_human_action','choose source',{
            'workspace_verdict':'not_completed', 'wait_for':{'kind':'human_response'},
            'problem':'source unknown','attempted_checks':[{'check':'index','result':'two matches'}],
            'why_agent_cannot_resolve':'owner chooses','human_action':'choose A or B',
            'recommendation':'A','options':['A','B'],'resume_plan':'inspect chosen source',
            'impact':'blocked','next_owner':'owner','prerequisite':'which source','evidence':{'source':'index'}})
        with self.store.tx() as con:
            con.execute("INSERT INTO dsh_workspace_queues VALUES(?, 'SAMPLE-Private', ?)",(str(self.root),self.tid))
        self.assertFalse(workspace_actions(self.db,cfg,target))
        from receipt_disposition import record_and_read
        with self.store.read_snapshot() as con:
            decision, = observe_return_reviews(con, [a], True)
        event, signed = record_and_read(self.store, a, decision)
        self.assertEqual(('需要人协助','choose A or B','inspect chosen source'),
                         (signed['state'], signed['condition'], signed['resume_plan']))
        self.assertEqual(event, self.store.acknowledge_receipt(a, '需要人协助')['event_seq'])
        with self.assertRaises(TaskError):
            self.store.acknowledge_receipt(a, '待自动接续')
        handoff = self.store.answer_supervision(job['id'], 'A; inspect queued request ' + request)
        from sample_return_wake import previous_answer_hint
        self.assertIn(job['id'], previous_answer_hint(self.db, a))
        self.assertFalse(previous_answer_hint(self.db, dict(a, item_id=TURN)))
        with self.store.tx() as con:
            con.execute("""INSERT INTO dsh_recovery_dispatch
                (id,task_id,item_id,expected_attempt,previous_request_id,note,state,created_at,purpose)
                VALUES (?,?,?,?,?,'read A','queued',?,'verify')""",
                (request,self.tid,a['item_id'],a['generation'],a['request_id'],time.time()))
            cursor.write_text(str(con.execute('SELECT max(seq) FROM events').fetchone()[0]))
        def eligible():
            return next_request(self.store, {'queue': self.tid}, ready_only=True)
        self.assertFalse(eligible())
        action, = workspace_actions(self.db,cfg,target)
        resume = action['continuation']
        self.assertFalse(workspace_actions(self.db,dict(cfg,sample_return_wake=dict(route,external_item_ids=[a['item_id']])),target))
        self.assertFalse(workspace_actions(self.db,dict(cfg,supervisor={'enabled':True,'task_ids':[self.tid]}),target))
        newer = self.returned('newer')
        with patch('codex_workspace.review_chat_busy',return_value=False), patch('codex_workspace.start_supervisor',
                return_value={'stdout':f'Codex workspace fixture: thread {THREAD}, turn {TURN}'}) as start:
            def scan():
                return deliver(self.db,cursor,'fixture',target,journal_db=self.journal_path,binding=binding)
            wake = scan()
            self.assertEqual([resume['trigger']], wake['seqs'])
            notice = start.call_args.args[2]
            self.assertIn(job['id'],notice)
            self.assertLess(len(notice),240)
            self.assertNotIn(request,notice)
            self.assertLess(int(cursor.read_text()),newer['seq'])
            start.assert_called_once()
            self.assertEqual([newer['seq']],scan()['seqs'])
            self.assertFalse(scan()['delivered'])
            self.assertEqual(2,start.call_count)
        details = dict(reason='A selected',gap='not checked',next_action='read A',next_owner='executor',
                       prerequisite='source A',verification_request_id=request)
        proposal = dict(original=a,verdict='not_completed',note='check A',details=details,
                        evidence=dict(source='index',summary='A requested',expected='A',observed='A',
                                      native_result_reference=request))
        def answer(d):
            return json.dumps({'version':1,'reviews':[dict(proposal, details=d)]})
        for change in [dict(verification_request_id=[]),dict(ready_to_retry=True),dict(wait_for={})]:
            self.assertFalse(parse_proposals(answer({**details,**change}),[a]))
        def read(tool, data):
            return dict(type='mcpToolCall',server='yonclaw_tasks',tool=tool,id=tool,status='completed',
                        result={'content':[{'type':'text','text':json.dumps(data)}]})
        body = dict(id=a['item_id'],attempt=a['generation'],recovery=status(self.store,a['item_id']))
        turn = project_turn(THREAD,dict(id=TURN,status='completed',items=[
            read('task_call',handoff), read('toolkit',body),
            dict(type='agentMessage',phase='final_answer',text=answer(details))]))
        self.assertEqual(2, len(turn["effective_tool_references"][request]))
        ambiguous = dict(turn["effective_tool_references"])
        ambiguous[job["id"]] = ambiguous[request]
        rejected = submit_bound_proposal(self.store, a, proposal, cfg, target,
            dict(turn, effective_tool_references=ambiguous), continuation=resume)
        self.assertEqual("native_evidence_not_from_this_turn", rejected["status"])
        for bad in [dict(hewitt_handoff_reads={}),dict(hewitt_verification_reads={request:1})]:
            result = submit_bound_proposal(self.store,a,proposal,cfg,target,{**turn,**bad},continuation=resume)
            self.assertIn(result['status'],('missing_handoff_readback','verification_request_not_confirmed'))
            self.assertFalse(eligible())
        with self.store.read_snapshot() as con:
            self.assertEqual('review_unconsumed',observe_return_reviews(con,[a],True,after_seq=resume['trigger'])[0]['status'])
        reconcile_return_reviews(self.db,WakeJournal(self.journal_path),target,None,read_turn=lambda *_:turn,binding=binding)
        receipt, = self.journal.get_return_reviews(wake['entry_id'])
        self.assertEqual('acknowledged',receipt['status'],receipt['cause'])
        self.assertGreater(receipt['decision_seq'],resume['trigger'])
        self.assertEqual(request,eligible()['id'])
        self.assertFalse(workspace_actions(self.db,cfg,target))
        self.assertEqual('needs_verification',self.store.get_supervision(a['item_id'])['lifecycle_state'])
        self.assertIsNone(self.store._claim_exact_return_review(a,'duplicate',continuation=resume))

    def test_incomplete_human_answer_cannot_consume_original(self):
        from workspace_return_review import submit_bound_proposal
        from return_review_contract import verification_return_schema
        a = self.returned('human')
        target = 'workspace:fixture'
        binding = {'workspace_return_review': {'target_id': target, 'enabled':True,
                   'allowed_originals':[dict(task_id=self.tid,item_id=a['item_id'])]}}
        native = dict(status='completed',thread_id=THREAD,turn_id=TURN,effective_tool_items=['read'])
        details = dict(human_action_required=True,wait_for={'kind':'human_response'},
                       reason='missing rate',gap='rate',next_action='verify',next_owner='finance',prerequisite='rate')
        p = dict(original=a,verdict='not_completed',details=details,note='rate approval',
                 evidence={'native_tool_item_id':'read','source':'fixture'})
        result = submit_bound_proposal(self.store,a,p,binding,target,native)
        self.assertEqual('incomplete_human_escalation',result['status'])
        with self.store.read_snapshot() as con:
            self.assertIsNone(con.execute("SELECT 1 FROM supervisor_handoffs WHERE item_id=?",(a['item_id'],)).fetchone())
        details.update(problem='rate missing',attempted_checks=[dict(check='rate table',result='empty')],
                       why_agent_cannot_resolve='owner approval',human_action='supply rate',
                       recommendation='approve a rate',resume_plan='verify',impact='amount pending',
                       options=['approve a rate'])
        schema = verification_return_schema([a])['properties']['reviews']['items']['anyOf'][1]
        self.assertEqual(set(details),set(schema['properties']['details']['anyOf'][2]['required']))
        self.assertEqual('typed_decision_committed',submit_bound_proposal(self.store,a,p,binding,target,native)['status'])

    def test_only_two_business_verdicts_and_complete_handoff_for_wait(self):
        from workspace_return_review import parse_proposals
        a=self.returned('a')
        p={'original':a,'verdict':'not_completed','note':'fixture note','evidence':{'source':'fixture','native_tool_item_id':'fixture'},
           'details':{'next_action':'read after external grant','wait_for':{'event_type':'grant','event_id':'exact-grant'},'gap':'missing grant',
                      'next_owner':'named configuration owner','reason':'real dependency','prerequisite':'grant'}}
        wrap=lambda x:json.dumps({'version':1,'reviews':[x]})
        self.assertEqual({a['seq']:p},parse_proposals(wrap(p),[a]))
        self.assertEqual({},parse_proposals(wrap({**p,'verdict':'needs_verification'}),[a]))
        for key in ('gap','reason','next_action','next_owner','prerequisite','wait_for'):
            self.assertEqual({},parse_proposals(wrap({**p,'details':{k:v for k,v in p['details'].items()
                             if k!=key}}),[a]))

    def test_same_acknowledged_wait_does_not_repeat_without_new_condition(self):
        from unittest.mock import patch
        a=self.returned('a')
        self.store.scan_supervision([self.tid])
        job=self.store.claim_supervision('reviewer',[self.tid])
        self.store.finish_supervision(job['id'],job['claim_token'],'need_help','awaiting source',
            {'workspace_verdict':'not_completed','reason':'not available','gap':'source not ready',
             'next_action':'read authorised source','next_owner':'fixture owner','prerequisite':'event',
             'wait_for':{'event_type':'scope_ready','event_id':'new-evidence'},'evidence':{'source':'independent fixture observation'}})
        with patch('supervisor_state.time.time',return_value=time.time()+7200):
            self.assertIsNone(self.store.claim_supervision('unused reviewer',[self.tid]))
            self.store.ingest_event(self.tid,'other-sibling','scope_ready',{'evidence':'unrelated'})
            self.assertIsNone(self.store.claim_supervision('unused reviewer',[self.tid]))
            self.store.ingest_event(self.tid,'new-evidence','scope_ready',{'evidence':'new'})
            self.assertIsNotNone(self.store.claim_supervision('next action owner',[self.tid]))

    def test_workspace_wait_requires_exact_fresh_dependency_and_unpaused_owner(self):
        a = self.returned('wait')
        job = self.store._claim_exact_return_review(a, 'reviewer')
        self.store.finish_supervision(job['id'],job['claim_token'],'need_help','awaiting source',
            {'workspace_verdict':'not_completed','next_action':'read source','next_owner':'owner',
             'prerequisite':'source','wait_for':{'event_type':'available','event_id':'source'},
             'evidence':{'source':'directory'}})
        def actions():
            with self.store.read_snapshot() as con:
                return list(self.store.workspace_continuations(con,[a['item_id']]))
        self.store.ingest_event(self.tid,'unrelated','available',{})
        self.assertFalse(actions())
        self.store.ingest_event(self.tid,'source','available',{})
        action, = actions()
        self.assertEqual('dependency_satisfied',action['reason'])
        with self.store.tx() as con:
            con.execute("UPDATE tasks SET paused=1 WHERE id=?",(self.tid,))
        self.assertFalse(actions())
        self.assertIsNone(self.store._claim_exact_return_review(a,'late reviewer',continuation=action))

    def test_technical_provider_error_is_not_a_decision(self):
        a=self.returned('a')
        self.store.scan_supervision([self.tid])
        job=self.store.claim_supervision('fixture host',[self.tid])
        self.store.finish_supervision(job['id'],job['claim_token'],'need_help','native call never ran',
            {'next_action':'fix executor','evidence':{'source':'supervisor_host'}})
        self.deliver([a])
        (_,reviews),=self.reconcile(turn='failed')
        self.assertEqual('review_unconsumed',reviews[0]['status'])


if __name__=='__main__':
    unittest.main()
