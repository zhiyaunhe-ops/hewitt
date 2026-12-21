"""Functional coverage for refreshable multi-host Telegram status cards."""
import sqlite3
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import test_telegram_hepc as helpers
import telegram_hepc


class TelegramStatusTests(unittest.TestCase):
    setUp = helpers.TelegramHepcTests.setUp
    tearDown = helpers.TelegramHepcTests.tearDown
    update = helpers.TelegramHepcTests.update

    def make_ledger(self):
        self.ledger = Path(self.temp.name) / 'ledger.sqlite'
        now = int(time.time() * 1000)
        with closing(sqlite3.connect(self.ledger)) as con, con:
            con.execute('CREATE TABLE packets(host TEXT, harness TEXT, captured INTEGER, received INTEGER)')
            con.execute('CREATE TABLE events(host TEXT, harness TEXT, session TEXT)')
            con.execute('CREATE TABLE ssh_heartbeats(host TEXT PRIMARY KEY, received INTEGER, destination TEXT, source TEXT)')
            con.execute('INSERT INTO packets VALUES(?,?,?,?)', ('PacketHost', 'dsh', now, now))
            con.execute('INSERT INTO ssh_heartbeats VALUES(?,?,?,?)',
                        ('Marionette', now, '198.51.100.1', 'heartbeat'))
        self.ledger_patch = patch('telegram_running.DSH_LEDGER', self.ledger)
        self.presence_patch = patch('telegram_running.node_presence', return_value={})
        self.ledger_patch.start()
        self.presence_patch.start()
        self.addCleanup(self.ledger_patch.stop)
        self.addCleanup(self.presence_patch.stop)

    def test_status_sources_lookup_unknown_and_new_host(self):
        self.make_ledger()
        self.update(1, '/hepc')
        self.bridge.poll()
        task_id = self.store.list_tasks()[0]['id']
        order = self.mailbox.orders[0]
        self.mailbox.inbox = [{'uid': 1, 'message_id': '<result@example.test>', 'report': {
            'request_id': order['request_id'], 'hostname': 'WORKER-PC',
            'repository': order['repository'], 'git_head': 'a' * 40,
            'files': [{'path': path, 'present': True} for path in order['files']]}}]
        self.bridge.collect()
        self.update(2, '/status')
        self.bridge.poll()
        text = self.telegram.messages[-1]['text']
        for host in ('PacketHost', 'Marionette', 'WORKER-PC'):
            self.assertIn(host, text)
        self.update(3, '/status mArIoNeTtE')
        self.bridge.poll()
        text = self.telegram.messages[-1]['text']
        self.assertIn('Marionette', text)
        self.assertNotIn('PacketHost', text)
        self.assertNotIn('WORKER-PC', text)
        self.assertIn('SSH', text)
        self.assertNotIn('盘点', text)
        self.update(4, '/status WORKER-PC')
        self.bridge.poll()
        inventory = self.telegram.messages[-1]['text']
        self.assertIn('WORKER-PC', inventory)
        self.assertIn('盘点', inventory)
        self.assertNotIn('198.51.100.1', inventory)
        self.update(5, '/status no-such-device')
        self.bridge.poll()
        self.assertTrue(any(word in self.telegram.messages[-1]['text'] for word in ('没有', '未找到', '未知', '找不到', '尚未收到')))
        self.update(6, '/status ' + task_id[:8])
        self.bridge.poll()
        self.assertIn(task_id, self.telegram.messages[-1]['text'])
        with closing(sqlite3.connect(self.ledger)) as con, con:
            con.execute('INSERT INTO ssh_heartbeats VALUES(?,?,?,?)',
                        ('NewDevice', int(time.time() * 1000), '198.51.100.2', 'heartbeat'))
        self.update(7, '/status NewDevice')
        self.bridge.poll()
        self.assertIn('NewDevice', self.telegram.messages[-1]['text'])

    def test_refresh_updates_original_cards_deduplicates_and_resumes_after_restart(self):
        self.make_ledger()
        self.update(1, '/status')
        self.update(2, '/status marionette')
        self.bridge.poll()
        ids = list(range(1, len(self.telegram.messages) + 1))
        self.assertEqual(2, len(ids))
        self.bridge.refresh_status()
        self.assertEqual([], self.telegram.edits)
        with closing(sqlite3.connect(self.ledger)) as con, con:
            con.execute("UPDATE ssh_heartbeats SET destination='198.51.100.9', received=received+1000 WHERE host='Marionette'")
        self.bridge.refresh_status()
        self.assertEqual([ids[-1]], [edit['message_id'] for edit in self.telegram.edits])
        self.assertTrue(all('198.51.100.9' in edit['text'] for edit in self.telegram.edits))
        count = len(self.telegram.edits)
        self.bridge.refresh_status()
        self.assertEqual(count, len(self.telegram.edits))
        self.bridge = telegram_hepc.Bridge(self.store, self.telegram, self.mailbox, 42, 99, supervisor=self.supervisor)
        self.bridge.refresh_status()
        self.assertEqual(count, len(self.telegram.edits))
        with closing(sqlite3.connect(self.ledger)) as con, con:
            con.execute("UPDATE ssh_heartbeats SET destination='198.51.100.10', received=received+1000 WHERE host='Marionette'")
        self.bridge.refresh_status()
        self.assertEqual([ids[-1]], [edit['message_id'] for edit in self.telegram.edits[count:]])
        self.assertTrue(all('198.51.100.10' in edit['text'] for edit in self.telegram.edits[count:]))


if __name__ == '__main__':
    unittest.main()
