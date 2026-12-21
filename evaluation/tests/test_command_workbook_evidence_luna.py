"""Keep command envelopes, nested process exits and workbook receipts distinct."""
import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from operational import command_output, runtime_workbook_checks  # noqa: E402


class CommandWorkbookEvidenceTests(unittest.TestCase):
    def test_outer_success_does_not_hide_export_exit_when_followup_check_passes(self):
        checked = {'passed': True, 'output_sha256': 'A' * 64, 'changed_cells_by_sheet': {'Sheet1': 2}}
        event = {'text': [
            {'type': 'input_text', 'text': 'Script completed\nWall time: 0.1 seconds\nOutput:\n'},
            {'type': 'input_text', 'text': json.dumps({'exit_code': 0, 'output':
                'Artifact Tool exit code -1073740791 after export. Checking workbook separately.\n'
                + json.dumps(checked) + '\n'})},
        ]}
        result = command_output(event)
        self.assertEqual('succeeded', result['outer_status'])
        self.assertEqual([{'source': 'exec_command', 'exit_code': 0},
                          {'source': 'artifact_tool', 'exit_code': -1073740791}], result['processes'])
        self.assertEqual([{'status': 'reported_passed', 'sha256': 'a' * 64}], result['artifact_checks'])

    def test_unverified_export_text_remains_unknown_and_failed_receipt_is_preserved(self):
        no_check = command_output({'text': [
            {'text': 'Script completed\nWall time: 0.1 seconds\nOutput:\n'},
            {'text': json.dumps({'exit_code': 0, 'output': 'Artifact Tool exit code -1 after export.\n'})},
        ]})
        self.assertEqual('succeeded', no_check['outer_status'])
        self.assertEqual([], no_check['artifact_checks'])

        failed = command_output({'text': [
            {'text': 'Script completed\nOutput:\n'},
            {'text': json.dumps({'exit_code': 0, 'output':
                'Artifact Tool exit code 0 after export.\n'
                + json.dumps({'passed': False, 'output_sha256': 'b' * 64})})},
        ]})
        self.assertEqual('reported_failed', failed['artifact_checks'][0]['status'])

    def test_running_wrapper_is_unknown_even_with_a_nested_zero_exit(self):
        result = command_output({'text': [
            {'text': 'Script running with cell ID 42\n'},
            {'text': json.dumps({'exit_code': 0, 'output': 'workbook checked'})},
        ]})
        self.assertEqual('unknown', result['outer_status'])

    def test_batched_export_check_is_matched_by_chunk_id(self):
        records = [
            {'exit_code': 0, 'chunk_id': 'failed-export',
             'output': 'Artifact Tool exit code -1 after export.\n'},
            {'exit_code': 0, 'chunk_id': 'checked-export',
             'output': 'Artifact Tool exit code 0 after export.\n'
                       + json.dumps({'passed': True, 'output_sha256': 'c' * 64})},
        ]
        result = command_output({'text': 'Script completed\nOutput:\n' + json.dumps(records)})
        exporter_checks = {process.get('chunk_id'): [check for check in result['artifact_checks']
            if check.get('chunk_id') == process.get('chunk_id')]
            for process in result['processes'] if process['source'] == 'artifact_tool'}
        self.assertEqual([], exporter_checks['failed-export'])
        self.assertEqual('reported_passed', exporter_checks['checked-export'][0]['status'])

    def test_only_independent_configured_task_verification_counts_as_workbook_readback(self):
        call = {'name': 'mcp__yonclaw_tasks__task_verify_item', 'namespace': ''}
        check = {'type': 'xlsx_range', 'source': 'D:/out.xlsx', 'sheet': 'Summary', 'range': 'A1:B2',
                 'artifact_status': 'valid', 'next_action': 'keep'}
        output = {'content': [{'type': 'text', 'text': json.dumps({'configured': True,
            'evidence': {'source': 'independent item validators', 'checks': [check]}})}]}
        checks = runtime_workbook_checks(call, {'text': json.dumps(output)})
        self.assertEqual([{'source': 'D:/out.xlsx', 'sheet': 'Summary', 'range': 'A1:B2',
                           'status': 'valid', 'next_action': 'keep'}], checks)

        unconfigured = {'content': [{'type': 'text', 'text': json.dumps({'configured': False,
            'evidence': {'source': 'independent item validators', 'checks': [check]}})}]}
        self.assertEqual([], runtime_workbook_checks(call, {'text': json.dumps(unconfigured)}))
        self.assertEqual([], runtime_workbook_checks({'name': 'exec_command', 'namespace': ''},
                                                       {'text': json.dumps(output)}))
        self.assertEqual([], runtime_workbook_checks(call, {'text': json.dumps(output), 'is_error': True}))


if __name__ == '__main__':
    unittest.main()
