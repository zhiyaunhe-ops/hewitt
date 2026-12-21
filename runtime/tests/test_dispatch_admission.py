"""Displayed dispatch eligibility agrees with native routes, claims and capacity."""
import json
from threading import Event, current_thread
from uuid import uuid4
from unittest.mock import patch
import time
import unittest

import test_one_shot_provider_admission as one_shot_fixture
import provider_capacity
from planning import action as plan_action, apply_receipt, revision, schema as plan_schema
from routing import register_worker_scope, resolve_scope
from work_handoff import claim_work


class DispatchAdmissionTests(unittest.TestCase):
    def setUp(self):
        # Share the canonical workspace fixture, including Windows 8.3 paths.
        one_shot_fixture.OneShotProviderAdmissionTests.setUp(self)

    original = one_shot_fixture.OneShotProviderAdmissionTests.original
    operation = one_shot_fixture.OneShotProviderAdmissionTests.operation
    current = one_shot_fixture.OneShotProviderAdmissionTests.current
    fake_workspace = one_shot_fixture.OneShotProviderAdmissionTests.fake_workspace
    await_review = one_shot_fixture.OneShotProviderAdmissionTests.await_review

    def ordinary(self, key, task_id=None):
        return self.store.add_item(task_id or self.task_id,key,key,payload={
            'brief':'Complete the synthetic delivery', 'criteria':'Return fixture evidence'})

    def capacity(self):
        with self.store.tx() as con:
            return provider_capacity.status(con)

    def business_snapshot(self):
        with self.store.tx() as con:
            return {
                table:[tuple(row) for row in con.execute('SELECT * FROM '+table+' ORDER BY rowid')]
                for table in ('tasks','items','events','attempts')
            }

    def test_primary_route_registers_and_distinguishes_manual_from_dispatch_ready(self):
        item=self.ordinary('primary')
        manual=self.store.state(20)
        self.assertEqual(1,manual['ready'])
        self.assertEqual(manual['ready'],manual['generic_claimable'])
        self.assertEqual('generic_manual_claimability',manual['ready_semantics'])
        self.assertEqual(0,manual['provider_ready'])
        self.assertFalse(manual['routes_configured'])
        self.assertIsNone(manual['next_dispatch'])
        self.assertIn('dispatch_route_missing',[
            r['code'] for r in self.store.get_provider_admission(item['id'])['reasons']])

        cfg={**self.cfg,'publisher':{'secret':'do-not-persist'},'oracle_status':'private-artifact'}
        register_worker_scope(self.store,cfg)
        before=self.business_snapshot()
        view=self.store.state(20)
        self.assertEqual(before,self.business_snapshot())
        self.assertEqual((1,1),(view['generic_claimable'],view['provider_ready']))
        self.assertTrue(view['routes_configured'])
        self.assertEqual({'action':'await_provider_claim','provider':'yoncode',
                          'task_id':self.task_id,'item_key':'primary'},view['next_dispatch'])
        with self.store.tx() as con:
            saved=json.loads(con.execute('SELECT scope FROM dsh_provider_routes WHERE queue_id=?',
                                         (self.task_id,)).fetchone()[0])
        self.assertEqual({'queue','workspace','project_tag'},set(saved))
        self.assertEqual(item['id'],claim_work(self.store,self.cfg)['id'])

    def test_secondary_route_readiness_uses_its_own_workspace_and_project(self):
        secondary=self.root/'secondary'
        secondary.mkdir()
        scope=resolve_scope(self.store,self.cfg,{
            'workspace':str(secondary),'project_tag':'Fixture Release'},create=True)
        item=self.ordinary('routed',scope['queue'])
        admission=self.store.get_provider_admission(item['id'])
        self.assertTrue(admission['ready'])
        self.assertEqual(str(secondary),admission['route']['workspace'])
        self.assertEqual(scope['queue'],admission['route']['queue_id'])
        self.assertEqual(item['id'],claim_work(self.store,scope)['id'])

    def test_auxiliary_steps_and_issue_intake_are_not_provider_ready_or_auto_completed(self):
        register_worker_scope(self.store,self.cfg)
        parent=self.ordinary('parent')
        plan_action(self.store,self.cfg,'plan',{'item_id':parent['id'],'operation':'set',
            'change_id':'fixture-plan','expected_revision':0,
            'steps':[{'key':'missing-proof','title':'Obtain separate child evidence'}]})
        with self.store.tx() as con:
            plan_id=con.execute('SELECT plan_id FROM dsh_item_plans WHERE item_id=?',
                                (parent['id'],)).fetchone()[0]
        child,=self.store.get_task(plan_id)['items']
        claim=self.store.claim(parent['task_id'],'fixture reviewer',item_key=parent['key'])
        self.store.complete(parent['id'],claim['claim_token'],{
            'source':'fixture-parent','summary':'Parent fact was independently verified',
            'expected':1,'observed':1})
        intake_task=self.store.create_task('Fixture Issue Log','Imported request needing a route')['id']
        issue=self.ordinary('issue',intake_task)
        with self.store.tx() as con:
            con.execute('CREATE TABLE dsh_issue_details (item_id TEXT PRIMARY KEY REFERENCES items(id), details TEXT NOT NULL)')
            con.execute('INSERT INTO dsh_issue_details VALUES(?,?)',
                        (issue['id'],json.dumps({'source':'fixture Issue Log','status':'Open'})))
        before=self.business_snapshot()
        view=self.store.state(20)
        child_admission=self.store.get_provider_admission(child['id'])
        issue_admission=self.store.get_provider_admission(issue['id'])
        self.assertEqual(before,self.business_snapshot())
        self.assertEqual(1,view['generic_claimable'])
        self.assertEqual(0,view['provider_ready'])
        self.assertEqual(1,view['provider_gated'])
        self.assertNotIn(plan_id, [t['id'] for t in view['tasks']])
        self.assertIsNone(self.store.claim(plan_id, 'ordinary worker'))
        self.assertIsNone(self.store.claim(plan_id, 'yoncode', item_key=child['key']))
        self.assertEqual('plan_step',child_admission['category'])
        self.assertEqual(parent['id'],child_admission['original_item_id'])
        self.assertIn('auxiliary_plan_step',[r['code'] for r in child_admission['reasons']])
        self.assertEqual('issue_intake',issue_admission['category'])
        self.assertIn('intake_unrouted',[r['code'] for r in issue_admission['reasons']])
        self.assertEqual('completed',self.current(parent)['state'])
        self.assertEqual('pending',self.current(child)['state'])
        self.assertIsNone(self.current(child)['evidence'])
        self.assertEqual(0,self.current(issue)['attempt'])

    def test_accepted_and_evidence_only_items_share_the_actual_claim_filter(self):
        register_worker_scope(self.store,self.cfg)
        accepted=self.ordinary('signed-off')
        evidence_only=self.ordinary('evidence-only')
        fresh=self.ordinary('fresh')
        with self.store.tx() as con:
            plan_schema(con)
            current_revision=revision(con,accepted['id'],None)
            # Historical evidence-only checkpoints predate this new dispatch view.
            con.execute('UPDATE items SET checkpoint=? WHERE id=?',
                        (json.dumps({'reuse_only':True,'evidence_refs':['fixture.json']}),evidence_only['id']))
        receipt={'id':str(uuid4()),'itemId':accepted['id'],'actor':'fixture-reviewer',
                 'revision':current_revision,'decision':'accept','note':'Fixture sign-off','at':time.time()}
        self.assertEqual('applied',apply_receipt(self.store,{
            **self.cfg,'board_project_tag':None,'member_board':{'reviewers':['fixture-reviewer']}},receipt))
        before=self.business_snapshot()
        view=self.store.state(20)
        self.assertEqual(before,self.business_snapshot())
        self.assertEqual(3,view['generic_claimable'])
        self.assertEqual(1,view['provider_ready'])
        reasons={item['key']:[r['code'] for r in self.store.get_provider_admission(item['id'])['reasons']]
                 for item in (accepted,evidence_only)}
        self.assertIn('delivery_already_reviewed',reasons['signed-off'])
        self.assertIn('evidence_only',reasons['evidence-only'])
        self.assertEqual(fresh['id'],claim_work(self.store,self.cfg)['id'])
        self.assertIsNone(claim_work(self.store,self.cfg))
        self.assertEqual('pending',self.current(accepted)['state'])
        self.assertEqual('pending',self.current(evidence_only)['state'])

    def test_memory_policy_one_shot_and_ordinary_resume_from_same_queue_above_ten(self):
        register_worker_scope(self.store, self.cfg)
        with self.store.tx() as con:
            provider_capacity.set_policy(con, "memory", 10)
        with patch("scheduler_pool.probe_memory") as probe:
            probe.return_value = {"available_mb": 3072}
            for n in range(11):
                item = self.ordinary("reserve-" + str(n))
                self.assertEqual(item["id"], claim_work(self.store, self.cfg)["id"])
            _, one = self.original()
            queued = self.operation(one)["route"]
            two = self.ordinary("eligible")
            probe.return_value = {"available_mb": 3071}
            self.assertIsNone(self.store._claim_queued_provider_intent(
                {self.task_id:self.cfg}, {queued["id"]:None}))
            self.assertIsNone(claim_work(self.store, self.cfg))
            self.assertEqual(0, self.current(one)["attempt"])
            self.assertEqual(0, self.current(two)["attempt"])
            probe.return_value = {"available_mb": 3072}
            picked = self.store._claim_queued_provider_intent(
                {self.task_id:self.cfg}, {queued["id"]:None})
            self.assertEqual(one["id"], picked[1]["id"])
            self.assertEqual(two["id"], claim_work(self.store, self.cfg)["id"])
            self.assertEqual(13, self.capacity()["occupied"])

    def test_ten_mixed_ordinary_and_one_shot_claims_gate_the_same_visible_queue(self):
        register_worker_scope(self.store,self.cfg)
        ordinary=[self.ordinary('running-'+str(n)) for n in range(9)]
        claims=[claim_work(self.store,self.cfg) for _ in ordinary]
        self.assertTrue(all(claims))
        _,first=self.original()
        first_route=self.operation(first)['route']
        picked=self.store._claim_queued_provider_intent(
            {self.task_id:self.cfg},{first_route['id']:None})
        self.assertEqual(first['id'],picked[1]['id'])
        _,second=self.original()
        second_queued=self.operation(second)
        pending=self.ordinary('eleventh-ordinary')
        self.assertEqual((10,0),(self.capacity()['occupied'],self.capacity()['available']))
        for item in (second,pending):
            admission=self.store.get_provider_admission(item['id'])
            self.assertFalse(admission['ready'])
            self.assertIn('provider_capacity',[r['code'] for r in admission['reasons']])
        self.assertEqual(0,self.store.state(20)['provider_ready'])
        self.assertIsNone(claim_work(self.store,self.cfg))
        self.assertIsNone(self.store._claim_queued_provider_intent(
            {self.task_id:self.cfg},{second_queued['route']['id']:None}))
        self.assertEqual(0,self.current(second)['attempt'])
        self.assertEqual(0,self.current(pending)['attempt'])

        claim=claims[0]
        attempt=self.store.attempt_start(claim['id'],claim['claim_token'],'yoncode')
        self.store.attempt_finish(attempt['id'],'unknown',{'status':'finished','returncode':0})
        self.store.abandon(claim['id'],claim['claim_token'],'Business evidence still requires review')
        self.assertEqual(9,self.capacity()['occupied'])
        self.assertEqual('needs_verification',self.current(claim)['state'])
        self.assertEqual(2,self.store.state(20)['provider_ready'])
        second_claim=self.store._claim_queued_provider_intent(
            {self.task_id:self.cfg},{second_queued['route']['id']:None})
        self.assertEqual(second['id'],second_claim[1]['id'])
        self.assertEqual(10,self.capacity()['occupied'])
        self.assertIsNone(claim_work(self.store,self.cfg))

    def test_actual_executor_exit_releases_capacity_and_other_original_with_same_object_is_ready(self):
        register_worker_scope(self.store,self.cfg)
        _,original=self.original()
        self.store.set_resources(original['id'],['field:fixture-template'])
        conflict=self.ordinary('same-field')
        self.store.set_resources(conflict['id'],['field:fixture-template'])
        independent=self.ordinary('independent')
        self.operation(original)
        turns=[]
        exited=Event()
        bridge=one_shot_fixture.bridge
        with self.fake_workspace(original) as invocations:
            run_fixture_worker=bridge.run_item

            def observe_run(store,scope,item):
                self.assertEqual(original['id'],item['id'])
                turns.append(current_thread())
                try:
                    # Keep the fixture's provider module bound for this real
                    # worker; never call an installed provider from this test.
                    return run_fixture_worker(store,scope,item)
                finally:
                    exited.set()

            with patch.object(bridge,'run_item',side_effect=observe_run):
                try:
                    self.assertTrue(bridge.dispatch_one_shot(self.cfg,self.store))
                    self.await_review(original)
                    self.assertTrue(exited.wait(12),'The actual worker never exited')
                    self.assertEqual(1,len(turns))
                    self.assertEqual(1,len(invocations))
                finally:
                    # Review can precede the actual worker's final telemetry.
                    for turn in turns:
                        turn.join(timeout=12)
                        self.assertFalse(turn.is_alive(),'The dispatched worker did not finish cleanup')
        self.assertEqual(0,self.capacity()['occupied'])
        admission=self.store.get_provider_admission(original['id'])
        self.assertEqual('needs_verification',admission['item_state'])
        self.assertEqual('waiting_for_review',admission['display_state'])
        self.assertFalse(admission['ready'])
        self.assertEqual(0,admission['provider_attempt']['returncode'])
        self.assertEqual(self.new_provider,admission['provider_attempt']['session_id'])
        request=admission['provider_attempt']['request_id']
        self.assertTrue(request)
        with self.store.tx() as con:
            slot=con.execute("SELECT state,item_id,generation FROM provider_slots WHERE request_id=?",
                             (request,)).fetchone()
            self.assertEqual(("released",original['id'],1),tuple(slot))
        same_object=self.store.get_provider_admission(conflict['id'])
        self.assertTrue(same_object['ready'])
        self.assertNotIn('resource_held',[r['code'] for r in same_object['reasons']])
        view=self.store.state(20)
        self.assertEqual(1,view['verify'])
        self.assertEqual(2,view['provider_ready'])
        self.assertEqual(conflict['id'],claim_work(self.store,self.cfg)['id'])
        self.assertEqual(independent['id'],claim_work(self.store,self.cfg)['id'])
        self.assertEqual('needs_verification',self.current(original)['state'])
        self.assertIsNone(self.current(original)['evidence'])


if __name__ == '__main__':
    unittest.main()
