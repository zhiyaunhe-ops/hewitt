"""Receipt classification must not alter generic call outcomes or denominators."""
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import eval_runner  # noqa: E402
from operational import build_operational, coordination_evidence, receipt_output  # noqa: E402


HKT = timezone(timedelta(hours=8))
START = datetime(2026, 11, 17, tzinfo=HKT)
END = START + timedelta(days=1)


class CoordinationReceiptUnitTests(unittest.TestCase):
    def test_native_output_shapes_classify_receipt_without_scoring_task_outcome(self):
        self.assertEqual('confirmed_ack', receipt_output('spawn_agent', {'text': '{"task_name":"/root/x"}'}))
        self.assertEqual('confirmed_ack', receipt_output('list_agents', {'text': '{"agents":[{"agent_name":"/root/x","agent_status":"running"}]}'}))
        self.assertEqual('confirmed_ack', receipt_output('interrupt_agent', {'text': '{"previous_status":"running"}'}))
        self.assertEqual('confirmed_ack', receipt_output('wait_agent', {'text': '{"timed_out":false,"message":"Wait completed."}'}))
        self.assertEqual('wait_timeout', receipt_output('wait_agent', {'text': '{"timed_out":true,"message":"Wait timed out."}'}))
        self.assertEqual('aborted_before_dispatch', receipt_output('list_agents', {'text': 'aborted before dispatch'}))
        self.assertEqual('transport_failure', receipt_output('send_message', {'text': '{"error":{"code":-32602,"message":"Invalid params"}}'}))
        self.assertEqual('transport_failure', receipt_output('list_agents', {'text': 'failed to parse function arguments: missing argument'}))
        self.assertEqual('unknown', receipt_output('send_message', {'text': '', 'output_present': False}))
        self.assertEqual('unknown', receipt_output('send_message', {'text': 'unstructured success-looking text'}))

    def test_empty_send_ack_requires_matching_interaction_event(self):
        empty = {'receipt_outputs': [('empty_interaction', 3)]}
        self.assertEqual({'coordination_receipt': 'unknown', 'receipt_line': 3}, coordination_evidence(empty))
        matched = {'receipt_outputs': [('empty_interaction', 3)], 'interaction_line': 4}
        self.assertEqual({'coordination_receipt': 'confirmed_ack', 'receipt_line': 4}, coordination_evidence(matched))

    def test_receipt_counts_are_additive_and_generic_metrics_are_unchanged(self):
        raw_calls = [
            {'name': 'send_message', 'namespace': 'collaboration', 'args_hash': 'a', 'status': 'unknown',
             'error_type': None, 'has_output': True, 'duration_ms': 10, 'start': 1, 'file': 'x', 'line': 2, 'call_id': 'c1',
             'coordination_receipt': 'confirmed_ack', 'receipt_line': 4},
            {'name': 'wait_agent', 'namespace': 'collaboration', 'args_hash': 'b', 'status': 'unknown',
             'error_type': None, 'has_output': True, 'duration_ms': 10, 'start': 2, 'file': 'x', 'line': 5, 'call_id': 'c2',
             'coordination_receipt': 'wait_timeout', 'receipt_line': 6},
            {'name': 'exec', 'namespace': '', 'args_hash': 'c', 'status': 'failures',
             'error_type': 'fixture.error', 'has_output': True, 'duration_ms': 10, 'start': 3, 'file': 'x', 'line': 7, 'call_id': 'c3'},
        ]
        result = build_operational([{'source_id': 'codex', 'session_id': 's1', 'role': 'secondary',
                                     'skills': [], 'tool_calls': raw_calls}], [], eval_runner.call_metrics)
        harness = result['harnesses'][0]
        self.assertEqual({'calls': 2, 'confirmed_ack': 1, 'wait_timeout': 1,
                          'aborted_before_dispatch': 0, 'unknown': 0, 'transport_failure': 0},
                         harness['coordination_receipts'])
        self.assertEqual((3, 1, 2), (harness['metrics']['calls'], harness['metrics']['failures'], harness['metrics']['unknown']))
        self.assertEqual(3, len(result['observed_tool_calls']))

    def test_old_cached_reports_are_explicitly_unavailable_not_zero_receipts(self):
        report = {'date_hkt': '2026-11-17', 'generated_at_hkt': 'fixture', 'window': {},
                  'coverage': {'active_sessions': 0, 'files_scanned': 0, 'parse_errors': 0,
                               'timestamp_gaps': 0, 'primary_source': 'yonbuddy',
                               'secondary_active_sessions': 0, 'secondary_total_calls': 0, 'sources': [],
                               'read_errors': [], 'unparsed_rows': 0, 'ignored_rows': 0,
                               'discovered_log_roots': [], 'total_calls': 0, 'unique_failing_calls': 0},
                  'skills': [], 'repositories': [], 'excluded': [], 'global_call_metrics': {}, 'limitations': [],
                  'operational': {'harnesses': []}}
        rendered = eval_runner.markdown(report)
        self.assertIn('predates receipt tracking', rendered)
        current_zero = {**report, 'operational': {'coordination_receipt_version': 1, 'harnesses': []}}
        self.assertIn('No active harness sessions', eval_runner.markdown(current_zero))


