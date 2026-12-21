"""Exercise the local withdrawal command with a private scratch ledger."""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from item_withdrawal import withdraw_waiting_item
from runtime import ACTIONS, Store, TaskError


class WaitingWithdrawalTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = Path(self.tmp.name) / 'ledger.sqlite3'
        self.store = Store(self.db)
        self.task = self.store.create_task('Original queue', 'Respect each original scope')['id']
        self.item = self.store.add_item(self.task, 'invoice-exercise', 'Same-number trial', resources=['invoice:test'])
        claim = self.store.claim(self.task, 'fixture', item_key=self.item['key'])
        self.generation = claim['attempt']
        self.wait = 'owner-event:invoice-exercise'
        self.store.defer(claim['id'], claim['claim_token'], {'kept': 1}, 'Prior wait', wait_for=self.wait)

    def apply(self, **overrides):
        options = {'item_id': self.item['id'], 'expected_attempt': self.generation,
                   'expected_wait_for': self.wait, 'authorization_ref': 'user-message:test',
                   'note': 'Exercise withdrawn; keep configuration and prior evidence.'}
        return withdraw_waiting_item(self.store, **(options | overrides))

    def state(self, item_id=None):
        with self.store.tx() as con:
            return self.store.decode(self.store.row(con, 'items', item_id or self.item['id']))

    def test_preserves_prior_evidence_and_exact_shared_queue(self):
        unrelated = self.store.add_item(self.task, 'unrelated', 'Another original')
        item_id = self.item['id']
        evidence = {'summary': 'Existing configuration proof, not exercise acceptance'}
        with self.store.tx() as con:
            con.execute('UPDATE items SET evidence=? WHERE id=?', (json.dumps(evidence), item_id))
        before = self.state()
        after = self.apply()
        self.assertEqual('superseded', after['state'])
        self.assertEqual(before['checkpoint'], after['checkpoint'])
        self.assertEqual(before['evidence'], after['evidence'])
        self.assertEqual(self.generation, after['attempt'])
        self.assertEqual('pending', self.state(unrelated['id'])['state'])
        with self.store.tx() as con:
            self.assertFalse(self.store.row(con, 'tasks', self.task)['paused'])
            self.assertTrue(con.execute("SELECT 1 FROM item_resources WHERE item_id=? AND resource='invoice:test'", (item_id,)).fetchone())
            events = con.execute('SELECT action,data FROM events WHERE item_id=? ORDER BY seq', (item_id,)).fetchall()
        self.assertIn('deferred', [r['action'] for r in events])
        self.assertNotIn('completed', [r['action'] for r in events])
        self.assertEqual('work_withdrawn', events[-1]['action'])
        event = json.loads(events[-1]['data'])
        self.assertEqual('user_withdrew', event['reason'])
        self.assertEqual(self.wait, event['previous_wait']['wait_for'])
        self.assertEqual('user-message:test', event['authorization_ref'])
        self.store.ingest_event(self.task, 'receipt-fixture', self.wait)
        self.assertIsNone(self.store.claim(self.task, 'fixture', item_key=self.item['key']))
        self.assertEqual('superseded', self.state()['state'])

    def test_fences_missing_consent_reference_wrong_generation_or_wait(self):
        for overrides in ({'authorization_ref': ' '}, {'expected_attempt': self.generation + 1}, {'expected_wait_for': 'changed'}):
            with self.subTest(overrides=overrides):
                with self.assertRaises(TaskError):
                    self.apply(**overrides)
        with self.store.tx() as con:
            con.execute('UPDATE item_waits SET wake_at=1 WHERE item_id=?', (self.item['id'],))
        with self.assertRaisesRegex(TaskError, 'exact untimed wait'):
            self.apply()
        self.assertEqual('waiting', self.state()['state'])

    def test_active_execution_and_unknown_effect_fail_closed(self):
        item_id = self.item['id']
        with self.store.tx() as con:
            con.execute("UPDATE items SET state='needs_verification' WHERE id=?", (item_id,))
        with self.assertRaisesRegex(TaskError, 'not waiting'):
            self.apply()
        with self.store.tx() as con:
            con.execute("UPDATE items SET state='waiting', worker='active' WHERE id=?", (item_id,))
        with self.assertRaisesRegex(TaskError, 'execution ownership'):
            self.apply()
        with self.store.tx() as con:
            con.execute("UPDATE items SET worker=NULL WHERE id=?", (item_id,))
            con.execute("""INSERT INTO attempts(id,task_id,item_id,claim_token,generation,provider,status,started,finished)
                           VALUES('test-request',?,?, 'old-token',?,'codex','unknown',1,2)""",
                        (self.task,item_id,self.generation))
        with self.assertRaisesRegex(TaskError, 'unverified provider attempt'):
            self.apply()

    def test_rejects_declared_dependents(self):
        dep=self.store.add_item(self.task, 'downstream', 'Still needs original', depends_on=[self.item['id']])
        with self.assertRaisesRegex(TaskError, dep['id']):
            self.apply()
        self.assertEqual('pending', self.state(dep['id'])['state'])

    def test_provider_reservation_or_active_followup_stays_intact(self):
        item_id = self.item['id']
        with self.store.tx() as con:
            from provider_capacity import reserve
            con.execute("UPDATE items SET state='running',claim_token='fixture-token' WHERE id=?", (item_id,))
            reserve(con, item_id, self.generation, 'fixture-token')
            con.execute("UPDATE items SET state='waiting',claim_token=NULL WHERE id=?", (item_id,))
        with self.assertRaisesRegex(TaskError, 'reservation is still held'):
            self.apply()
        with self.store.tx() as con:
            self.assertEqual('reserved',con.execute('SELECT state FROM provider_slots WHERE item_id=?',(item_id,)).fetchone()[0])
            con.execute("UPDATE provider_slots SET state='released' WHERE item_id=?",(item_id,))
        other = self.store.create_task('Another route', 'Cross-route receipt')['id']
        follow = self.store.add_item(other, 'follow', 'Still waiting for original')
        claim = self.store.claim(other,'fixture',item_key=follow['key'])
        self.store.defer(claim['id'],claim['claim_token'],{},'Original dispatch',wait_for='yoncode-followup:'+item_id)
        with self.assertRaisesRegex(TaskError, follow['id']):
            self.apply()
        self.assertEqual('waiting',self.state(follow['id'])['state'])

    def test_legacy_plan_only_permits_no_unfinished_children(self):
        plan = self.store.create_task('Legacy plan', 'Auxiliary work')['id']
        with self.store.tx() as con:
            con.execute('CREATE TABLE IF NOT EXISTS dsh_item_plans (item_id TEXT PRIMARY KEY, plan_id TEXT UNIQUE)')
            con.execute('INSERT INTO dsh_item_plans (item_id,plan_id) VALUES (?,?)', (self.item['id'],plan))
        child=self.store.add_item(plan,'test','Unfinished child')
        with self.assertRaisesRegex(TaskError, child['id']):
            self.apply()
        with self.store.tx() as con:
            con.execute("UPDATE items SET state='completed' WHERE id=?", (child['id'],))
        self.assertEqual('superseded',self.apply()['state'])
        self.assertEqual('completed',self.state(child['id'])['state'])

    def test_remove_named_exercise_from_plan_keeps_completed_configuration(self):
        plan=self.store.create_task('Legacy plan','Retain configuration; withdraw only exercise')['id']
        keep={'key':'config','title':'Verified configuration'}
        drop={'key':'same-invoice-e2e','title':'Withdraw same-number exercise'}
        first=self.store.set_plan(plan,'plan-origin',[keep,drop])
        evidence={'summary':'Only configuration verified','source':'fixture',
                  'expected':{'bound':False},'observed':{'bound':False}}
        members={m['logical_key']:m['item_id'] for m in self.store.get_plan(plan)['members']}
        settled=self.state(members['config'])
        claim=self.store.claim(plan,'fixture',item_key=settled['key'])
        self.store.complete(claim['id'],claim['claim_token'],evidence)
        settled=self.state(members['config'])
        child=self.state(members['same-invoice-e2e'])
        claim=self.store.claim(plan,'fixture',item_key=child['key'])
        self.store.defer(claim['id'],claim['claim_token'],{},'Only exercise',wait_for='test-event')
        # Reconstruct legacy steps completed before the parent link existed.
        with self.store.tx() as con:
            con.execute('CREATE TABLE IF NOT EXISTS dsh_item_plans (item_id TEXT PRIMARY KEY, plan_id TEXT UNIQUE)')
            con.execute('INSERT INTO dsh_item_plans (item_id,plan_id) VALUES (?,?)',(self.item['id'],plan))
        with self.assertRaisesRegex(TaskError, child['id']):
            self.apply()

        self.store.set_plan(plan,'user-withdrew-exercise',[keep],expected_plan_revision=first['plan_revision'])
        latest=self.store.get_plan(plan)
        self.assertEqual([members['config']],[x['item_id'] for x in latest['members']])
        self.assertEqual(settled,self.state(members['config']))
        self.assertEqual('superseded',self.state(child['id'])['state'])
        self.assertEqual('superseded',self.apply()['state'])
        with self.store.tx() as con:
            self.assertEqual(plan,con.execute('SELECT plan_id FROM dsh_item_plans WHERE item_id=?',(self.item['id'],)).fetchone()[0])
            self.assertEqual(2,con.execute('SELECT COUNT(*) FROM plan_members WHERE task_id=? AND revision=1',(plan,)).fetchone()[0])

    def test_cli_requires_explicit_operator_ack_and_is_not_an_agent_tool(self):
        self.assertNotIn('withdraw_waiting_item', ACTIONS)
        self.assertNotIn('withdraw_item', ACTIONS)
        entry = Path(__file__).resolve().parents[1] / 'app.py'
        cmd = [sys.executable, '-X', 'utf8', str(entry), '--db', str(self.db), 'withdraw-item',
               '--item-id', self.item['id'], '--expected-attempt', str(self.generation),
               '--expected-wait-for', self.wait, '--authorization-ref', 'test:user-authorized',
               '--note', 'Keep old proof']
        no_ack = subprocess.run(cmd,capture_output=True,text=True,encoding='utf8',timeout=20)
        self.assertNotEqual(0,no_ack.returncode)
        self.assertEqual('waiting',self.state()['state'])
        yes = subprocess.run([*cmd,'--confirm-user-withdrew'],capture_output=True,text=True,encoding='utf8',timeout=20)
        self.assertEqual(0,yes.returncode,yes.stderr)
        self.assertEqual('superseded',json.loads(yes.stdout)['data']['state'])
