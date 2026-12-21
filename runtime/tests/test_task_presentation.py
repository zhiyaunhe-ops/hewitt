"""Business states agree across read-only HUD, Workbench and item detail."""
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from runtime import Store, TaskError
from hud_service import HudService
from task_presentation import present, read_connection
from workbench import Workbench
import provider_capacity


class TaskPresentationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = Store(self.root / 'ledger.sqlite3')
        self.board = Workbench(self.store, provider_config={
            'type': 'command', 'command': [sys.executable, '-c', 'pass']})
        self.addCleanup(self.board.close)
        self.hud = HudService(self.store, self.board, journal_db=self.root / 'wake.sqlite3',
                              probe_processes=False, probe_tailscale=False)

    def task(self, title='Original', **kwargs):
        return self.store.create_task(title, 'Verify the original saved result', **kwargs)['id']

    def item(self, task=None, key='work', state='pending', checkpoint=None):
        task = task or self.task()
        item = self.store.add_item(task, key, key)
        if state != 'pending' or checkpoint:
            with self.store.tx() as con:
                con.execute('UPDATE items SET state=?,checkpoint=? WHERE id=?',
                            (state, json.dumps(checkpoint or {}), item['id']))
        return item

    def route(self, task):
        with self.store.tx() as con:
            con.execute('INSERT OR REPLACE INTO dsh_provider_routes VALUES(?,?,?)',
                        (task, json.dumps({'queue': task, 'workspace': str(self.root),
                                          'project_tag': self.store._classification(con, task)['project_tag']}), time.time()))

    def running(self, item, *, actual=True, diagnostic=False):
        now, token = time.time(), 'claim-' + item['id']
        checkpoint = {'progress_diagnostic': {'needs_diagnosis': True, 'generation': 1}} if diagnostic else {}
        with self.store.tx() as con:
            con.execute('''UPDATE items SET state='running',attempt=1,worker='DSH / YonCode',
                claim_token=?,lease_until=?,checkpoint=? WHERE id=?''',
                        (token, now + 300, json.dumps(checkpoint), item['id']))
            if actual:
                request, session = 'request-' + item['id'], 'session-' + item['id']
                detail = {'request_id': request, 'item_id': item['id'], 'generation': 1,
                          'provider': 'yoncode', 'status': 'running', 'process_id': 100,
                          'provider_session_id': session}
                con.execute('''INSERT INTO attempts(id,task_id,item_id,claim_token,generation,provider,
                    status,started,provider_session_id,detail) VALUES(?,?,?,?,1,'yoncode','running',?,?,?)''',
                            (request, item['task_id'], item['id'], token, now, session, json.dumps(detail)))

    @staticmethod
    def human_details():
        return {'problem': '账户要求本人验证。',
                'attempted_checks': [{'check': '检查已登录页面', 'result': '需要本人验证'}],
                'evidence': {'source': 'fixture account page', 'observed': 'owner authentication'},
                'why_agent_cannot_resolve': '只有本人持有验证器。',
                'human_action': '完成当前已打开的账户验证。',
                'options': ['完成验证', '保留等待'], 'recommendation': '完成验证后核查原结果。',
                'resume_plan': '重新核查会话，然后验证原记录。', 'impact': '其他独立工作可以继续。'}

    def human_handoff(self, task):
        self.store.scan_supervision([task])
        claim = self.store.claim_supervision('fixture supervisor', [task])
        self.assertIsNotNone(claim)
        self.store.finish_supervision(claim['handoff_id'], claim['claim_token'],
                                     'need_human_action', '需要本人验证', details=self.human_details())
        return claim['handoff_id']

    def rows(self, snapshot=None):
        snapshot = snapshot or self.hud.snapshot(scope='full')
        return {item['id']: item for lane in snapshot['task_lanes'] for item in lane['items']}

    def ledger(self):
        with read_connection(self.store) as con:
            schema = [tuple(r) for r in con.execute('SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name')]
            names = [r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
            rows = {name: sorted([tuple(r) for r in con.execute('SELECT * FROM "' + name.replace('"', '""') + '"')], key=repr)
                    for name in names}
            return schema, rows

    def test_five_public_statuses_keep_reasons_and_count_units_separate(self):
        from task_presentation import counts, public_status
        self.assertEqual('queued', public_status('pending', 'waiting_dependency', False))
        self.assertEqual('queued', public_status('blocked', 'waiting_resource', False))
        self.assertEqual('queued', public_status('running', 'starting', False))
        self.assertEqual('running', public_status('running', 'running', False))
        self.assertEqual('review', public_status('needs_verification', 'review', False))
        self.assertEqual('human_required', public_status('needs_verification', 'review', True))
        self.assertEqual('done', public_status('completed', 'completed', False))
        self.assertIsNone(public_status('superseded', 'superseded', False))
        task = self.task('Unplanned original')
        item = self.item(key='pending')
        snap = self.hud.snapshot(scope='full')
        self.assertEqual('independent_work_item', snap['summary']['status_count_unit'])
        self.assertEqual(1, snap['summary']['status_counts']['queued'])
        self.assertEqual(2, snap['summary']['parent_task_status_counts']['queued'])
        self.assertEqual(1, snap['summary']['unplanned_tasks'])
        row = self.rows(snap)[item['id']]['presentation']
        self.assertEqual('queued', row['status_code'])
        self.assertFalse(row['one_shot_queued'])
        self.assertFalse(row['dispatch_ready'])
        self.assertIn('dispatch_route_missing', row['reason_codes'])

    def history_archive(self):
        from task_archive import SAMPLE_HISTORY_TASK
        ident = SAMPLE_HISTORY_TASK
        with self.store.tx() as con:
            con.execute('INSERT INTO tasks VALUES(?,?,?,?,?)', (ident, 'SAMPLE supervision history',
                'Retain historic dispatch references without re-executing them.', 1, time.time()))
            self.store.event(con, ident, None, 'created', {})
            self.store.event(con, ident, None, 'paused', {})
            for number in range(30):
                key = f'old-reference-{number}'
                state = 'pending' if number < 12 else 'superseded'
                con.execute('''INSERT INTO items(id,task_id,key,title,kind,payload,deps,state)
                    VALUES(?,?,?,?,'manual',?,'[]',?)''',
                    (key, ident, key, f'Archive reference {number}',
                     json.dumps({'source_dir':'old/legacy-queue', 'source_files':[f'ref-{number}.txt']}), state))
                self.store.event(con, ident, key, 'item_added', {'key':key})
        return ident

    def test_archive_is_not_pending_or_actionable_in_default_discovery(self):
        archived = self.history_archive()
        regular = self.task('SAMPLE supervision history')  # Title and a real pause are not provenance.
        ordinary = self.item(regular, 'real-paused-work')
        self.store.pause_task(regular)
        needs_help = self.item(self.task('Current blocker'), 'current-blocker', state='blocked')
        initial = self.ledger()
        snapshot = self.hud.snapshot(scope='full')
        self.assertEqual(1, snapshot['summary']['pending'])
        self.assertEqual(2, snapshot['summary']['total_items'])
        self.assertEqual({ordinary['id'], needs_help['id']}, set(self.rows(snapshot)))
        self.assertTrue(all(e.get('task_id') != archived for e in snapshot['attention_inbox']))
        self.assertEqual({regular, needs_help['task_id']}, {t['id'] for t in self.board.overview()['tasks']})
        self.assertEqual({regular, needs_help['task_id']}, {t['id'] for t in self.store.list_tasks()})
        self.assertEqual(2, self.store.state()['open_tasks'])
        self.assertEqual(initial, self.ledger())

    def test_archive_history_preserves_old_references_without_presenting_them_as_work(self):
        archived = self.history_archive()
        before = self.ledger()
        listing, = self.board.archives()
        self.assertEqual((archived, 'archived', 30), (listing['id'], listing['state'], listing['record_count']))
        view = self.board.view(archived)
        self.assertEqual('archived', view['task']['presentation']['disposition'])
        self.assertEqual([], view['provider_admission'])
        self.assertEqual([], view['progress'])
        self.assertEqual([], view['attention'])
        record = self.board.archived_task(archived)
        self.assertEqual(record, view['archive'])
        self.assertEqual({'archived'}, {r['state'] for r in record['records']})
        self.assertEqual(12, sum(r['recorded_state'] == 'pending' for r in record['records']))
        self.assertEqual(18, sum(r['recorded_state'] == 'superseded' for r in record['records']))
        self.assertEqual({'source_dir':'old/legacy-queue', 'source_files':['ref-0.txt']}, record['records'][0]['references'])
        self.assertEqual(['created', 'paused'], [event['action'] for event in record['events'][:2]])
        archived_item = self.hud.item_detail('old-reference-0')
        self.assertEqual('archived', archived_item['state'])
        self.assertFalse(archived_item['presentation']['requires_human'])
        self.assertIsNone(archived_item['presentation']['next_action'])
        self.assertEqual('pending', archived_item['archive']['recorded_state'])
        self.assertEqual(before, self.ledger())

    def test_active_provenance_keeps_even_the_known_id_visible(self):
        archived = self.history_archive()
        with self.store.tx() as con:
            con.execute("UPDATE items SET state='needs_verification',attempt=1 WHERE id='old-reference-0'")
        self.assertEqual([], self.board.archives())
        self.assertIn(archived, [task['id'] for task in self.board.overview()['tasks']])
        self.assertIn('old-reference-0', self.rows())

    def test_known_id_without_create_pause_provenance_is_not_archived(self):
        archived = self.history_archive()
        with self.store.tx() as con:
            con.execute("DELETE FROM events WHERE task_id=? AND action='paused'", (archived,))
        self.assertIsNone(self.board.archived_task(archived))
        self.assertIn(archived, [task['id'] for task in self.board.overview()['tasks']])

    def test_new_nonlegacy_work_is_not_hidden_by_the_archive_identifier(self):
        archived = self.history_archive()
        item = self.item(archived, 'new-live-work')
        self.assertEqual([], self.board.archives())
        self.assertIn(item['id'], self.rows())

    def test_all_get_projections_leave_expired_claim_missing_versions_and_schema_unchanged(self):
        # A legacy row has no task_versions row and no DSH planning tables.
        with self.store.tx() as con:
            con.execute('INSERT INTO tasks VALUES(?,?,?,?,?)', ('legacy', 'Legacy goal', 'Keep real evidence', 0, time.time()))
            con.execute('''INSERT INTO items(id,task_id,key,title,kind,payload,deps,state,attempt,
                worker,claim_token,lease_until,checkpoint) VALUES(?,?,?,?,?,'{}','[]','running',1,?,?,?,?)''',
                        ('legacy-item', 'legacy', 'legacy', 'Legacy execution', 'manual',
                         'DSH / YonCode', 'old-claim', time.time() - 60,
                         json.dumps({'user_question': 'Old technical question'})))
            con.execute('INSERT INTO dsh_provider_routes VALUES(?,?,?)',
                        ('legacy', json.dumps({'queue': 'legacy', 'workspace': str(self.root), 'project_tag': None}), time.time()))
        before = self.ledger()
        with patch.object(self.store, 'tx', side_effect=AssertionError('GET opened a writer transaction')):
            snap = self.hud.snapshot(scope='full')
            detail = self.hud.item_detail('legacy-item')
            view = self.board.view('legacy')
            self.board.overview()
        self.assertEqual(before, self.ledger())
        self.assertEqual('running', detail['state'])
        self.assertEqual('investigating', detail['presentation']['code'])
        self.assertEqual('need_help', detail['presentation']['disposition'])
        self.assertEqual(detail['presentation'], self.rows(snap)['legacy-item']['presentation'])
        self.assertEqual('need_help', view['task']['presentation']['disposition'])
        self.assertEqual(0, snap['summary']['executing'])

    def test_memory_wait_is_not_a_fixed_slot_or_human_action(self):
        from unittest.mock import patch
        ready = self.item()
        self.route(ready["task_id"])
        with self.store.tx() as con:
            provider_capacity.set_policy(con, "memory", 10)
        with patch("scheduler_pool.probe_memory", return_value={"available_mb": 3071}):
            snap = self.hud.snapshot(scope="full")
            presented = self.rows(snap)[ready["id"]]["presentation"]
            self.assertEqual("waiting_capacity", presented["code"])
            self.assertIn("物理内存", presented["reason"])
            self.assertEqual(0, snap["summary"]["requires_human"])
        with patch("scheduler_pool.probe_memory", return_value={"available_mb": 3072}):
            presented = self.rows(self.hud.snapshot(scope="full"))[ready["id"]]["presentation"]
            self.assertEqual("executable", presented["code"])

    def test_capacity_wait_is_executable_and_review_is_agent_work(self):
        ready = self.item()
        self.route(ready['task_id'])
        review = self.item(state='needs_verification', checkpoint={'reply': 'Auto-compacting conversation…'})
        occupant = self.item()
        self.running(occupant)
        with self.store.tx() as con:
            provider_capacity.set_limit(con, 1)
        snap = self.hud.snapshot(scope='full')
        rows = self.rows(snap)
        self.assertEqual(('waiting_capacity', 'executable'), tuple(rows[ready['id']]['presentation'][k] for k in ('code', 'disposition')))
        self.assertEqual(('review', 'need_help'), tuple(rows[review['id']]['presentation'][k] for k in ('code', 'disposition')))
        self.assertNotIn('Auto-compacting', rows[review['id']]['presentation']['reason'])
        self.assertEqual(1, snap['summary']['dispatch_counts']['executable'])
        self.assertEqual(1, snap['summary']['executing'])
        self.assertEqual(0, snap['summary']['requires_human'])

    def test_blocked_capacity_and_answered_handoff_keep_agent_explanations(self):
        blocked = self.item(state='blocked')
        self.route(blocked['task_id'])
        answered = self.item()
        handoff = self.human_handoff(answered['task_id'])
        self.store.answer_supervision(handoff, '已完成账户验证。')
        self.route(answered['task_id'])
        occupant = self.item()
        self.running(occupant)
        with self.store.tx() as con:
            provider_capacity.set_limit(con, 1)
        before = self.ledger()
        rows = self.rows(self.hud.snapshot(scope='full'))
        self.assertEqual(['item_blocked', 'provider_capacity'],
                         [r['code'] for r in rows[blocked['id']]['supervision']['reasons']])
        self.assertFalse(rows[blocked['id']]['supervision']['waiting_for_capacity'])
        self.assertEqual(['provider_capacity'],
                         [r['code'] for r in rows[answered['id']]['supervision']['reasons']])
        self.assertEqual('queued', rows[answered['id']]['supervision']['supervisor_state'])
        # The base capacity flag survives the human-answer ownership override.
        self.assertTrue(rows[answered['id']]['supervision']['waiting_for_capacity'])
        for item in (blocked, answered):
            with self.subTest(state=rows[item['id']]['state']):
                p = rows[item['id']]['presentation']
                self.assertEqual('need_help', p['disposition'])
                self.assertEqual('need_help', p['code'])
                self.assertIn('provider_capacity', p['reason_codes'])
                self.assertNotIn('执行位', p['reason'])
                self.assertNotIn('领取', p['next_action'])
                self.assertIn('Agent', p['next_action'])
                self.assertEqual(p, self.hud.item_detail(item['id'])['presentation'])
                self.assertEqual(p['reason'], self.board.view(item['task_id'])['task']['presentation']['reason'])
        self.assertEqual(before, self.ledger())

    def test_stale_capacity_reason_without_current_wait_does_not_explain_pickup(self):
        p = present({'id': 'original', 'state': 'pending'}, {'paused': False}, {
            'disposition': 'executable', 'waiting_for_capacity': False,
            'reasons': [{'code': 'provider_capacity', 'next_owner': 'yoncode_dispatcher'}],
        })
        self.assertEqual('executable', p['disposition'])
        self.assertEqual('executable', p['code'])
        self.assertEqual(['provider_capacity'], p['reason_codes'])
        self.assertNotIn('执行位', p['reason'])
        self.assertNotIn('释放', p['next_action'])
        self.assertIsNone(p['next_owner'])

    def test_claim_without_start_and_real_execution_needing_help_stay_distinct(self):
        claimed, active = self.item(), self.item()
        self.running(claimed, actual=False)
        self.running(active, diagnostic=True)
        snap = self.hud.snapshot(scope='full')
        rows = self.rows(snap)
        self.assertEqual(('starting', 'running'), tuple(rows[claimed['id']]['presentation'][k] for k in ('code', 'disposition')))
        self.assertEqual(('running', 'need_help'), tuple(rows[active['id']]['presentation'][k] for k in ('code', 'disposition')))
        self.assertEqual(1, snap['summary']['executing'])
        self.assertEqual(1, snap['summary']['unconfirmed_running'])
        self.assertEqual(1, snap['summary']['dispatch_counts']['need_help'])
        self.assertEqual(1, snap['summary']['dispatch_counts']['running'])
        self.assertFalse(snap['execution_scope']['includes_untracked'])

    def test_old_questions_and_provider_logs_never_become_current_human_actions(self):
        item = self.item(state='blocked', checkpoint={'user_question': 'Old question',
                                                     'reply': 'Auto-compacting conversation…'})
        before = self.ledger()
        snap, view = self.hud.snapshot(scope='full'), self.board.view(item['task_id'])
        self.assertEqual(before, self.ledger())
        self.assertEqual('need_help', self.rows(snap)[item['id']]['presentation']['disposition'])
        self.assertFalse(any(entry.get('requires_human') for entry in view['attention']))
        self.assertTrue(any(entry.get('legacy') for entry in view['attention']))
        self.assertFalse(any(entry['kind'] == 'human' for entry in snap['attention_inbox']))
        self.assertNotIn('Auto-compacting', json.dumps([entry['summary'] for entry in snap['attention_inbox']]))

    def test_hud_without_session_keeps_human_request_open(self):
        item = self.item(state='needs_verification')
        handoff = self.human_handoff(item['task_id'])
        snap = self.hud.snapshot(scope='full')
        p = self.rows(snap)[item['id']]['presentation']
        self.assertEqual('review', p['code'])
        self.assertEqual('need_human_action', p['disposition'])
        self.assertTrue(p['requires_human'])
        self.assertEqual(1, snap['summary']['dispatch_counts']['need_human_action'])
        self.assertEqual(['human'], [r['kind'] for r in snap['attention_inbox'] if r.get('item_id') == item['id']])
        before = self.ledger()[1]['items']
        with patch.object(self.store, 'wake_item', side_effect=AssertionError('must not wake original')):
            with self.assertRaisesRegex(TaskError, '没有可续接'):
                self.hud.reply_attention(handoff_id=handoff, text='已完成账户验证。')
        self.assertEqual(before, self.ledger()[1]['items'])
        after = self.hud.item_detail(item['id'])['presentation']
        self.assertEqual('need_human_action', after['disposition'])
        self.assertTrue(after['requires_human'])
        self.assertEqual('needs_human', after['supervisor_state'])

    def test_workbench_human_submit_uses_existing_supervisor_answer(self):
        item = self.item()
        handoff = self.human_handoff(item['task_id'])
        view = self.board.view(item['task_id'])
        self.assertEqual([handoff], [r['handoff_id'] for r in view['attention'] if r.get('requires_human')])
        before = self.ledger()[1]['items']
        with patch.object(self.board, '_submit', side_effect=AssertionError('must not replan old question')):
            answered = self.board.act('submit', {'task_id': item['task_id'], 'handoff_id': handoff, 'text': '验证已完成。'})
        self.assertEqual(before, self.ledger()[1]['items'])
        self.assertEqual('need_help', answered['task']['presentation']['disposition'])
        self.assertFalse(any(r.get('requires_human') for r in answered['attention']))

    def test_stale_human_generation_is_not_actionable(self):
        item = self.item()
        handoff = self.human_handoff(item['task_id'])
        with self.store.tx() as con:
            con.execute('UPDATE items SET attempt=attempt+1 WHERE id=?', (item['id'],))
        before = self.ledger()
        self.assertFalse(self.hud.item_detail(item['id'])['presentation']['requires_human'])
        self.assertFalse(any(r.get('requires_human') for r in self.board.view(item['task_id'])['attention']))
        self.assertEqual(before, self.ledger())
        with self.assertRaises(TaskError):
            self.hud.reply_attention(handoff_id=handoff, text='回答已过期交接')

    def test_zero_item_goal_is_visible_and_current_human_lineage_is_checked(self):
        task = self.task('Goal awaiting decomposition')
        snap = self.hud.snapshot(scope='full')
        lane = next(l for l in snap['task_lanes'] if l['id'] == task)
        self.assertEqual((0, 1), (lane['items_total'], lane['independent_total']))
        self.assertEqual('need_help', lane['presentation']['disposition'])
        handoff = self.human_handoff(task)
        snap = self.hud.snapshot(scope='full')
        human = next(r for r in snap['attention_inbox'] if r['kind'] == 'human')
        self.assertEqual(handoff, human['handoff_id'])
        self.assertIsNone(human['item_id'])
        self.assertEqual(1, snap['summary']['requires_human'])
        with self.store.tx() as con:
            con.execute('UPDATE task_versions SET goal_revision=goal_revision+1 WHERE task_id=?', (task,))
        self.assertEqual('need_help', self.board.view(task)['task']['presentation']['disposition'])
        with read_connection(self.store) as con:
            self.assertEqual(0, con.execute('SELECT COUNT(*) FROM items').fetchone()[0])

    def test_internal_steps_do_not_duplicate_original_counts_and_keep_parent_project(self):
        parent_task = self.task('Parent', project_tag='Fixture Project')
        parent = self.item(parent_task)
        self.route(parent_task)
        plan = self.task('Internal plan')
        child = self.item(plan, 'pending-step')
        done = self.item(plan, 'completed-step', state='completed')
        with self.store.tx() as con:
            con.execute('INSERT INTO dsh_item_plans VALUES(?,?)', (parent['id'], plan))
        snap = self.hud.snapshot(scope='full')
        rows = self.rows(snap)
        self.assertFalse(rows[child['id']]['presentation']['independent'])
        self.assertEqual(parent['id'], rows[child['id']]['presentation']['original_item_id'])
        self.assertEqual('completed', rows[done['id']]['presentation']['code'])
        self.assertEqual(1, snap['summary']['independent_total'])
        self.assertEqual(2, snap['summary']['auxiliary_total'])
        self.assertEqual(1, snap['summary']['dispatch_counts']['executable'])
        board = self.board.view(plan)
        self.assertEqual('Fixture Project', board['task']['project_tag'])
        self.assertEqual(parent['id'], board['task']['parent_delivery']['id'])

    def test_unresolved_history_remains_visible_without_current_scope_completion_credit(self):
        task = self.task()
        self.store.set_plan(task, 'old-plan', [{'key': 'old', 'title': 'Old effect'}], 0)
        claim = self.store.claim(task, 'fixture owner')
        self.store.set_plan(task, 'remove-plan', [], 1)
        before = self.ledger()
        snap, view = self.hud.snapshot(scope='full'), self.board.view(task)
        self.assertEqual(before, self.ledger())
        self.assertTrue(self.rows(snap)[claim['id']]['historical'])
        self.assertEqual(1, snap['summary']['unresolved_history'])
        self.assertEqual((0, 0), (view['task']['done'], view['task']['total']))
        self.assertEqual('running', view['task']['presentation']['disposition'])

    def test_historical_investigation_with_unknown_effects_remains_visible_and_read_only(self):
        task = self.task('Historical investigation')
        self.store.set_plan(task, 'old-plan', [{'key': 'old', 'title': 'Unknown saved effect'}], 0)
        original = self.store.get_task(task)['items'][0]
        self.store.set_resources(original['id'], ['fixture:unknown-effect'])
        claim = self.store.claim(task, 'fixture owner')
        self.store.set_plan(task, 'remove-plan', [], 1)
        # Model the unified runtime's retained historical investigation without
        # invoking its newer write API in the older standalone HUD baseline.
        with self.store.tx() as con:
            con.execute("UPDATE items SET state='investigating' WHERE id=?", (original['id'],))
        before = self.ledger()
        snap = self.hud.snapshot(scope='full')
        view = self.board.view(task)
        detail = self.hud.item_detail(original['id'])
        self.assertEqual(before, self.ledger())
        row = self.rows(snap)[original['id']]
        self.assertTrue(row['historical'])
        self.assertEqual('investigating', row['presentation']['code'])
        self.assertEqual('need_help', row['presentation']['disposition'])
        self.assertEqual(row['presentation'], detail['presentation'])
        self.assertEqual(1, snap['summary']['investigating'])
        self.assertEqual(1, snap['summary']['unresolved_history'])
        self.assertEqual(1, snap['summary']['dispatch_counts']['need_help'])
        self.assertEqual(1, view['task']['unresolved_history_count'])
        self.assertEqual([claim['id']], view['task']['unresolved_history'])
        self.assertEqual((0, 0), (view['task']['done'], view['task']['total']))
        self.assertEqual('investigating', view['task']['presentation']['code'])
        self.assertNotEqual('missing_decomposition', view['task']['presentation']['reason_codes'][0])

    def test_wake_limit_metadata_preserves_unset_zero_and_explicit_caps(self):
        item = self.item(state='blocked')
        for configured in ({}, {'pass_limit': None}, {'pass_limit': 0}, {'pass_limit': 7}):
            with self.subTest(configured=configured), patch.object(self.hud, '_binding',
                    return_value={'sample_return_wake': configured}):
                snap = self.hud.snapshot(scope='full')
                expected = configured.get('pass_limit')
                self.assertEqual(expected, snap['wake_config']['pass_limit'])
                self.assertEqual(expected is not None and expected > 0,
                                 snap['wake_config']['pass_limit_enabled'])
                row = self.rows(snap)[item['id']]
                self.assertEqual(expected, row['limit_cap'])
                self.assertEqual(expected is not None and expected > 0, row['limit_enabled'])
        journal = self.hud.journal()
        with journal._connect() as con:
            con.execute('''INSERT INTO pass_counters(item_id,item_key,item_title,consecutive_passes,limit_cap)
                VALUES(?,?,?,?,?)''', (item['id'], item['key'], item['title'], 8, 0))
        journal.record_entry(fingerprint='unlimited-history', item_id=item['id'], item_key=item['key'],
            item_title=item['title'], seqs=[], source_harness='yoncode', target_harness='codex',
            target_id='fixture', mode='review', status='held', pass_count=8, message='Old journal record')
        with patch.object(self.hud, '_binding', return_value={'sample_return_wake': {'pass_limit': 7}}):
            snap = self.hud.snapshot(scope='full')
            self.assertEqual(0, self.rows(snap)[item['id']]['limit_cap'])
            self.assertFalse(self.rows(snap)[item['id']]['limit_enabled'])
            self.assertEqual(0, next(row for row in snap['attention_inbox'] if row['kind'] == 'held')['limit_cap'])
            self.assertEqual(0, next(row for row in snap['attention_inbox'] if row['kind'] == 'agent')['limit_cap'])
            detail = self.hud.item_detail(item['id'])
            self.assertEqual(0, detail['pass_counter']['limit_cap'])
            self.assertFalse(detail['pass_counter']['limit_enabled'])

    def test_full_scope_and_light_paging_keep_counts_and_membership_consistent(self):
        for n in range(27):
            task = self.task('Task ' + str(n))
            for step in range(15 if n == 26 else 2):
                self.item(task, 'step-' + str(step))
        light, full = self.hud.snapshot(), self.hud.snapshot(scope='full')
        self.assertEqual(light['summary'], full['summary'])
        self.assertTrue(light['paging']['truncated'])
        self.assertFalse(full['paging']['truncated'])
        self.assertEqual(25, light['paging']['lanes']['returned'])
        self.assertEqual(27, full['paging']['lanes']['returned'])
        self.assertEqual(40, light['paging']['inbox']['returned'])
        self.assertEqual(67, full['paging']['items']['returned'])
        originals = {r['id'] for l in full['task_lanes'] for r in l['items'] if r['presentation']['independent']}
        self.assertEqual(len(originals), full['summary']['independent_total'])
        self.assertEqual(len(originals), full['summary']['dispatch_counts']['need_help'])
        self.assertEqual(len(originals), sum(l['dispatch_counts']['need_help'] for l in full['task_lanes']))
        self.assertEqual(len(originals), len(full['attention_inbox']))

    def test_held_wake_is_maintenance_not_a_second_original(self):
        item = self.item(state='blocked')
        self.hud.journal().record_entry(fingerprint='fixture-held', item_id=item['id'], item_key=item['key'],
            item_title=item['title'], seqs=[], source_harness='yoncode', target_harness='codex',
            target_id='fixture', mode='review', status='held', pass_count=5, message='Historical wake')
        snap = self.hud.snapshot(scope='full')
        primary = [r for r in snap['attention_inbox'] if r['presentation']['independent']]
        maintenance = [r for r in snap['attention_inbox'] if r.get('maintenance')]
        self.assertEqual(1, snap['summary']['dispatch_counts']['need_help'])
        self.assertEqual(1, len(primary))
        self.assertEqual(1, len(maintenance))
        self.assertFalse(maintenance[0]['presentation']['requires_human'])


if __name__ == '__main__':
    unittest.main()