class CoordinationReceiptParserTests(unittest.TestCase):
    def _analyze(self, name, namespace, output, *, include_output=True, activity=None):
        rows = [
            {'timestamp': '2026-11-17T10:00:00+08:00', 'type': 'session_meta',
             'payload': {'id': 'physical-session'}},
            {'timestamp': '2026-11-17T10:00:01+08:00', 'type': 'response_item', 'payload': {
                'type': 'function_call', 'call_id': 'call-1', 'name': name, 'namespace': namespace, 'arguments': '{}'}},
        ]
        if include_output:
            payload = {'type': 'function_call_output', 'call_id': 'call-1'}
            if output is not None:
                payload['output'] = output
            rows.append({'timestamp': '2026-11-17T10:00:02+08:00', 'type': 'response_item', 'payload': payload})
        if activity is not None:
            rows.append({'timestamp': '2026-11-17T10:00:03+08:00', 'type': 'event_msg', 'payload': {
                'type': 'item_completed', 'item': activity}})
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'session.jsonl'
            path.write_text(''.join(json.dumps(row) + '\n' for row in rows), encoding='utf-8')
            result = eval_runner.analyze_file(path, [], START, END)
        return result['tool_calls'][0]

    def test_empty_send_requires_same_call_id_completed_activity(self):
        call = self._analyze('send_message', 'collaboration', '', activity={
            'type': 'SubAgentActivity', 'kind': 'interacted', 'id': 'call-1', 'agent_thread_id': 'child-1'})
        self.assertEqual(('confirmed_ack', 4), (call['coordination_receipt'], call['receipt_line']))
        missing = self._analyze('send_message', 'collaboration', '')
        self.assertEqual(('unknown', 3), (missing['coordination_receipt'], missing['receipt_line']))
        wrong_id = self._analyze('send_message', 'collaboration', '', activity={
            'type': 'SubAgentActivity', 'kind': 'interacted', 'id': 'other-call', 'agent_path': '/root/x'})
        self.assertEqual('unknown', wrong_id['coordination_receipt'])

    def test_missing_output_is_unknown_and_noncollaboration_call_gets_no_receipt(self):
        missing = self._analyze('send_message', 'collaboration', None, include_output=False)
        self.assertEqual(('unknown', None), (missing['coordination_receipt'], missing['receipt_line']))
        native = self._analyze('exec', '', 'Script completed')
        self.assertNotIn('coordination_receipt', native)

    def test_wait_abort_and_rpc_error_keep_their_receipt_line(self):
        timeout = self._analyze('wait_agent', 'collaboration', '{"timed_out":true,"message":"Wait timed out."}')
        self.assertEqual(('wait_timeout', 3), (timeout['coordination_receipt'], timeout['receipt_line']))
        aborted = self._analyze('list_agents', 'collaboration', 'aborted before dispatch')
        self.assertEqual('aborted_before_dispatch', aborted['coordination_receipt'])
        failed = self._analyze('send_message', 'collaboration', '{"error":{"code":-32602,"message":"bad params"}}')
        self.assertEqual('transport_failure', failed['coordination_receipt'])


if __name__ == '__main__':
    unittest.main()
