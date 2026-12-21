"""Generation-bound original continuation through the existing DSH owner."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from pathlib import Path
import sys
from threading import Barrier
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'runtime'))
sys.path.insert(0, str(ROOT / 'runtime' / 'tests'))
sys.path.insert(0, str(ROOT / 'dsh'))

import bridge
import provider_capacity
from recovery_dispatch import enqueue, status, validate_launch
from runtime import Store, TaskError
import test_dsh_recovery_dispatch as fixture


class RecoveryContinuationTests(unittest.TestCase):
    def setUp(self):
        fixture.DshRecoveryDispatchTests.setUp(self)
        self.root = self.root.resolve()
        self.cfg.update(workspace=str(self.root), _binding_file=str(self.binding.resolve()),
                        yoncode_permission_mode='ASK')
        self.binding.write_text(json.dumps(self.cfg), encoding='utf-8')

    unsafe = fixture.DshRecoveryDispatchTests.unsafe
    current = fixture.DshRecoveryDispatchTests.current
    request = fixture.DshRecoveryDispatchTests.request
    claim_request = fixture.DshRecoveryDispatchTests.claim_request
    fake_workspace = fixture.DshRecoveryDispatchTests.fake_workspace
    add_competitor = fixture.DshRecoveryDispatchTests.add_competitor

    def previous(self):
        return self.store.list_attempts(self.task_id)[0]['id']

    def proof(self, item):
        return {'item_id': item['id'], 'generation': 1, 'request_id': self.previous(),
                'source': 'isolated-fixture/current-binding.json',
                'summary': 'Prior effects reconciled against the same original before its remaining step',
                'expected': {'document': 'synthetic-17', 'saved': False},
                'observed': {'document': 'synthetic-17', 'saved': False}}

    def submit(self, item, purpose='verify', **overrides):
        args = {'cfg': self.cfg, 'purpose': purpose}
        if purpose == 'continue':
            args.update(expected_request_id=self.previous(), evidence=self.proof(item),
                        objective='Finish the remaining synthetic draft step on the original document',
                        criteria='Independently reopen that same draft and verify the requested value')
        args.update(overrides)
        return enqueue(self.store, self.task_id, item['id'], 1,
                       'Reconcile this original and preserve its evidence', **args)

    def change_policy(self, mode):
        self.cfg['yoncode_permission_mode'] = mode
        self.binding.write_text(json.dumps(self.cfg), encoding='utf-8')

    def routine_fixture(self):
        from sample_return_wake import deliver
        from routing import registry
        from types import SimpleNamespace
        from unittest.mock import Mock
        self.store.task_classify(self.task_id, project_tag="SAMPLE-Private")
        target = 'workspace:' + str(self.root)
        cursor = self.root/"watch.cursor"
        self.cfg.update(resident_terminal_recovery=True, project_tag="SAMPLE-Private",
                        sample_return_wake=dict(target_id=target, review_thread_id=str(uuid4()),
                                             cursor=str(cursor), review_policy={"transport":"ephemeral"}))
        self.binding.write_text(json.dumps(self.cfg), encoding='utf8')
        with self.store.tx() as con:
            registry(con)
            scope = dict(queue=self.task_id, workspace=str(self.root), project_tag="SAMPLE-Private")
            con.execute('INSERT OR REPLACE INTO dsh_provider_routes VALUES(?,?,?)',
                        (self.task_id,json.dumps(scope),time.time()))
        item = self.unsafe()
        gate = dict(target="synthetic-17", version="r7", ready=True, writes=0)
        action = "Perform just the approved isolated change"
        criterion = "Read the binding only\nL1.READONLY " + json.dumps(
            dict(when=gate, objective=action, criteria="Reopen the original"))
        self.submit(item, "continue", objective="Check preconditions only", criteria=criterion)
        claim = self.claim_request()
        self.stub.write_text(fixture.ACP.replace("        with open(marker",
            """        print(json.dumps({'method':'session/update','params':{'update':{
            'sessionUpdate':'tool_call','toolCallId':'call','title':'browser_run',
            'status':'completed','content':'observed'}}}),flush=True)
        with open(marker"""), encoding="utf8")
        execution = str(uuid4())
        result = dict(key=item["key"], outcome="observed", next="Never use this worker request",
                      evidence=dict(source=execution, summary="Readback", expected=gate, observed=gate))
        with self.fake_workspace(item, result=result):
            bridge.run_item(self.store, self.cfg, claim)
        self.assertNotIn(action, self.marker.read_text(encoding="utf8"))
        with self.store.read_snapshot() as con:
            seq = con.execute("SELECT max(seq) FROM events WHERE action='outcome_unknown'").fetchone()[0]
        cursor.write_text(str(seq-1), encoding="ascii")
        project = str(self.root).replace(':', '-').replace('\\', '-')
        folder = self.root/'.yoncode'/'projects'/project/'transcripts'
        folder.mkdir(parents=True)
        trace = folder/(self.new_provider+'.jsonl')
        def evidence(values):
            parts = [dict(type="tool_use",toolName="mcp__browser-ai__browser_run"),
                     dict(type="tool_result",isError=False,output=json.dumps(dict(data=dict(
                         state='succeeded',executionId=execution,result=values))))]
            trace.write_text("\n".join(json.dumps(dict(sessionId=self.new_provider,
                message=dict(content=[dict(p,toolUseId='call')]))) for p in parts),encoding="utf8")
        bg = SimpleNamespace(target=target, busy=lambda *_:False, submit=Mock(return_value={
            "ok":True, "stdout":f"Codex ephemeral fixture: thread {uuid4()}, turn {uuid4()}"}))
        def scan():
            with patch.object(Path,"home",return_value=self.root):
                return deliver(self.store.db,cursor,None,target,binding=self.binding,background=bg)
        evidence(gate)
        return item, seq, action, bg, scan, evidence

    def idle_case(self, *, observed=False):
        from sample_return_wake import deliver
        from routing import registry
        from types import SimpleNamespace
        from unittest.mock import Mock
        target = 'workspace:' + str(self.root)
        cursor = self.root/'idle.cursor'
        self.store.task_classify(self.task_id, project_tag="SAMPLE-Private")
        self.cfg.update(project_tag="SAMPLE-Private", resident_terminal_recovery=True,
                        idle_review_after_seq=0, sample_return_wake=dict(target_id=target,
                        review_thread_id=str(uuid4()), cursor=str(cursor), review_policy={"transport":"ephemeral"}))
        self.binding.write_text(json.dumps(self.cfg), encoding='utf8')
        item = self.unsafe()
        req = self.previous()
        with self.store.tx() as con:
            registry(con)
            scope = dict(queue=self.task_id, workspace=str(self.root), project_tag='SAMPLE-Private')
            con.execute('INSERT OR REPLACE INTO dsh_provider_routes VALUES(?,?,?)',
                        (self.task_id,json.dumps(scope),time.time()))
            returned = con.execute("SELECT at FROM events WHERE action='outcome_unknown'").fetchone()[0]
            cp = dict(generation=1,request_id=req,stop_reason='end_turn',returned=returned,
                      yoncode_session=self.old_provider,yoncode_first=dict(decision="standard_review"),
                      receipt=dict(format='toolkit.return.v1',assignment_id=item['id'],results=[
                          dict(key=item['key'],outcome='partial',reported_outcome='partial',
                               error='missing line',next='read captured line')]))
            self.original_trace = str(uuid4())
            trace = self.root/"original.jsonl"
            trace.write_text(json.dumps(dict(kind='tool_call_update',status='completed',toolCallId='read',result="sample is 1"))+"\n",
                             encoding='utf8')
            cp['attempt_traces'] = [dict(attempt=1,evidence_id=self.original_trace)]
            if observed:
                cp['yoncode_first']['decision'] = 'acceptance_review'
                cp['receipt']['results'] = [dict(key=item['key'],outcome='observed',evidence=self.business_evidence)]
            else:
                cp['receipt']['results'][0]['reported_evidence'] = self.business_evidence
            cp['reply'] = json.dumps(cp['receipt'])
            con.execute("UPDATE items SET checkpoint=? WHERE id=?", (json.dumps(cp),item['id']))
            con.execute("""INSERT INTO attempt_evidence(id,task_id,item_id,attempt,session_id,
                adapter,trace_status,tool_call_count,created,trace_path) VALUES(?,?,?,1,?,'yoncode','captured',3,?,?)""",
                (self.original_trace,self.task_id,item['id'],self.old_provider,time.time(),str(trace)))
            seq = con.execute("SELECT max(seq) FROM events WHERE action='outcome_unknown'").fetchone()[0]
        cursor.write_text(str(seq-1),encoding='ascii')
        bg = SimpleNamespace(target=target,busy=lambda *_:False,submit=Mock(return_value={
            "ok":True,"stdout":f"Codex ephemeral fixture: thread {uuid4()}, turn {uuid4()}"}))
        def scan():
            with patch.object(provider_capacity,'memory_mode',return_value=True), patch.object(
                    provider_capacity,'can_reserve',return_value=True):
                return deliver(self.store.db,cursor,None,target,binding=self.binding,background=bg)
        return item, bg, scan

    def verdict_case(self, action, *, fabricated=False, stale=False, unknown=False, mismatch=False):
        item, bg, scan = self.idle_case(observed=action=='verified')
        self.assertIn('idle_request',scan())
        claim = self.claim_request()
        verdict = dict(action=action, evidence_id=self.original_trace,tool_call_id='read',
                       quote='sample is 1',note='The captured sample was read',effects='unknown' if unknown else 'none')
        if action=='wait':
            other = self.store.add_item(self.task_id,'fixture-dependency','Required data')
            self.producer = self.store.claim(self.task_id,'fixture',item_key='fixture-dependency')
            verdict['dependency'] = dict(kind='data',item_id=other['id'],generation=1)
        result = dict(key=item['key'],decision=verdict,outcome='observed' if action=='verified' else 'partial',
                      evidence=self.business_evidence)
        if mismatch:
            result['evidence'] = dict(self.business_evidence, expected={'sample':2}, observed={'sample':2})
        if action!='verified':
            result.update(error='one outstanding sample',next='Compare the second sample against the baseline')
        fixture_script = self.stub.read_text(encoding='utf8')
        self.stub.write_text(fixture_script.replace("        print(json.dumps({'method':'session/update'",
            """        print(json.dumps({'method':'session/update','params':{'update':{
            'sessionUpdate':'tool_call','toolCallId':'inspect','status':'completed','result':'sample is 1'}}}),flush=True)
        print(json.dumps({'method':'session/update'"""),encoding='utf8')
        with self.fake_workspace(item,result=result):
            bridge.run_item(self.store,self.cfg,claim)
        project = str(self.root).replace(':','-').replace('\\','-')
        folder = self.root/'.yoncode'/'projects'/project/'transcripts'
        folder.mkdir(parents=True)
        proof = dict(item_id=item['id'],attempts=[dict(id=self.original_trace,attempt=1,events=[
            dict(status='completed', toolCallId='read', result='sample is 2' if fabricated else 'sample is 1')])])
        parts = [dict(type='tool_use',toolName='mcp__yonclaw_tasks__toolkit'),
                 dict(type='tool_result',isError=False,output=json.dumps(proof))]
        (folder/(self.new_provider+'.jsonl')).write_text(json.dumps(dict(sessionId=self.new_provider,
            message=dict(content=[dict(p,toolUseId='inspect') for p in parts]))),encoding='utf8')
        if stale:
            self.store.pause_task(self.task_id)
        with patch.object(Path,'home',return_value=self.root):
            response = scan()
        return item,bg,response,scan

    def test_verdict_verified_closes_original_without_astra(self):
        item,bg,res,scan = self.verdict_case('verified')
        self.assertIn('yoncode_decision',res)
        self.assertEqual(self.current(item)['state'],'completed')
        self.assertFalse(scan()['delivered'])
        bg.submit.assert_not_called()

    def test_verdict_continue_queues_and_claims_original_with_note(self):
        item,bg,res,scan = self.verdict_case('continue')
        self.assertIn('yoncode_decision',res)
        request = status(self.store,item['id'])
        self.assertEqual((request['purpose'],request['expected_attempt']),('continue',2))
        self.assertIn('second sample',request['objective'])
        self.assertEqual(self.claim_request()['attempt'],3)
        bg.submit.assert_not_called()

    def test_verdict_wait_requires_real_dependency(self):
        item,bg,res,scan = self.verdict_case('wait')
        self.assertIn('yoncode_decision',res)
        self.assertEqual(self.current(item)['state'],'waiting')
        self.assertTrue(self.store.get_task(self.task_id)['waits'][0]['wait_for'].startswith('yoncode-followup:'))
        self.assertFalse(scan()['delivered'])
        self.store.complete(self.producer['id'],self.producer['claim_token'],self.business_evidence)
        self.assertEqual(scan().get('yoncode_resumed'), [item['id']])
        self.assertEqual(self.current(item)['state'],'pending')
        self.assertFalse(scan()['delivered'])
        bg.submit.assert_not_called()

    def test_verdict_rejects_unsupported_quote(self):
        item,bg,res,scan = self.verdict_case('verified',fabricated=True)
        self.assertTrue(res['delivered'])
        self.assertEqual(self.current(item)['state'],'needs_verification')

    def test_verdict_rejects_matching_but_substituted_values(self):
        item,bg,res,scan = self.verdict_case('verified',mismatch=True)
        self.assertTrue(res['delivered'])
        self.assertEqual(self.current(item)['state'],'needs_verification')

    def test_verdict_preserves_pause(self):
        item,bg,res,scan = self.verdict_case('verified',stale=True)
        self.assertNotIn('yoncode_decision',res)
        self.assertEqual(self.current(item)['state'],'needs_verification')

    def test_verdict_unknown_never_queues_business(self):
        item,bg,res,scan = self.verdict_case('continue',unknown=True)
        self.assertTrue(res['delivered'])
        self.assertEqual(status(self.store,item['id'])['expected_attempt'],1)
        self.assertEqual(self.current(item)['state'],'needs_verification')

    def test_idle_verifier_once_on_original(self):
        item, bg, scan = self.idle_case()
        self.assertIn('idle_request', scan())
        self.assertEqual(self.request(item)['purpose'], 'verify')
        self.assertFalse(scan()['delivered'])
        bg.submit.assert_not_called()
        self.assertEqual(self.claim_request()['attempt'], 2)

    def test_idle_review_yields_to_business(self):
        item, bg, scan = self.idle_case()
        self.store.add_item(self.task_id,'urgent','Urgent business original')
        self.assertTrue(scan()['delivered'])
        self.assertIsNone(status(self.store,item['id']))

    def test_idle_review_rechecks_priority_when_business_arrives_during_inspection(self):
        item, bg, scan = self.idle_case()
        review = Store._review_execution
        def incoming(store, attempt, purpose):
            result = review(store, attempt, purpose)
            self.store.add_item(self.task_id, 'new', 'New business')
            return result
        with patch.object(Store,'_review_execution',incoming):
            self.assertTrue(scan()['delivered'])
        self.assertIsNone(status(self.store,item['id']))

    def test_idle_review_releases_next_on_claim_not_completion(self):
        import idle_review
        item, bg, scan = self.idle_case()
        self.assertIn('idle_request',scan())
        with patch.object(provider_capacity,'memory_mode',return_value=True), patch.object(
                provider_capacity,'can_reserve',return_value=True):
            with self.store.read_snapshot() as con:
                self.assertFalse(idle_review.available(self.store, con, self.cfg))
            self.assertEqual(self.claim_request()['attempt'],2)
            with self.store.read_snapshot() as con:
                self.assertTrue(idle_review.available(self.store, con, self.cfg))

    def screen_order_case(self, route="continue", effects="none"):
        import yoncode_screen as ys
        from types import SimpleNamespace
        item,bg,_ = self.idle_case()
        self.cfg.update(yoncode_screen=True,idle_review_queues=[self.task_id])
        self.binding.write_text(json.dumps(self.cfg),encoding='utf8')
        with self.store.tx() as con:
            con.execute("""UPDATE items SET checkpoint=json_set(checkpoint,
                '$.receipt.results[0].reported_evidence.summary','sample is 1') WHERE id=?""",(item['id'],))
        with self.store.read_snapshot() as con:
            batch = list(ys.snapshot(con,str(self.root)))
        response = dict(n=1,route=route,effects=effects,quote="sample is 1",
                        finding="Observed the first sample",next="Compare the second sample with the original")
        answers = ys.parse(json.dumps([response]),[batch[0][1]])
        self.assertEqual(1,ys.save(self.store,str(self.root),batch,answers,"screen-session"))
        with self.store.read_snapshot() as con:
            src,_,history = next(ys.snapshot(con,str(self.root),include_reviewed=True))
        key = (item["id"],1,src["request"])
        screen = SimpleNamespace(store=self.store,notes={key:history[-1][1]},awaiting=lambda k:False)
        return item,bg,screen,history[-1][1]

    def flow_rows(self):
        from supervisor_flow import originals
        with self.store.read_snapshot() as con:
            return {r["id"]:r for r in originals(con,self.cfg)}

    def test_flow_recovers_idle_supervision_without_changing_business_attempt(self):
        from original_flow import Flow
        from types import SimpleNamespace
        item,bg,screen,data = self.screen_order_case()
        with self.store.tx() as con:
            self.store._supervision_enqueue_locked(con, self.store.row(con,"tasks",self.task_id),
                self.store.row(con,"items",item["id"]),[dict(code="old_queue")],"codex")
            con.execute("UPDATE items SET checkpoint=json_set(checkpoint,'$.generation',0)")
            # A terminal provider with a mismatched checkpoint cannot authorize a new write.
        pool = SimpleNamespace(store=self.store,binding=self.binding,workspace=str(self.root),
                               launcher=self.cfg["launcher"])
        from threading import Lock
        from hud_wake import WakeJournal
        bg.lock, bg.jobs = Lock(), {}
        bg.journal = WakeJournal(self.root/"isolated-wake-journal.sqlite3")
        pool.gate = SimpleNamespace(paused=False,retry=0,clock=time.monotonic)
        flow = Flow(pool,bg)
        with patch.object(provider_capacity,"memory_mode",return_value=True), patch.object(
                provider_capacity,"can_reserve",return_value=False):
            self.assertTrue(flow.scan(self.cfg))
            before = self.flow_rows()[item["id"]]
            self.assertEqual([],before["jobs"])
            self.assertEqual("verify",before["order"]["route"])
            self.assertTrue(flow.scan(self.cfg))
            self.assertEqual(before["order"],self.flow_rows()[item["id"]]["order"])
        self.assertIsNone(status(self.store,item["id"]))
        self.assertEqual(1,self.current(item)["attempt"])

    def test_flow_human_question_survives_restart_and_answer_resumes_only_supervision(self):
        from original_flow import human_decision,decide
        item,bg,screen,data = self.screen_order_case()
        row = self.flow_rows()[item["id"]]
        row["order"] = dict(seq=22)
        details = dict(problem="Which variant?",evidence="two eligible choices",
                       attempted_checks=[dict(check="options",result="both available")],
                       why_agent_cannot_resolve="requires business choice",human_action="Select one",
                       recommendation="Use A",options=["A","B"],impact="One item",resume_plan="Read back")
        human_decision(self.store,self.cfg,row,dict(details=details),dict(tool="tool"))
        job = self.flow_rows()[item["id"]]["jobs"][0]
        self.assertEqual("needs_human",job["state"])
        self.store.answer_supervision(job["id"],"Use A")
        rows = self.flow_rows()
        self.assertEqual("review",decide(rows[item["id"]],rows,time.time())["route"])
        self.assertIsNone(status(self.store,item["id"]))

    def test_independent_readback_binds_original_trace_and_rejects_file_search(self):
        from original_flow import tool_facts,readback_update,decide
        item,bg,screen,data = self.screen_order_case()
        rows = self.flow_rows()
        row = rows[item["id"]]
        self.assertIn("sample is 1",tool_facts(self.store,row)[0]["observation"])
        with self.assertRaises(TaskError):
            readback_update(dict(sessionUpdate="tool_call",title="Grep",toolCallId="bad"))
        readback_update(dict(sessionUpdate="tool_call",title="mcp",toolCallId="ok"))
        row["order"] = dict(phase="queued",route="astra",result=dict(session="prior"))
        self.assertEqual("verify",decide(row,rows,time.time())["route"])
        row["order"]["result"]["mode"]="ASK"
        row["order"].update(failures=2,due=123)
        converted = decide(row,rows,time.time())
        self.assertEqual(("review",2,123),tuple(converted[k] for k in ("route","failures","due")))
        row["order"].update(phase="active",wake="existing")
        self.assertIsNone(decide(row,rows,time.time()))

    def test_yoncode_review_requires_matching_native_query_and_ledger_change(self):
        from original_flow import answer_order
        from readback_evidence import review_turn
        item,_,_,_ = self.screen_order_case()
        rows = self.flow_rows()
        row = rows[item["id"]]
        row["order"] = dict(route="verify",seq=1,next="Inspect")
        answer = dict(route="continue",finding="Partial",next="Compare")
        order = answer_order(row,rows,answer,dict(tool="query"),0)
        self.assertEqual("review",order["route"])
        row["order"] = dict(order,seq=2)
        call = dict(server_name="yonclaw_tasks",tool_name="task_call",
                    arguments=dict(action="get_attempt_evidence",arguments=dict(item_id=row["id"],attempt=1)))
        output = dict(item_id=row["id"],attempt_filter=1)
        raw = json.dumps(dict(answer,order=2,route="applied"))
        with patch("readback_evidence.native_turn",return_value=(raw,[("query",call,output)])):
            result,proof = review_turn("workspace","session",row)
            self.assertEqual("query",proof["tool"])
            self.assertEqual(1,answer_order(row,rows,result,proof,0)["failures"])
            output["attempt_filter"] = 0
            self.assertFalse(review_turn("workspace","session",row)[0])

    def test_flow_reconciles_a_receipt_once_without_replacing_current_order(self):
        from original_flow import persist,queued,packet,reconcile_readbacks
        item,_,_,_ = self.screen_order_case()
        ident = item["id"]
        rows = self.flow_rows()
        proof = dict(session="old",mode="ASK",error="No matching tool quote")
        persist(self.store,self.cfg,rows[ident],queued(rows[ident],"astra","Check",result=proof))
        order = rows[ident]["order"]
        answer = dict(finding="unknown",next="Review")
        parsed = dict(tool="native",source="inspect_attempt",fields=dict(known=False,certainty="unknown"))
        with patch("original_flow.readback",return_value=(answer,parsed)) as lookup:
            for _ in range(2):
                reconcile_readbacks(self.store,self.cfg,self.flow_rows(),{ident})
            lookup.assert_called_once()
        result = self.flow_rows()[ident]
        self.assertEqual(order["seq"],result["order"]["seq"])
        self.assertEqual("native",json.loads(packet(result))["previous"]["tool"])
        self.assertIsNone(status(self.store,ident))

    def test_flow_guarded_business_and_replay_fence(self):
        from original_flow import decide, persist
        from screen_dispatch import dispatch
        item,bg,screen,data = self.screen_order_case()
        rows = self.flow_rows()
        row = rows[item["id"]]
        order = decide(row,rows,time.time())
        self.assertEqual("continue",order["route"])
        stale = dict(row)
        self.assertTrue(persist(self.store,self.cfg,row,order))
        self.assertFalse(persist(self.store,self.cfg,stale,order))
        self.assertTrue(dispatch(self.store,self.binding,self.cfg,bg.target,data,continuation_only=True))
        self.assertEqual("continue",status(self.store,item["id"])["purpose"])

    def test_flow_archive_diagnostics_once_at_root_even_when_nested(self):
        from original_flow import attach_diagnostics
        from sample_original import history
        item,_,_,_ = self.screen_order_case(route="verify")
        before = self.current(item)
        self.store.task_classify(self.task_id,project_tag="Legacy")
        def spawn(ident):
            return self.store.spawn_followup(ident,title="Old diagnostic",hypothesis="Inspect a prior value",
                evidence_needed="Actual value",brief="Read only")["item"]
        child = spawn(item["id"])
        leaf = spawn(child["id"])
        with self.store.tx() as con:
            self.store._supervision_enqueue_locked(con,self.store.row(con,"tasks",self.task_id),
                self.store.row(con,"items",child["id"]),[dict(code="prior")],"codex")
        self.store.task_classify(self.task_id,project_tag="SAMPLE-Private")
        def attach(excluded=(),active=()):
            return attach_diagnostics(self.store,self.cfg,self.flow_rows(),set(excluded),set(active))
        self.assertEqual([],attach(excluded=[item["id"]]))
        self.assertEqual([],attach(active=[item["id"]]))
        self.assertEqual(2,len(attach()))
        self.assertEqual([],attach())
        with self.store.read_snapshot() as con:
            records = history(con,self.task_id,item["id"])
            self.assertEqual({leaf["id"],child["id"]},{r["followup_item_id"] for r in records})
            self.assertEqual([1,2],sorted(len(r["path"]) for r in records))
            self.assertFalse(con.execute("SELECT 1 FROM supervisor_handoffs WHERE state='queued'").fetchone())
        self.assertEqual(before["checkpoint"],self.current(item)["checkpoint"])
        self.assertEqual(1,self.store.get_task(self.task_id)["total"])
        self.assertEqual(0,self.store.state()["provider_ready"])
        for old in (child,leaf):
            view = self.store.get_supervision(old["id"])
            self.assertFalse(view["independent"])
            self.assertEqual(item["id"],view["original_item_id"])
            self.assertIsNone(self.store.claim(self.task_id,"legacy",item_key=old["key"]))
            self.assertFalse(self.store.get_provider_admission(old["id"])["ready"])
        with self.assertRaisesRegex(TaskError,"one business original"):
            spawn(item["id"])
        with self.assertRaisesRegex(TaskError,"one business original"):
            self.store.add_item(self.task_id,"copy","Copy",payload={"parent_item_id":item["id"]})

    def test_flow_dormant_child_does_not_own_original_readback(self):
        from review_gaps import followup_hold
        item,_,_,_ = self.screen_order_case(route="verify")
        self.store.task_classify(self.task_id,project_tag="Legacy")
        child = self.store.spawn_followup(item["id"],title="Old check",hypothesis="Check separate input",
                                          evidence_needed="Status",brief="Read the original")["item"]
        with self.store.read_snapshot() as con:
            self.assertFalse(followup_hold(con,item["id"],read_only=True))
            self.assertTrue(followup_hold(con,item["id"],read_only=False))
        self.store.claim(self.task_id,"active",item_key=child["key"])
        self.store.task_classify(self.task_id,project_tag="SAMPLE-Private")
        with self.store.read_snapshot() as con:
            self.assertTrue(followup_hold(con,item["id"],read_only=True))
        self.assertEqual(child["id"],self.flow_rows()[item["id"]]["active_child"])

    def test_flow_children_return_only_to_current_parent(self):
        from original_flow import decide
        item,bg,screen,data = self.screen_order_case(route="verify")
        self.store.task_classify(self.task_id,project_tag="Legacy")
        child = self.store.add_item(self.task_id,"child","child",payload={
            "parent_item_id":item["id"],"parent_attempt":1,"non_delivery_followup":True})
        self.store.task_classify(self.task_id,project_tag="SAMPLE-Private")
        with self.store.tx() as con:
            src = dict(id=child["id"],task_id=self.task_id,attempt=0,request=None,trace=None,witness=None)
            self.store.event(con,self.task_id,child["id"],"yoncode_screened",
                             dict(source=src,route="continue",finding="Two lines",next="Compare their references"))
        rows = self.flow_rows()
        self.assertNotIn(child["id"],rows)
        order = decide(rows[item["id"]],rows,time.time())
        self.assertEqual("verify",order["route"])
        self.assertEqual(child["id"],order["diagnostics"][0]["item_id"])
        with self.store.tx() as con:
            con.execute("UPDATE items SET attempt=2 WHERE id=?",(item["id"],))
        self.assertFalse(self.flow_rows()[item["id"]]["leads"])

    def test_flow_wakes_only_real_dependencies_and_escalates_missing_proof(self):
        from original_flow import decide,answer_order
        item,bg,screen,data = self.screen_order_case(route="wait")
        other = self.store.add_item(self.task_id,"producer","Producer")
        rows = self.flow_rows()
        row = rows[item["id"]]
        self.assertEqual("verify",decide(row,rows,time.time())["route"])
        row["exhausted"] = True
        order = decide(row,rows,time.time())
        self.assertEqual("technical_limit",order["escalation"])
        row["order"] = dict(order,seq=100)
        self.assertEqual("review",answer_order(row,rows,{}, {},0)["route"])
        dep = dict(kind="configuration",item_id=other["id"],generation=1)
        rows[other["id"]]["attempt"] = 1
        result = dict(route="wait",finding="Configuration not ready",next="Reopen",dependency=dep)
        row["order"] = dict(answer_order(row,rows,result,dict(tool="read"),0),seq=101)
        self.assertEqual("wait",row["order"]["phase"])
        self.assertIsNone(decide(row,rows,time.time()))
        rows[other["id"]]["state"] = "completed"
        self.assertEqual(101,decide(row,rows,time.time())["woke"])

    def test_screen_order_direct_continue_without_astra(self):
        from sample_return_wake import deliver
        item,bg,screen,data = self.screen_order_case()
        result = deliver(self.store.db,self.root/'idle.cursor',None,bg.target,
                         binding=self.binding,background=bg,screen=screen)
        self.assertIn("screen_request",result)
        bg.submit.assert_not_called()
        request = status(self.store,item["id"])
        self.assertEqual("continue",request["purpose"])
        self.assertEqual(result["screen_request"],request["id"])
        with self.store.read_snapshot() as con:
            row = con.execute("SELECT data FROM events WHERE action='receipt_disposition_recorded'").fetchone()
            self.assertEqual(data["seq"],json.loads(row[0])["screen_seq"])
        self.assertEqual(2,self.claim_request()["attempt"])

    def test_screen_order_unknown_effects_only_verify_once(self):
        from screen_dispatch import backlog
        item,bg,screen,data = self.screen_order_case(effects="unknown")
        def tick():
            return backlog(self.store,self.binding,self.cfg,bg,screen.notes,data["seq"])
        self.assertTrue(tick())
        self.assertFalse(tick())
        self.assertEqual("verify",status(self.store,item["id"])["purpose"])
        bg.submit.assert_not_called()

    def test_screen_order_stale_plan_or_forged_note_never_queued(self):
        from screen_dispatch import dispatch
        item,bg,screen,data = self.screen_order_case(route="verify")
        self.assertIsNone(dispatch(self.store,self.binding,self.cfg,bg.target,dict(data,route="continue")))
        with self.store.tx() as con:
            self.store.event(con,self.task_id,item["id"],"checkpoint",{})
        self.assertIsNone(dispatch(self.store,self.binding,self.cfg,bg.target,data))
        self.assertIsNone(status(self.store,item["id"]))

    def test_screen_is_evidence_only_even_at_retry_limit_and_high_generation(self):
        import yoncode_screen as ys
        item, bg, scan = self.idle_case()
        with self.store.tx() as con:
            con.execute("UPDATE items SET attempt=21 WHERE id=?", (item["id"],))
            con.execute("INSERT OR REPLACE INTO item_recovery(item_id,max_retries) VALUES(?,0)", (item["id"],))
        def pending():
            with self.store.read_snapshot() as con:
                return list(ys.snapshot(con,str(self.root)))
        batch = pending()
        self.assertEqual(21,batch[0][0]["attempt"])
        answer = dict(n=1,route="verify",quote=batch[0][1]["title"],finding="needs proof",next="read field")
        self.assertFalse(ys.parse(json.dumps([dict(answer,quote="other item quote")]),[batch[0][1]]))
        reply = ys.parse(json.dumps([answer]),[batch[0][1]])
        self.assertEqual(1,ys.save(self.store,str(self.root),batch,reply,"session"))
        self.assertFalse(pending())
        self.assertEqual(0,ys.save(self.store,str(self.root),batch,reply,"duplicate"))
        self.assertEqual("needs_verification",self.current(item)["state"])
        self.assertIsNone(status(self.store,item["id"]))
        with self.store.tx() as con:
            self.store.event(con,self.task_id,item["id"],"attempt_evidence_recorded",{})
        self.assertEqual(1,len(pending()))
        self.assertEqual(0,ys.save(self.store,str(self.root),batch,reply,"late"))

    def test_screen_rejects_third_unverified_answer_and_stops_retrying(self):
        import yoncode_screen as ys
        item, bg, scan = self.idle_case()
        for n in range(3):
            with self.store.read_snapshot() as con:
                batch = list(ys.snapshot(con,str(self.root)))
            self.assertEqual(1,len(batch))
            ys.save(self.store,str(self.root),batch,{},str(n))
        with self.store.read_snapshot() as con:
            self.assertFalse(list(ys.snapshot(con,str(self.root))))
            last = con.execute("SELECT data FROM events WHERE action=? ORDER BY seq DESC LIMIT 1",
                               (ys.FAILED,)).fetchone()
        self.assertEqual('escalate',json.loads(last[0])['route'])
        from hud_wake import WakeJournal
        journal = WakeJournal(self.root/'screen-journal.db')
        with self.store.read_snapshot() as con:
            _,_,prior = next(ys.snapshot(con,str(self.root),include_reviewed=True))
        note = prior[-1][1]
        for _ in range(2):
            ys.escalate_one(self.store,{item['id']:note},journal,bg,self.cfg['sample_return_wake'],note['seq'])
        bg.submit.assert_called_once()

    def interruption_case(self):
        import review_gaps
        item, bg, _ = self.idle_case()
        self.cfg['idle_review_queues'] = [self.task_id]
        self.binding.write_text(json.dumps(self.cfg), encoding='utf8')
        with self.store.tx() as con:
            con.execute("""UPDATE items SET checkpoint=json_remove(checkpoint,
                '$.returned','$.receipt','$.reply') WHERE id=?""", (item['id'],))
            self.store.event(con, self.task_id, item['id'], 'lease_expired', {})
        def run():
            with patch('provider_capacity.memory_mode',return_value=True), patch(
                    'provider_capacity.can_reserve',return_value=True):
                return review_gaps.reconcile(self.store.db,self.binding,self.cfg,bg)
        return item, bg, run

    def test_interruption_rechecks_actual_exit_and_queues_once_after_restart(self):
        item, bg, run = self.interruption_case()
        artifact = self.old_artifact.read_text(encoding='utf8')
        self.old_artifact.write_text(json.dumps(dict(json.loads(artifact),status='running')),encoding='utf8')
        self.assertIsNone(run()[0])
        self.old_artifact.write_text(artifact,encoding='utf8')
        bg.busy = lambda *_: True
        self.assertIsNone(run()[0])
        bg.busy = lambda *_: False
        request, reason = run()
        self.assertIsNotNone(request,reason)
        self.assertEqual('verify',status(self.store,item['id'])['purpose'])
        self.assertIsNone(run()[0])
        self.assertEqual(2,self.claim_request()['attempt'])
        bg.submit.assert_not_called()

    def test_interruption_skips_signed_or_paused_original(self):
        item, bg, run = self.interruption_case()
        with self.store.tx() as con:
            con.execute("UPDATE tasks SET paused=1")
        self.assertIsNone(run()[0])
        with self.store.tx() as con:
            con.execute("UPDATE tasks SET paused=0")
            self.store.event(con,self.task_id,item['id'],'supervision_decided',{})
        self.assertIsNone(run()[0])

    def test_missed_receipt_ineligible_for_idle_returns_to_supervisor_once(self):
        from sample_return_wake import deliver
        from review_gaps import reconcile
        item, bg, _ = self.idle_case()
        self.cfg['idle_review_queues'] = [self.task_id]
        self.binding.write_text(json.dumps(self.cfg), encoding='utf8')
        cursor = self.root/'idle.cursor'
        with self.store.tx() as con:
            con.execute("UPDATE attempt_evidence SET error_count=1")
            end = con.execute('SELECT max(seq) FROM events').fetchone()[0]
        cursor.write_text(str(end), encoding='ascii')
        outstanding = set()
        reconcile(self.store.db,self.binding,self.cfg,bg,outstanding=outstanding)
        self.assertTrue(outstanding)
        def tick():
            return deliver(self.store.db,cursor,None,bg.target,binding=self.binding,
                           background=bg,outstanding=outstanding)
        self.assertTrue(tick()['delivered'])
        self.assertFalse(tick()['delivered'])
        bg.submit.assert_called_once()
        self.assertIsNone(status(self.store,item['id']))

    def test_idle_refills_behind_cursor_once_without_new_return(self):
        item, bg, scan = self.idle_case()
        cursor = self.root/'idle.cursor'
        with self.store.read_snapshot() as con:
            end = con.execute('SELECT max(seq) FROM events').fetchone()[0]
        cursor.write_text(str(end), encoding='ascii')
        bg.busy = lambda *_: True
        self.assertNotIn('idle_request', scan())
        bg.busy = lambda *_: False
        result = scan()
        self.assertIn('idle_request', result)
        self.assertEqual(end, result['through'])
        self.assertTrue(scan()['idle_wait'])
        self.assertEqual(result['idle_request'], status(self.store,item['id'])['id'])
        bg.submit.assert_not_called()

    def test_idle_backlog_requires_explicit_queue_and_spare_capacity(self):
        import provider_capacity
        item, bg, scan = self.idle_case()
        cursor = self.root/'idle.cursor'
        with self.store.tx() as con:
            con.execute("UPDATE items SET checkpoint=json_remove(checkpoint,'$.yoncode_first') WHERE id=?",
                        (item['id'],))
            end = con.execute('SELECT max(seq) FROM events').fetchone()[0]
        cursor.write_text(str(end), encoding='ascii')
        self.cfg.update(idle_review_after_seq=end, idle_review_queues=[str(uuid4())])
        self.binding.write_text(json.dumps(self.cfg), encoding='utf8')
        self.assertNotIn('idle_request',scan())
        self.cfg['idle_review_queues'] = [self.task_id]
        self.binding.write_text(json.dumps(self.cfg), encoding='utf8')
        with patch.object(provider_capacity, 'can_reserve', return_value=False):
            from sample_return_wake import deliver
            self.assertNotIn('idle_request',deliver(self.store.db,cursor,None,bg.target,
                             binding=self.binding,background=bg))
        self.assertIn('idle_request',scan())
        bg.submit.assert_not_called()

    def test_idle_does_not_consume_historical_items(self):
        item, bg, scan = self.idle_case()
        self.cfg['idle_review_after_seq'] = int((self.root/'idle.cursor').read_text())
        self.binding.write_text(json.dumps(self.cfg),encoding='utf8')
        self.assertTrue(scan()['delivered'])
        self.assertIsNone(status(self.store,item['id']))

    def test_idle_does_not_intercept_escalation(self):
        item, bg, scan = self.idle_case()
        with self.store.tx() as con:
            con.execute("""UPDATE items SET checkpoint=json_set(checkpoint,
                '$.yoncode_first.decision','stalled') WHERE id=?""",(item['id'],))
        self.assertTrue(scan()['delivered'])
        self.assertIsNone(status(self.store,item['id']))

    def test_routine_readback_dispatches_the_authorized_step_once_without_review(self):
        item, seq, action, bg, scan, _ = self.routine_fixture()
        response = scan()
        self.assertIn('routine_request', response)
        self.assertEqual(seq, response["through"])
        self.assertFalse(scan()["delivered"])
        bg.submit.assert_not_called()
        request = status(self.store, item["id"])
        self.assertEqual((action,"Reopen the original",2,"queued"),
                         (request["objective"], request["criteria"], request["expected_attempt"], request["state"]))
        self.assertEqual(3, self.claim_request()["attempt"])
        self.assertEqual(1, len(self.store.get_task(self.task_id)["items"]))

    def test_mismatched_native_version_goes_to_astra_even_if_worker_claims_success(self):
        item, _, _, bg, scan, evidence = self.routine_fixture()
        evidence(dict(target="synthetic-17", version="r8", ready=True, writes=0))
        self.assertTrue(scan()["delivered"])
        bg.submit.assert_called_once()
        self.assertEqual(1, status(self.store, item["id"])["expected_attempt"])

    def test_new_plan_note_before_queue_commit_forces_fresh_review(self):
        import routine_continuation
        item, _, _, bg, scan, _ = self.routine_fixture()
        plan = self.store.create_task("Corrections","New evidence")["id"]
        previous = routine_continuation.native_match
        def changed(*args):
            matched = previous(*args)
            with self.store.tx() as con:
                con.execute("INSERT INTO dsh_item_plans VALUES(?,?)", (item["id"],plan))
            self.store.ingest_event(plan,"correction","handoff",{"note":"changed target"})
            return matched
        with patch.object(routine_continuation,"native_match",side_effect=changed) as check:
            self.assertTrue(scan()["delivered"])
            check.assert_called_once()
        bg.submit.assert_called_once()
        self.assertEqual(1, status(self.store,item["id"])["expected_attempt"])

    def test_routine_has_no_authority_from_prose_failure_or_chained_actions(self):
        from routine_continuation import instruction, observed
        gate = dict(target="one", version="1", ready=True, writes=0)
        contract = dict(when=gate, objective="Implement", criteria="Check")
        prefix = "Read only\nL1.READONLY "
        self.assertIsNone(instruction(json.dumps(contract)))
        self.assertIsNone(instruction(prefix+json.dumps(dict(contract,criteria=prefix))))
        self.assertIsNone(instruction(prefix+json.dumps(dict(contract,when=dict(gate,writes=False)))))
        original = dict(item_id="i",generation=2,request_id="a")
        result = dict(key="work",outcome="observed",evidence=dict(expected=gate,observed=gate,
                                                                 source="src",summary="checked"))
        cp = dict(generation=2,request_id="a",stop_reason="end_turn",returned=1,
                  receipt=dict(format="toolkit.return.v1",assignment_id="i",results=[result]))
        for bad in (dict(generation=1),dict(error="unknown"),dict(progress_observation={"repeat_episodes":1})):
            self.assertIsNone(observed({**cp,**bad},original,"work",contract))
        for bad in (dict(outcome="partial"),dict(key="other"),dict(writesPerformed=True),
                    dict(handoff=dict(blockers=["need approval"]))):
            cp["receipt"]["results"] = [{**result,**bad}]
            self.assertIsNone(observed(cp,original,"work",contract))

    def test_verification_and_continuation_use_existing_policy_and_real_fresh_child(self):
        for purpose in ('verify', 'continue'):
            with self.subTest(purpose=purpose):
                if purpose == 'continue':
                    self.setUp()
                item = self.unsafe()
                competitor = self.add_competitor()
                before = self.current(item)
                queued = self.submit(item, purpose)
                self.assertEqual(('queued', purpose, 'ASK'),
                                 (queued['state'], queued['purpose'], queued['permission_mode']))
                claim = self.claim_request()
                self.assertEqual(item['id'], claim['id'])
                self.assertEqual(2, claim['attempt'])
                self.assertEqual(before['checkpoint'], claim['checkpoint'])
                self.assertEqual(before['checkpoint'], json.loads(self.request(item)['reviewed_checkpoint']))
                self.assertEqual(hashlib.sha256(self.request(item)['reviewed_checkpoint'].encode('utf-8')).hexdigest(),
                                 claim['_dsh_recovery_request']['reviewed_checkpoint_sha256'])
                self.assertNotIn('reviewed_checkpoint', claim['_dsh_recovery_request'])
                self.assertEqual(before['evidence'], claim['evidence'])
                self.assertIsNone(self.store.claim(competitor, 'duplicate writer'))
                validate_launch(self.store, self.cfg, claim)
                with self.fake_workspace(item) as calls:
                    bridge.run_item(self.store, self.cfg, claim)
                self.assertEqual([(self.root, None, 'ASK')], calls)
                self.assertEqual('needs_verification', self.current(item)['state'])
                self.assertEqual(before['evidence'], self.current(item)['evidence'])
                current_attempt = self.store.list_attempts(self.task_id)[0]
                inspection = self.store.inspect_attempt(current_attempt['id'])
                self.assertTrue(inspection['execution_terminal'])
                self.assertEqual((item['id'], 2, self.new_provider),
                                 (inspection['run']['item_id'], inspection['run']['generation'],
                                  inspection['run']['provider_session_id']))
                self.assertGreater(inspection['run']['process_id'], 0)
                self.assertIsNone(self.store.claim(competitor, 'still awaiting business review'))

    def test_continuation_requires_matching_review_not_just_process_exit(self):
        item = self.unsafe()
        for field, value in [('item_id', 'other-original'), ('generation', 0),
                             ('generation', True), ('request_id', 'other-request'),
                             ('observed', {'saved': 'unknown'})]:
            with self.subTest(field=field, value=value):
                proof = self.proof(item)
                proof[field] = value
                before = self.current(item)
                with self.assertRaises(TaskError):
                    self.submit(item, 'continue', evidence=proof)
                self.assertEqual(before, self.current(item))
                self.assertIsNone(status(self.store, item['id']))
        with self.assertRaises(TaskError):
            self.submit(item, 'continue', evidence=None)
        with self.assertRaisesRegex(TaskError, 'expected_request_id'):
            self.submit(item, 'continue', expected_request_id=None)
        with self.assertRaises(TaskError):
            self.submit(item, 'continue', objective='')
        self.add_competitor()

    def test_duplicate_request_is_idempotent_and_changed_intent_cannot_upgrade_it(self):
        item = self.unsafe()
        first = self.submit(item)
        self.assertEqual(first, self.submit(item))
        for change in ({'purpose': 'continue'}, {'objective': 'Different operation'}):
            with self.assertRaisesRegex(TaskError, 'different recovery request'):
                self.submit(item, **change)
        self.assertEqual(1, self.current(item)['attempt'])
        claim = self.claim_request()
        self.assertEqual(status(self.store, item['id']), self.submit(item))
        self.assertIsNone(self.claim_request())
        self.assertEqual(2, claim['attempt'])

    def test_legacy_record_retains_plan_and_cannot_be_silently_upgraded(self):
        item = self.unsafe()
        legacy = enqueue(self.store, self.task_id, item['id'], 1, 'Legacy request')
        self.assertEqual(('legacy_plan', 'PLAN'), (legacy['purpose'], legacy['permission_mode']))
        self.change_policy('BYPASS_PERMISSIONS')
        with self.assertRaisesRegex(TaskError, 'different recovery request'):
            self.submit(item)
        claim = self.claim_request()
        self.assertEqual('PLAN', validate_launch(self.store, self.cfg, claim)['mode'])
        self.assertEqual(2, claim['attempt'])

    def test_stale_revision_checkpoint_route_or_policy_rejects_before_claim(self):
        for change in ('revision', 'checkpoint', 'route', 'policy'):
            with self.subTest(change=change):
                if change != 'revision':
                    self.setUp()
                item = self.unsafe()
                self.submit(item, 'continue')
                if change == 'revision':
                    with self.store.tx() as con:
                        con.execute('UPDATE task_versions SET plan_revision=plan_revision+1 WHERE task_id=?',
                                    (self.task_id,))
                elif change == 'checkpoint':
                    with self.store.tx() as con:
                        con.execute('UPDATE items SET checkpoint=? WHERE id=?',
                                    (json.dumps({'changed': True}), item['id']))
                elif change == 'route':
                    self.cfg['workspace'] = str(self.root / 'other')
                else:
                    self.change_policy('BYPASS_PERMISSIONS')
                before = self.current(item)
                self.assertIsNone(self.claim_request())
                self.assertEqual(before, self.current(item))
                self.assertEqual('rejected', status(self.store, item['id'])['state'])
                self.add_competitor()

    def test_policy_or_contract_change_after_claim_prevents_launch(self):
        item = self.unsafe()
        self.submit(item)
        claim = self.claim_request()
        self.change_policy('BYPASS_PERMISSIONS')
        with self.assertRaisesRegex(TaskError, 'execution_policy_changed'):
            validate_launch(self.store, self.cfg, claim)
        self.change_policy('ASK')
        claim['_dsh_recovery_request']['objective'] = 'An unreviewed replacement objective'
        with self.assertRaisesRegex(TaskError, 'exact claimed request'):
            validate_launch(self.store, self.cfg, claim)

    def test_changed_in_memory_checkpoint_cannot_replace_the_reviewed_object(self):
        item = self.unsafe()
        self.submit(item, 'continue')
        claim = self.claim_request()
        claim['checkpoint']['document_pk'] = 'unreviewed-other-object'
        with self.assertRaisesRegex(TaskError, 'packet checkpoint'):
            validate_launch(self.store, self.cfg, claim)
        self.assertEqual('synthetic-17', self.current(item)['checkpoint']['document_pk'])

    def test_binding_workspace_change_is_detected_even_with_stale_dispatch_config(self):
        item = self.unsafe()
        self.submit(item)
        claim = self.claim_request()
        changed = {**self.cfg, 'workspace': str(self.root / 'moved-workspace')}
        self.binding.write_text(json.dumps(changed), encoding='utf-8')
        with self.assertRaisesRegex(TaskError, 'recovery_route_changed'):
            validate_launch(self.store, self.cfg, claim)

    def test_launch_rechecks_changes_during_terminal_artifact_inspection(self):
        item = self.unsafe()
        self.submit(item, 'continue')
        claim = self.claim_request()
        inspect = self.store._resume_terminal_provider
        def changed(attempt):
            result = inspect(attempt)
            self.change_policy('BYPASS_PERMISSIONS')
            return result
        with patch.object(self.store, '_resume_terminal_provider', side_effect=changed):
            with self.assertRaisesRegex(TaskError, 'execution_policy_changed'):
                validate_launch(self.store, self.cfg, claim)
        self.assertEqual(2, self.current(item)['attempt'])
        self.assertEqual(1, len(self.store.list_attempts(self.task_id)))

    def test_concurrent_consumers_take_one_original_and_one_capacity_slot(self):
        item = self.unsafe()
        self.submit(item, 'continue')
        barrier = Barrier(2)
        def consume():
            local = Store(self.store.db)
            barrier.wait(5)
            return self.claim_request(local)
        with ThreadPoolExecutor(max_workers=2) as pool:
            claims = list(pool.map(lambda _: consume(), range(2)))
        self.assertEqual(1, sum(c is not None for c in claims))
        self.assertEqual(2, self.current(item)['attempt'])
        with self.store.tx() as con:
            self.assertEqual(1, provider_capacity.status(con)['occupied'])
            self.assertEqual(1, con.execute('SELECT COUNT(*) FROM dsh_recovery_dispatch').fetchone()[0])

    def test_capacity_wait_keeps_exact_intent_for_next_vacancy(self):
        item = self.unsafe()
        queued = self.submit(item)
        other_task = self.store.create_task('Independent work', 'Keep its running owner')['id']
        self.store.add_item(other_task, 'busy', 'Actual unrelated execution')
        with self.store.tx() as con:
            provider_capacity.set_limit(con, 1)
        occupied = self.store.claim(other_task, 'DSH / YonCode')
        self.assertIsNotNone(occupied)
        self.assertIsNone(self.claim_request())
        self.assertEqual(queued, status(self.store, item['id']))
        self.assertEqual(1, self.current(item)['attempt'])
        with self.store.tx() as con:
            provider_capacity.cancel_unstarted(con, occupied['id'], occupied['attempt'],
                                              occupied['claim_token'], 'fixture proven never started')
        self.assertEqual(2, self.claim_request()['attempt'])

    def test_review_snapshot_is_persisted_after_next_checkpoint_replaces_return_fields(self):
        item = self.unsafe()
        before = self.current(item)['checkpoint']
        self.submit(item, 'continue')
        claim = self.claim_request()
        self.store.checkpoint(item['id'], claim['claim_token'], {'next_generation': True})
        request = self.request(item)
        self.assertEqual(before, json.loads(request['reviewed_checkpoint']))
        self.assertEqual(self.proof(item), json.loads(request['evidence']))
        with self.assertRaisesRegex(TaskError, 'checkpoint changed'):
            validate_launch(self.store, self.cfg, claim)

    def test_rejected_request_can_be_explicitly_replaced_without_losing_prior_contract(self):
        item = self.unsafe()
        queued = self.submit(item)
        self.change_policy('PLAN')
        self.assertIsNone(self.claim_request())
        rejected = self.request(item)
        with self.assertRaisesRegex(TaskError, 'different recovery request'):
            self.submit(item)
        replacement = self.submit(item, replace_request_id=queued['id'],
                                  expected_request_revision=queued['revision'])
        self.assertEqual((queued['id'], queued['revision'] + 1, 'PLAN', 'queued'),
                         (replacement['id'], replacement['revision'],
                          replacement['permission_mode'], replacement['state']))
        self.assertEqual(1, self.current(item)['attempt'])
        with self.store.tx() as con:
            history = con.execute('SELECT * FROM dsh_recovery_request_history').fetchall()
            self.assertEqual(1, len(history))
            self.assertEqual(rejected, json.loads(history[0]['snapshot']))
        claim = self.claim_request()
        self.assertEqual(2, claim['attempt'])
        self.assertEqual('PLAN', validate_launch(self.store, self.cfg, claim)['mode'])
        with self.assertRaisesRegex(TaskError, 'exact rejected'):
            self.submit(item, replace_request_id=queued['id'], expected_request_revision=queued['revision'])

    def test_explicit_replacement_never_cancels_a_queued_or_claimed_request(self):
        item = self.unsafe()
        queued = self.submit(item)
        for claimed in (False, True):
            if claimed:
                self.claim_request()
            before = self.current(item)
            with self.assertRaisesRegex(TaskError, 'exact rejected'):
                self.submit(item, replace_request_id=queued['id'], expected_request_revision=queued['revision'])
            self.assertEqual(before, self.current(item))

    def test_linked_plan_change_rejects_old_review_then_explicit_replacement_binds_new_plan(self):
        item = self.unsafe()
        plan = self.store.create_task('Original working plan', 'Prepare and read back the original')['id']
        with self.store.tx() as con:
            con.execute('INSERT INTO dsh_item_plans VALUES(?,?)', (item['id'], plan))
        queued = self.submit(item)
        with self.store.tx() as con:
            con.execute('UPDATE task_versions SET plan_revision=plan_revision+1 WHERE task_id=?', (plan,))
        self.assertIsNone(self.claim_request())
        self.assertIn('linked working plan', status(self.store, item['id'])['error'])
        self.submit(item, replace_request_id=queued['id'], expected_request_revision=queued['revision'])
        self.assertEqual(2, self.claim_request()['attempt'])

    def test_verify_then_continue_same_original_through_public_review_and_dispatch(self):
        item = self.unsafe()
        competitor = self.add_competitor()
        document = self.root / 'current-original.json'
        document.write_text(json.dumps({'document': 'synthetic-17', 'saved': False}), encoding='utf-8')
        def review(decision, generation, **values):
            return bridge.call(str(self.binding), 'toolkit', {
                'workspace': str(self.root), 'review': {
                    'key': item['key'], 'decision': decision, 'expected_attempt': generation,
                    'note': 'Follow the same original after reading its actual saved state', **values}})
        def execute(generation):
            with self.fake_workspace(item) as calls:
                self.assertTrue(bridge.dispatch_next(self.store, self.cfg))
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline:
                    current = self.current(item)
                    if current['state'] == 'needs_verification' and current['attempt'] == generation:
                        break
                    time.sleep(0.01)
                else:
                    self.fail('The actual fixture subprocess did not return for review')
            self.assertEqual([(self.root, None, 'ASK')], calls)
            self.assertIsNone(self.store.claim(competitor, 'must not compete with the original'))
            self.assertFalse(bridge.dispatch_next(self.store, self.cfg))
        review('resume', 1)
        execute(2)
        verified_session = self.new_provider
        current = self.current(item)
        prior_request = self.store.list_attempts(self.task_id)[0]['id']
        observed = json.loads(document.read_text(encoding='utf-8'))
        proof = {'item_id': item['id'], 'generation': 2, 'request_id': prior_request,
                 'source': str(document), 'summary': 'Independent fixture readback reconciles prior effects',
                 'expected': observed, 'observed': observed}
        review('continue', 2, expected_request_id=prior_request, evidence=proof,
               objective='Complete the remaining already-authorized synthetic draft step',
               criteria='Read back the same original synthetic-17 and verify its requested value')
        self.new_provider = str(uuid4())
        execute(3)
        self.assertEqual(1, len(self.store.get_task(self.task_id)['items']))
        self.assertEqual(3, self.current(item)['attempt'])
        self.assertEqual('synthetic-17', self.current(item)['checkpoint']['document_pk'])
        self.assertIn('synthetic-17', self.marker.read_text(encoding='utf-8'))
        self.assertIn('Follow the same original after reading its actual saved state',
                      self.marker.read_text(encoding='utf-8'))
        attempts = self.store.list_attempts(self.task_id)
        self.assertEqual(3, len(attempts))
        self.assertEqual({self.old_provider, verified_session, self.new_provider},
                         {a['provider_session_id'] for a in attempts})
        with self.store.tx() as con:
            requests = con.execute('SELECT * FROM dsh_recovery_dispatch ORDER BY expected_attempt').fetchall()
            self.assertEqual(2, len(requests))
            self.assertEqual(('verify', 'continue'), tuple(row['purpose'] for row in requests))
            self.assertEqual(current['checkpoint'], json.loads(requests[1]['reviewed_checkpoint']))


if __name__ == '__main__':
    unittest.main()
