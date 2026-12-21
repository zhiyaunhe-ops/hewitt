"""Functional coverage for the Telegram running-work view."""
import sqlite3
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import test_telegram_hepc as helpers
import runtime
from pilot_store import PilotStore
from telegram_cards import when


class TelegramRunningTests(unittest.TestCase):
    update = helpers.TelegramHepcTests.update
    tearDown = helpers.TelegramHepcTests.tearDown

    def setUp(self):
        helpers.TelegramHepcTests.setUp(self)
        root = self.temp.name
        self.registries = {name: PilotStore(f'{root}/{name}.sqlite3') for name in ('tk', 'pm', 'hub')}
        self.bridge.registry_paths = {name: Path(store.db) for name, store in self.registries.items()}

    def add_item(self, registry, title, state='running', lease=None):
        store = self.registries[registry]
        task = store.create_task(f'{title} task', 'goal')
        item = store.add_item(task['id'], title, title)
        with store.tx() as con:
            con.execute('UPDATE items SET state=?, lease_until=? WHERE id=?',
                        (state, time.time() + 3600 if lease is None else lease, item['id']))
        return item

    def callback(self, data, chat_id=42, chat_type='private'):
        self.bridge.on_callback({'id': 'callback-' + data, 'from': {'id': 42},
            'message': {'message_id': 1, 'chat': {'id': chat_id, 'type': chat_type}}, 'data': data})

    def buttons(self, payload):
        return [button for row in payload['reply_markup']['inline_keyboard'] for button in row]

    def test_running_private_routes_and_filters_sources_without_dispatch(self):
        for name in self.registries:
            self.add_item(name, f'{name}-active')
        self.add_item('tk', 'done-item', 'completed')
        self.add_item('pm', 'expired-item', lease=time.time() - 10)
        with self.store.tx() as con:
            con.execute("INSERT INTO telegram_codex_messages(source,message_id,text,state,created) VALUES(?,?,?,?,?)",
                        (self.bridge.source, 10, 'codex-active', 'queued', time.time()))
            con.execute("INSERT INTO telegram_codex_messages(source,message_id,text,state,created) VALUES(?,?,?,?,?)",
                        (self.bridge.source, 11, 'codex-done', 'answered', time.time()))
            con.execute("INSERT INTO telegram_codex_messages(source,message_id,text,state,created) VALUES(?,?,?,?,?)",
                        ('telegram:99:other', 12, 'other-chat', 'queued', time.time()))
            con.execute("INSERT INTO telegram_product_review_cards(approval_key,source,card_text,delivery,remote_session,created_hkt) VALUES(?,?,?,?,?,?)",
                        ('approval-active', self.bridge.source, 'approval-active', 'sent', '', ''))
            con.execute("INSERT INTO telegram_review_execution(approval_key,spec,phase,detail) VALUES(?,?,?,?)",
                        ('approval-active', '{}', 'coding', 'working'))
            con.execute("INSERT INTO telegram_product_review_cards(approval_key,source,card_text,delivery,remote_session,created_hkt) VALUES(?,?,?,?,?,?)",
                        ('approval-done', self.bridge.source, 'approval-done', 'sent', '', ''))
            con.execute("INSERT INTO telegram_review_execution(approval_key,spec,phase,detail) VALUES(?,?,?,?)",
                        ('approval-done', '{}', 'published', 'done'))
        self.update(1, '/running', chat_type='group')
        self.bridge.poll()
        self.assertEqual([], self.telegram.messages)
        self.update(2, '/running')
        self.bridge.poll()
        payload = self.telegram.messages[-1]
        visible = payload['text'] + str(payload.get('reply_markup'))
        for value in ('tk-active', 'pm-active', 'hub-active', 'codex-active', 'approval-active'):
            self.assertIn(value, visible)
        for value in ('done-item', 'expired-item', 'codex-done', 'other-chat', 'approval-done'):
            self.assertNotIn(value, visible)
        self.assertEqual([], self.mailbox.orders)
        self.assertEqual([], self.supervisor.submissions)
        self.update(3, '/help')
        self.bridge.poll()
        self.assertTrue(any(b['callback_data'] == 'running:0' for b in self.buttons(self.telegram.messages[-1])))
        count = len(self.telegram.edits)
        self.callback('running:0', chat_type='group')
        self.assertEqual(count, len(self.telegram.edits))
        self.callback('running:0')
        self.assertGreater(len(self.telegram.edits), count)
        self.assertEqual([], self.mailbox.orders)
        self.assertEqual([], self.supervisor.submissions)

    def test_pagination_trace_after_completion_and_refresh(self):
        items = [self.add_item('tk', f'page-item-{i}') for i in range(7)]
        self.update(1, '/running')
        self.bridge.poll()
        first = self.telegram.messages[-1]
        buttons = self.buttons(first)
        traces = [b for b in buttons if b['callback_data'].startswith('trace:')]
        self.assertEqual(6, len(traces))
        next_page = next(b['callback_data'] for b in buttons if b['callback_data'] == 'running:1')
        selected = next(item for item in items if item['title'] in traces[0]['text'])
        trace = traces[0]['callback_data']
        self.callback(next_page)
        second = self.telegram.edits[-1]
        self.assertEqual(1, sum(b['callback_data'].startswith('trace:') for b in self.buttons(second)))
        with self.registries['tk'].tx() as con:
            con.execute("UPDATE items SET state='completed'")
        self.callback(trace)
        detail = self.telegram.edits[-1]
        self.assertIn(selected['title'], detail['text'])
        self.assertIn(selected['id'], detail['text'])
        self.assertIn('已完成', detail['text'])
        self.callback('running:0')
        refreshed = self.telegram.edits[-1]
        self.assertEqual(0, sum(b['callback_data'].startswith('trace:') for b in self.buttons(refreshed)))
        self.assertEqual([], self.mailbox.orders)
        self.assertEqual([], self.supervisor.submissions)

    def test_active_claim_detail_shows_lease_deadline(self):
        deadline = int(time.time()) + 3600
        item = self.add_item('tk', 'leased-item', lease=deadline)
        self.update(1, '/running')
        self.bridge.poll()
        button = next(b for b in self.buttons(self.telegram.messages[-1]) if 'leased-item' in b['text'])
        self.callback(button['callback_data'])
        text = self.telegram.edits[-1]['text']
        self.assertIn(item['id'], text)
        self.assertIn('租约到期', text)
        self.assertIn(when(deadline), text)

    def test_sources_callback_counts_distinct_dsh_sessions(self):
        ledger = Path(self.temp.name) / 'ledger.sqlite'
        with closing(sqlite3.connect(ledger)) as con, con:
            con.execute('CREATE TABLE packets(host TEXT, harness TEXT, captured INTEGER, received INTEGER)')
            con.execute('CREATE TABLE events(host TEXT, harness TEXT, session TEXT)')
            con.executemany('INSERT INTO packets VALUES(?,?,?,?)', [
                ('test-host', 'dsh', 1700007200000, 1700007300000),
                ('test-host', 'dsh', 1700000000000, 1700010800000),
                ('other-host', 'other', 1700000000000, 1700000000000)])
            con.executemany('INSERT INTO events VALUES(?,?,?)', [
                ('test-host', 'dsh', 'session-1'), ('test-host', 'dsh', 'session-1'),
                ('test-host', 'dsh', 'session-2'), ('test-host', 'other', 'session-3')])
        self.update(1, '/running')
        self.bridge.poll()
        source_button = next(b['callback_data'] for b in self.buttons(self.telegram.messages[-1])
                             if b['callback_data'] == 'running:sources')
        with patch('telegram_running.DSH_LEDGER', ledger), \
             patch('telegram_running.node_presence', return_value={'test-host': False}):
            self.callback(source_button)
        text = self.telegram.edits[-1]['text']
        self.assertIn('test-host', text)
        self.assertIn('累计 2 个会话', text)
        self.assertNotIn('other-host', text)
        self.assertIn('源端采集', text)
        self.assertIn(when(1700000000), text)
        self.assertIn('Oracle 收包', text)
        self.assertIn(when(1700010800), text)
        self.assertIn('Tailscale 节点离线', text)
        self.assertNotIn('Tailscale 节点在线', text)
        with patch('telegram_running.DSH_LEDGER', ledger), \
             patch('telegram_running.node_presence', return_value={}):
            self.callback(source_button)
        self.assertIn('状态未知', self.telegram.edits[-1]['text'])

    def test_sources_includes_heartbeat_only_host(self):
        ledger = Path(self.temp.name) / 'ledger.sqlite'
        with closing(sqlite3.connect(ledger)) as con, con:
            con.execute('CREATE TABLE packets(host TEXT, harness TEXT, captured INTEGER, received INTEGER)')
            con.execute('CREATE TABLE events(host TEXT, harness TEXT, session TEXT)')
            con.execute('CREATE TABLE ssh_heartbeats(host TEXT PRIMARY KEY, received INTEGER, destination TEXT, source TEXT)')
            con.execute('INSERT INTO ssh_heartbeats VALUES(?,?,?,?)',
                        ('MY_BEN', 1700010800000, '198.51.100.1', 'heartbeat'))
        with patch('telegram_running.DSH_LEDGER', ledger), \
             patch('telegram_running.node_presence', return_value={}):
            self.callback('running:sources')
        text = self.telegram.edits[-1]['text']
        self.assertIn('MY_BEN', text)
        self.assertIn('SSH', text)
        self.assertIn(when(1700010800), text)
        self.assertIn('198.51.100.1', text)
        self.assertNotIn('观测台账暂不可用', text)

    def test_missing_registry_is_reported(self):
        self.bridge.registry_paths['pm'] = Path(self.registries['pm'].db + '.missing')
        self.update(1, '/running')
        self.bridge.poll()
        text = self.telegram.messages[-1]['text']
        self.assertIn('pm', text.lower())
        self.assertTrue(any(word in text for word in ('不可用', '无法', '失败', 'unavailable')))


if __name__ == '__main__':
    unittest.main()
