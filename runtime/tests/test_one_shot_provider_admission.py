"""Explicit original/generation requests use the bound DSH worker and SDK policy."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event
from unittest.mock import patch
import json
import sqlite3
import time
import unittest

import test_dsh_recovery_dispatch as fixture
from runtime import Store, TaskError
from workbench import Workbench
from workbench_runner import _ManagedStore

bridge = fixture.bridge


class OneShotProviderAdmissionTests(unittest.TestCase):
    def setUp(self):
        fixture.DshRecoveryDispatchTests.setUp(self)
        # The shared fixture has already resolved the temporary root.
        self.binding=self.binding.resolve()
        self.cfg.update(workspace=str(self.root),launcher=str(self.root),
                        _binding_file=str(self.binding))
        self.binding.write_text(json.dumps(self.cfg),encoding='utf8')

    fake_workspace = fixture.DshRecoveryDispatchTests.fake_workspace
    current = fixture.DshRecoveryDispatchTests.current

    def original(self):
        wb = Workbench(self.store)
        view = wb.act('create', {'title':'Synthetic original','goal':'Complete the authorized fixture work'})
        task_id = view['task']['id']
        self.store.configure_task(task_id,enabled=False)
        item, = self.store.get_task(task_id)['items']
        return wb,item

    def operation(self, item, operation='submit', **overrides):
        args = {'item_id':item['id'],'operation':operation}
        if operation != 'status':
            args['request_key'] = 'intent-'+item['id']
        if operation == 'submit':
            args.update(provider='yoncode',expected_generation=item['attempt'],
                        objective='Complete synthetic fixture A',
                        criteria='Report the fixture result and any missing evidence')
        args.update(overrides)
        with patch.object(bridge,'launch') as spawning:
            result = bridge.call(str(self.binding),'toolkit',{'workspace':str(self.root),'one_shot':args})
            spawning.assert_not_called()
        return result

    def await_review(self, item):
        deadline = time.monotonic()+12
        while time.monotonic()<deadline:
            row = self.current(item)
            if row['state']=='needs_verification':
                return row
            time.sleep(.018)
        self.fail('Native dispatch did not return a reviewable outcome')

    def test_disabled_workbench_runs_one_original_without_an_additional_permit(self):
        wb,item = self.original()
        prior = self.operation(item,'status')
        self.assertEqual('automation_disabled_no_intent',prior['reasons'][0]['code'])
        self.assertEqual(0,self.store.state(1)['ready'])
        queued = self.operation(item)
        self.assertEqual(queued,self.operation(item))
        self.assertTrue(queued['ready'])
        self.assertIsNone(queued['claim'])
        self.assertIsNone(queued['provider_attempt'])
        self.assertEqual(item['id'],queued['item_id'])
        self.assertEqual(0,self.current(item)['attempt'])
        self.assertEqual(1,self.store.state(1)['yoncode_one_shot_ready'])
        self.assertEqual(1,self.store.state(1)['provider_ready'])
        self.assertEqual('await_provider_claim',self.store.state(1)['next']['action'])
        self.assertEqual(queued,wb.view(item['task_id'])['provider_admission'][0])
        self.assertNotEqual('disabled',wb.view(item['task_id'])['execution']['state'])
        self.assertEqual('BYPASS_PERMISSIONS',queued['route']['permission_mode'])
        self.assertNotIn('operator_one_shot_permits',json.loads(self.binding.read_text()))
        self.assertIsNone(self.store.claim(item['task_id'],'generic should not steal intent',item_key=item['key']))
        entered, release = Event(), Event()
        with self.fake_workspace(item,enter=entered,release=release) as invocations:
            try:
                self.assertTrue(bridge.dispatch_one_shot(self.cfg,Store(self.store.db)))
                self.assertTrue(entered.wait(7))
                running = self.operation(item,'status')
                self.assertEqual('claimed',running['route']['state'])
                self.assertEqual(1,running['claim']['generation'])
                self.assertTrue(running['claim']['current'])
                self.assertIsNotNone(running['provider_attempt']['request_id'])
                self.assertFalse(bridge.dispatch_one_shot(self.cfg,self.store))
            finally:
                release.set()
            after = self.await_review(item)
            self.assertEqual([(self.root,None,'BYPASS_PERMISSIONS')],invocations)
        prompt = self.marker.read_text(encoding='utf8')
        self.assertIn('Complete synthetic fixture A',prompt)
        self.assertNotIn('Do not modify files',prompt)
        self.assertNotIn('This turn is read-only',prompt)
        self.assertEqual(1,after['attempt'])
        self.assertIsNone(after['evidence'])
        observed = self.operation(item,'status')
        self.assertEqual(0,observed['provider_attempt']['returncode'])
        self.assertEqual(self.new_provider,observed['provider_attempt']['session_id'])
        self.assertFalse(observed['claim']['current'])
        self.assertEqual('reviewer',observed['next_owner'])
        self.assertFalse(self.store.get_task(item['task_id'])['automation']['enabled'])
        self.assertEqual(1,len(self.store.list_attempts(item['task_id'])))
        self.assertFalse(bridge.dispatch_one_shot(self.cfg,self.store))

    def test_explicit_ask_policy_reaches_the_actual_session(self):
        self.cfg['yoncode_permission_mode']='ASK'
        self.binding.write_text(json.dumps(self.cfg),encoding='utf8')
        _,item=self.original()
        queued=self.operation(item)
        self.assertEqual('ASK',queued['route']['permission_mode'])
        with self.fake_workspace(item) as invocations:
            self.assertTrue(bridge.dispatch_one_shot(self.cfg,self.store))
            self.await_review(item)
        self.assertEqual([(self.root,None,'ASK')],invocations)
        self.assertFalse(self.store.get_task(item['task_id'])['automation']['enabled'])

    def test_atomic_durable_claim_and_provider_admission_fence(self):
        wb,item = self.original()
        q=self.operation(item)
        gate=Barrier(3)
        def compete(n):
            s=Store(self.store.db)
            gate.wait()
            return s._claim_queued_provider_intent({self.cfg['queue']:self.cfg},{q['route']['id']:None}) if n%2 else s.claim(item['task_id'],'wrong')
        with ThreadPoolExecutor(max_workers=3) as pool:
            r=list(pool.map(compete,(0,1,3)))
        winners=[x for x in r if x]
        self.assertEqual(1,len(winners))
        _,claimed=winners[0]
        self.assertEqual(1,claimed['attempt'])
        self.assertEqual(q['route']['id'],claimed['_one_shot_intent']['id'])
        with self.assertRaisesRegex(TaskError,'authorized one-shot provider'):
            self.store.attempt_start(item['id'],claimed['claim_token'],'codex')
        first=self.store.attempt_start(item['id'],claimed['claim_token'],'yoncode')
        with self.assertRaisesRegex(TaskError,'already admitted'):
            self.store.attempt_start(item['id'],claimed['claim_token'],'yoncode')
        self.assertEqual(first['id'],self.operation(item,'status')['provider_attempt']['request_id'])
        self.assertIsNone(self.store._claim_queued_provider_intent({self.cfg['queue']:self.cfg},{q['route']['id']:None}))

    def test_old_sqlite_writer_and_crash_after_claim_cannot_repeat(self):
        wb,item=self.original()
        q=self.operation(item)
        with self.assertRaisesRegex(sqlite3.IntegrityError,'reserved for its authorized provider'):
            with self.store.tx() as con:
                con.execute("""UPDATE items SET state='running',attempt=1,worker='DSH / YonCode one-shot',
                               claim_token='legacy-fixture-token',lease_until=? WHERE id=?""",
                            (time.time()+300,item['id']))
        scope,claim=self.store._claim_queued_provider_intent({self.cfg['queue']:self.cfg},{q['route']['id']:None})
        with self.store.tx() as con:
            con.execute("UPDATE items SET lease_until=? WHERE id=?",(time.time()-1,item['id']))
        self.store.recover()
        original=self.current(item)
        self.assertEqual('needs_verification',original['state'])
        self.assertEqual(1,original['attempt'])
        self.assertEqual([],self.store.list_attempts(item['task_id']))
        self.assertFalse(bridge.dispatch_one_shot(self.cfg,Store(self.store.db)))
        after=self.operation(item,'status')
        self.assertIsNone(after['provider_attempt'])
        self.assertFalse(after['claim']['current'])
        self.assertEqual('reviewer',after['next_owner'])

    def test_task_pause_resource_and_existing_unknown_fail_closed(self):
        wb,item=self.original()
        self.store.set_resources(item['id'],['template:do-not-replay'])
        blocker = self.store.add_item(self.cfg['queue'],'legacy','Existing writer')
        self.store.set_resources(blocker['id'],['template:do-not-replay'])
        old=self.store.claim(self.cfg['queue'],'historical writer')
        self.store.abandon(blocker['id'],old['claim_token'],'uncertain')
        self.store.pause_task(item['task_id'])
        queued=self.operation(item)
        self.assertEqual({'task_paused'},{r['code'] for r in queued['reasons']})
        self.assertFalse(bridge.dispatch_one_shot(self.cfg,self.store))
        self.store.resume_task(item['task_id'])
        self.assertTrue(self.operation(item,'status')['ready'])
        self.assertEqual(0,self.current(item)['attempt'])
        self.assertEqual('needs_verification',self.current(blocker)['state'])
        self.assertEqual(1,self.current(blocker)['attempt'])
        self.store.resolve(blocker['id'],'retry','fixture explicitly established no effect')
        self.assertTrue(self.operation(item,'status')['ready'])
        self.assertEqual(0,self.current(item)['attempt'])

    def test_paused_bound_queue_blocks_claim_and_provider_start_with_original_unpaused(self):
        _,item=self.original()
        self.store.pause_task(self.cfg['queue'])
        queued=self.operation(item)
        self.assertFalse(self.store.get_task(item['task_id'])['paused'])
        self.assertFalse(queued['ready'])
        self.assertIn('route_queue_paused',[reason['code'] for reason in queued['reasons']])
        self.assertNotIn('task_paused',[reason['code'] for reason in queued['reasons']])
        self.assertFalse(bridge.dispatch_one_shot(self.cfg,self.store))
        self.assertEqual(0,self.current(item)['attempt'])

        self.store.resume_task(self.cfg['queue'])
        self.assertTrue(self.operation(item,'status')['ready'])
        _,claimed=self.store._claim_queued_provider_intent(
            {self.cfg['queue']:self.cfg},{queued['route']['id']:None})
        self.store.pause_task(self.cfg['queue'])
        with self.assertRaisesRegex(TaskError,'pause'):
            self.store.attempt_start(item['id'],claimed['claim_token'],'yoncode')
        self.assertEqual([],self.store.list_attempts(item['task_id']))
        self.assertFalse(self.store.get_task(item['task_id'])['paused'])
        self.assertEqual(1,self.current(item)['attempt'])

    def test_revision_generation_idempotency_and_explicit_cancel(self):
        wb,item=self.original()
        with self.assertRaisesRegex(TaskError,'generation_changed'):
            self.operation(item,expected_generation=1)
        with self.assertRaisesRegex(TaskError,'Unsupported one-shot provider'):
            self.operation(item,provider='codex')
        q=self.operation(item)
        with self.assertRaisesRegex(TaskError,'already bound to another request'):
            self.operation(item,objective='Different material')
        with self.assertRaisesRegex(TaskError,'already have a one-shot'):
            self.operation(item,request_key='another-key')
        self.store.revise_goal(item['task_id'],'fixture-revision',goal='Different version',expected_revision=1)
        reasons=self.operation(item,'status')['reasons']
        self.assertIn('revision_changed',[x['code'] for x in reasons])
        self.assertFalse(bridge.dispatch_one_shot(self.cfg,self.store))
        self.assertEqual(0,self.current(item)['attempt'])
        with self.store.tx() as con:
            retired = con.execute("SELECT state,route_gate FROM provider_intents WHERE id=?", (q['route']['id'],)).fetchone()
            self.assertEqual(('cancelled','revision_changed'), tuple(retired))
        self.assertEqual('cancelled',self.operation(item,'cancel')['state'])
        self.assertEqual(q['route']['id'],self.operation(item)['route']['id'])
        self.assertFalse(bridge.dispatch_one_shot(self.cfg,self.store))
        replacement=self.operation(item,request_key='corrected-'+item['id'],objective='Complete revised fixture A')
        self.assertTrue(replacement['ready'])
        self.assertNotEqual(q['route']['id'],replacement['route']['id'])
        self.assertEqual(0,replacement['route']['expected_generation'])
        self.assertEqual(2,replacement['route']['goal_revision'])
        replay=self.operation(item)
        self.assertEqual(q['route']['id'],replay['route']['id'])
        self.assertEqual('cancelled',replay['route']['state'])
        self.assertTrue(replay['superseded_by_newer_intent'])
        current=self.operation(item,'status')
        self.assertEqual(replacement['route']['id'],current['route']['id'])
        with self.store.tx() as con:
            receipts=con.execute('SELECT state FROM provider_intents WHERE item_id=? ORDER BY rowid',(item['id'],)).fetchall()
        self.assertEqual(['cancelled','queued'],[r[0] for r in receipts])

    def test_policy_change_does_not_silently_widen_or_replace_the_recorded_request(self):
        _,item=self.original()
        q=self.operation(item)
        self.cfg['yoncode_permission_mode']='ASK'
        self.binding.write_text(json.dumps(self.cfg),encoding='utf8')
        with patch.object(bridge,'start_claimed_turn') as started:
            self.assertFalse(bridge.dispatch_one_shot(self.cfg,self.store))
            started.assert_not_called()
        read=self.operation(item,'status')
        self.assertIn('execution_policy_changed',[v['code'] for v in read['reasons']])
        self.assertFalse(read['ready'])
        self.assertIsNone(read['claim'])
        self.assertEqual(q['route']['id'],read['route']['id'])
        self.assertEqual('BYPASS_PERMISSIONS',read['route']['permission_mode'])
        self.assertEqual(0,self.current(item)['attempt'])
        self.operation(item,'cancel')
        replacement=self.operation(item,request_key='policy-corrected-'+item['id'])
        self.assertEqual('ASK',replacement['route']['permission_mode'])
        self.assertTrue(replacement['ready'])

    def test_consumed_intent_is_not_the_claim_for_a_later_generation(self):
        _,item=self.original()
        queued=self.operation(item)
        _,first=self.store._claim_queued_provider_intent(
            {self.cfg['queue']:self.cfg},{queued['route']['id']:None})
        with self.assertRaisesRegex(TaskError,'Only an exact, unclaimed one-shot'):
            self.operation(item,'cancel')
        attempt=self.store.attempt_start(item['id'],first['claim_token'],'yoncode')
        self.store.attempt_finish(attempt['id'],'unknown',{'status':'finished','returncode':0})
        self.store.abandon(item['id'],first['claim_token'],'Fixture result needs a separate next turn')
        self.store.resolve(item['id'],'retry','Fixture reviewer established that another turn is needed')
        self.store.configure_task(item['task_id'],enabled=True)
        resumed=self.operation(item,'status')
        self.assertTrue(resumed['ready'])
        self.assertIsNone(resumed['claim'])
        self.assertIsNone(resumed['provider_attempt'])
        self.assertEqual(1,self.store.state(20)['provider_ready'])
        second=_ManagedStore(self.store).claim_any('separate current owner')
        self.assertEqual(2,second['attempt'])
        current=self.operation(item,'status')
        self.assertIsNone(current['claim'])
        self.assertIsNone(current['provider_attempt'])
        self.assertNotEqual(queued['route']['id'],(current['route'] or {}).get('id'))
        self.assertEqual('running',current['display_state'])
        replay=self.operation(item)
        self.assertEqual(queued['route']['id'],replay['route']['id'])
        self.assertEqual(1,replay['route']['claimed_generation'])
        self.assertTrue(replay['superseded_by_newer_intent'])

    def test_old_candidate_schema_migrates_without_losing_a_cancelled_receipt(self):
        self.cfg['yoncode_permission_mode']='PLAN'
        self.binding.write_text(json.dumps(self.cfg),encoding='utf8')
        _,item=self.original()
        queued=self.operation(item)
        self.operation(item,'cancel')
        # Reproduce the unmerged candidate's table-level generation uniqueness
        # and missing permission column, including a real persisted receipt.
        with self.store.tx() as con:
            con.execute('''CREATE TABLE candidate_intents (
                id TEXT PRIMARY KEY, request_key TEXT NOT NULL UNIQUE,
                task_id TEXT NOT NULL REFERENCES tasks(id), item_id TEXT NOT NULL REFERENCES items(id),
                provider TEXT NOT NULL CHECK(provider='yoncode'), expected_generation INTEGER NOT NULL,
                goal_revision INTEGER NOT NULL, plan_revision INTEGER NOT NULL,
                workspace TEXT NOT NULL, queue_id TEXT NOT NULL REFERENCES tasks(id), project_tag TEXT,
                authorization TEXT NOT NULL, authorization_expires REAL NOT NULL, route_gate TEXT,
                objective TEXT NOT NULL, criteria TEXT NOT NULL,
                state TEXT NOT NULL CHECK(state IN ('queued','claiming','claimed','cancelled')),
                created REAL NOT NULL, decided_at REAL, claimed_generation INTEGER,
                UNIQUE(item_id,expected_generation))''')
            fields=','.join(r[1] for r in con.execute('PRAGMA table_info(candidate_intents)'))
            con.execute(f'INSERT INTO candidate_intents ({fields}) SELECT {fields} FROM provider_intents')
            con.execute('DROP TRIGGER provider_intents_original_claim_fence')
            con.execute('DROP TRIGGER provider_intents_attempt_provider_fence')
            con.execute('DROP TABLE provider_intents')
            con.execute('ALTER TABLE candidate_intents RENAME TO provider_intents')
            # Model an actual pre-versioned candidate, not a corrupted
            # current schema carrying a false successful migration stamp.
            con.execute('PRAGMA user_version=0')
        gate=Barrier(2)
        def reopen(_):
            gate.wait(timeout=5)
            return Store.bootstrap(self.store.db).get_provider_admission(item['id'])
        with ThreadPoolExecutor(max_workers=2) as pool:
            views=list(pool.map(reopen,range(2)))
        self.assertTrue(all(view['generation']==0 for view in views))
        with self.store.tx() as con:
            receipt=dict(con.execute('SELECT * FROM provider_intents WHERE id=?',
                                     (queued['route']['id'],)).fetchone())
            self.assertEqual([],con.execute('PRAGMA foreign_key_check').fetchall())
        self.assertEqual('cancelled',receipt['state'])
        self.assertEqual('PLAN',receipt['permission_mode'])
        self.assertEqual(0,self.current(item)['attempt'])
        self.assertIsNone(self.current(item)['evidence'])
        replay=self.operation(item)
        self.assertEqual(queued['route']['id'],replay['route']['id'])
        self.assertEqual('cancelled',replay['route']['state'])
        self.cfg['yoncode_permission_mode']='BYPASS_PERMISSIONS'
        self.binding.write_text(json.dumps(self.cfg),encoding='utf8')
        corrected=self.operation(item,request_key='upgraded-'+item['id'])
        self.assertTrue(corrected['ready'])
        self.assertEqual('BYPASS_PERMISSIONS',corrected['route']['permission_mode'])
        self.assertNotEqual(receipt['id'],corrected['route']['id'])

    def test_explicit_request_and_recurring_automation_share_one_claim_fence(self):
        _,item=self.original()
        self.store.configure_task(item['task_id'],enabled=True)
        queued=self.operation(item)
        self.assertEqual('queued',queued['route']['state'])
        self.assertTrue(queued['ready'])
        self.assertIsNone(_ManagedStore(self.store).claim_any('codex workbench'))
        _,claimed=self.store._claim_queued_provider_intent(
            {self.cfg['queue']:self.cfg},{queued['route']['id']:None})
        self.assertEqual(item['id'],claimed['id'])
        self.assertEqual(1,claimed['attempt'])
        self.assertIsNone(_ManagedStore(self.store).claim_any('codex workbench'))
        self.assertIsNone(self.store._claim_queued_provider_intent(
            {self.cfg['queue']:self.cfg},{queued['route']['id']:None}))
        started=self.store.attempt_start(item['id'],claimed['claim_token'],'yoncode')
        self.assertEqual('yoncode',started['provider'])

    def test_explicit_native_original_reserves_exact_registered_queue(self):
        item=self.store.add_item(self.cfg['queue'],'native-wide-intake','Native original',
                                 payload={'brief':'Synthetic task','criteria':'Actual evidence'})
        queued=self.operation(item)
        self.assertEqual('queued',queued['route']['state'])
        self.assertTrue(queued['ready'])
        from work_handoff import claim_work
        self.assertIsNone(claim_work(self.store,self.cfg))
        _,claimed=self.store._claim_queued_provider_intent(
            {self.cfg['queue']:self.cfg},{queued['route']['id']:None})
        self.assertEqual(item['id'],claimed['id'])
        self.assertEqual(1,claimed['attempt'])
        started=self.store.attempt_start(item['id'],claimed['claim_token'],'yoncode')
        self.assertEqual('yoncode',started['provider'])

    def test_known_wait_can_queue_without_waking_or_replaying(self):
        _,item=self.original()
        claim=self.store.claim(item['task_id'],'fixture owner',item_key=item['key'])
        self.store.defer(item['id'],claim['claim_token'],{},'Waiting for fixture event',
                         wait_for='fixture_ready')
        waiting=self.current(item)
        queued=self.operation(waiting)
        self.assertEqual('queued',queued['route']['state'])
        self.assertFalse(queued['ready'])
        self.assertIn('item_waiting',[r['code'] for r in queued['reasons']])
        self.assertEqual('waiting',self.current(item)['state'])
        self.assertIsNone(self.store._claim_queued_provider_intent(
            {self.cfg['queue']:self.cfg},{queued['route']['id']:None}))
        self.store.wake_item(item['id'],'Fixture condition verified')
        _,claimed=self.store._claim_queued_provider_intent(
            {self.cfg['queue']:self.cfg},{queued['route']['id']:None})
        self.assertEqual(item['id'],claimed['id'])
        self.assertEqual(waiting['attempt']+1,claimed['attempt'])

    def test_unrouted_and_unknown_originals_are_not_admitted(self):
        unrelated=self.store.create_task('Unrouted','No registered native route')['id']
        foreign=self.store.add_item(unrelated,'unrouted','Unrouted original')
        with self.assertRaisesRegex(TaskError,'unsupported_item'):
            self.operation(foreign)
        _,item=self.original()
        claim=self.store.claim(item['task_id'],'fixture owner',item_key=item['key'])
        self.store.abandon(item['id'],claim['claim_token'],'Unknown prior effect')
        with self.assertRaisesRegex(TaskError,'item_needs_verification'):
            self.operation(self.current(item))
        self.assertEqual('needs_verification',self.current(item)['state'])


if __name__ == '__main__':
    unittest.main()
