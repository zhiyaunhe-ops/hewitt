"""Functional coverage for daily tool evaluation Telegram reports."""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import runtime
import telegram_eval
import telegram_hepc


class TelegramDouble:
    def __init__(self):
        self.messages = []
        self.edits = []

    def call(self, method, payload):
        if method == 'sendMessage':
            self.messages.append(payload)
            return {'message_id': len(self.messages)}
        if method == 'editMessageText':
            self.edits.append(payload)
            return {'message_id': payload['message_id']}
        raise AssertionError(method)


class EvalRelayTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.telegram = TelegramDouble()
        self.bridge = telegram_hepc.Bridge(runtime.Store(self.root / 'state.sqlite'),
                                           self.telegram, None, 42, 99)
        self.day = '2026-10-26'

    def tearDown(self):
        self.temp.cleanup()

    def report(self, calls, failures):
        report = {'date_hkt': self.day, 'generated_at_hkt': '2026-10-26T21:22:49+08:00',
                  'window': {'completeness': 'complete', 'mode': 'daily'},
                  'coverage': {'active_sessions': 2, 'total_calls': calls, 'primary_source': 'yonbuddy',
                               'unique_failing_calls': failures},
                  'skills': [], 'tool_calls': [],
                  'global_call_metrics': {'calls': calls, 'failures': failures, 'unknown': 1}}
        folder = self.root / self.day
        folder.mkdir(exist_ok=True)
        (folder / 'report.json').write_text(json.dumps(report), encoding='utf-8')

    def test_operational_tool_details_include_failure_evidence(self):
        self.report(10, 2)
        path = self.root / self.day / 'report.json'
        report = json.loads(path.read_text(encoding='utf-8'))
        report['operational'] = {'harnesses': [{'id': 'codex', 'tools': [
            {'name': 'shell', 'calls': 5, 'failures': 2, 'unknown': 1,
             'evidence': [{'status': 'failures', 'error_type': 'exit_error', 'call_id': 'call-123'}]}]}]}
        path.write_text(json.dumps(report), encoding='utf-8')
        self.relay()
        text = self.telegram.messages[0]['text']
        for item in ('codex', 'shell', '失败 2', '结果未知 1', 'exit_error', 'call-123'):
            self.assertIn(item, text)

    def relay(self):
        telegram_eval.relay(self.bridge, self.root, self.day)

    def test_missing_report_sends_nothing(self):
        self.relay()
        self.assertEqual([], self.telegram.messages)
        self.assertEqual([], self.telegram.edits)

    def test_report_is_deduplicated_and_changes_edit_original_card(self):
        self.report(10, 2)
        self.relay()
        self.assertEqual(1, len(self.telegram.messages))
        self.assertIn(self.day, self.telegram.messages[0]['text'])
        self.relay()
        self.assertEqual(1, len(self.telegram.messages))
        self.assertEqual([], self.telegram.edits)
        self.report(12, 3)
        self.relay()
        self.assertEqual(1, len(self.telegram.messages))
        self.assertEqual(1, len(self.telegram.edits))
        self.assertEqual(1, self.telegram.edits[0]['message_id'])
        self.assertIn('12', self.telegram.edits[0]['text'])
        self.relay()
        self.assertEqual(1, len(self.telegram.edits))


if __name__ == '__main__':
    unittest.main()
