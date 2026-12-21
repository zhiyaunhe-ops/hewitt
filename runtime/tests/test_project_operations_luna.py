"""Backend PM scheduling and Windows receipt contracts using local stores and stubs only."""
import json
import sys
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import project_node
import project_operations
import providers
from runtime import TaskError


class ProjectOperationsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.ops = project_operations.Operations(Path(self.temp.name) / 'pm.sqlite3')

    def tearDown(self):
        self.temp.cleanup()

    def node(self, ident, capabilities, *, slots=1, model=None, reasoning_effort=None,
             transport='local', platform='Linux', address=None):
        return self.ops.register_node({
            'id': ident, 'transport': transport, 'platform': platform, 'slots': slots,
            'capabilities': capabilities, 'provider_path': 'unused-provider.json',
            'provider': 'stub', 'enabled': True, 'model': model,
            'reasoning_effort': reasoning_effort, 'address': address,
        })

    @staticmethod
    def case(key, *, feature='forms', kind='configure', capabilities=None, seconds=60, depends_on=None):
        return {'key': key, 'title': key, 'work_kind': kind,
                'required_capabilities': capabilities or ['configure'], 'estimated_seconds': seconds,
                'estimate_basis': 'fixture estimate', 'feature': feature,
                'expected': 'configuration observed', 'knowledge_sources': ['ikm'],
                'depends_on': depends_on or []}

    def report_done(self, node_id, item, receipt, elapsed=30):
        return self.ops.report(node_id, item['id'], item['claim_token'], {
            'decision': 'done', 'evidence': {'summary': 'observed fixture', 'source': 'fixture source',
                'expected': {'value': 1}, 'observed': {'value': 1}},
        }, receipt, elapsed)

    def test_catalogue_dependencies_slots_capabilities_and_verification_profile(self):
        self.node('linux', ['configure'], slots=1)
        self.node('wrong-verify', ['verify'], model='gpt-6-astra', reasoning_effort='high')
        self.node('luna', ['verify'], model='gpt-6-luna', reasoning_effort='low')
        self.ops.catalogue('project', [
            {'key': 'forms', 'depends_on': [], 'source_refs': ['catalog:form-spec', 'catalog:tax-table'],
             'current_configuration': {'status': 'draft', 'version': 'v3'}, 'knowledge_status': 'work-in-progress', 'cases': [
                {**self.case('configure', seconds=60), 'source_refs': ['case:setup-note']},
                self.case('verify', kind='verify', capabilities=['verify'], seconds=30, depends_on=['configure']),
            ]},
        ])
        task = self.ops.plan('project', 'change-1', 'Forms change', 'Update form', ['forms'],
                             source_refs=['change:ticket-9'])
        items = {item['payload']['pm']['key'].split(':')[-1]: item for item in task['items']}
        configure, verify = items['configure'], items['verify']
        self.assertEqual(['catalog:form-spec', 'catalog:tax-table', 'case:setup-note', 'change:ticket-9'],
                         configure['payload']['pm']['source_refs'])
        self.assertEqual({'status': 'draft', 'version': 'v3'}, configure['payload']['pm']['known_configuration'])
        self.assertEqual('work-in-progress', configure['payload']['pm']['knowledge_status'])
        self.assertTrue(configure['key'].startswith('plan:'))
        self.assertEqual([configure['id']], verify['deps'])
        scheduled = {row['item_id']: row for row in self.ops.schedule('project')}
        self.assertEqual('linux', scheduled[configure['id']]['node_id'])
        self.assertEqual('luna', scheduled[verify['id']]['node_id'])
        self.assertGreaterEqual(scheduled[verify['id']]['start'], scheduled[configure['id']]['end'])
        self.assertIsNone(self.ops.claim('wrong-verify'))
        claimed = self.ops.claim('linux')
        self.assertEqual(configure['id'], claimed['item']['id'])
        self.assertIsNone(self.ops.claim('luna'), 'a case must wait for its prerequisite to complete')
        self.report_done('linux', claimed['item'], 'configure-result')
        verified = self.ops.claim('luna')
        self.assertEqual(verify['id'], verified['item']['id'])
        self.assertEqual({'model': 'gpt-6-luna', 'reasoning_effort': 'low'}, verified['execution_profile'])

    def test_slot_limit_estimate_learning_and_change_receipt_deduplication(self):
        self.node('config', ['configure'], slots=1)
        cases = [self.case('one', seconds=100), self.case('two', seconds=200, feature='forms')]
        first = self.ops.plan('project', 'change-1', 'Forms', 'Do work', ['forms'], cases)
        repeated = self.ops.plan('project', 'change-1', 'Forms', 'Do work', ['forms'])
        self.assertEqual(first['id'], repeated['id'])
        self.assertEqual(len(self.ops.store.list_tasks()), 1)
        assignments = {row['item_id']: row for row in self.ops.schedule('project')}
        self.assertEqual(100, assignments[first['items'][0]['id']]['estimate']['seconds'])
        claim = self.ops.claim('config')
        self.assertIsNotNone(claim)
        self.assertIsNone(self.ops.claim('config'), 'one running case consumes the single registered slot')
        saved = self.report_done('config', claim['item'], 'receipt-1', elapsed=40)
        duplicate = self.ops.report('config', claim['item']['id'], 'stale-token', {}, 'receipt-1', 999)
        self.assertEqual(saved, duplicate)
        self.assertEqual(2, len(self.ops.status('project')['items']))

        learned = self.ops.plan('project', 'change-2', 'Forms follow-up', 'Repeat config', ['forms'],
                                [self.case('again', seconds=100)])
        estimate = next(row for row in self.ops.schedule('project') if row['item_id'] == learned['items'][0]['id'])['estimate']
        self.assertEqual({'seconds': 40, 'basis': 'observed mean', 'samples': 1}, estimate)

    def test_consult_keeps_attempted_approaches_and_source_references(self):
        task = self.ops.consult('project', 'consult-1', 'Why does this mapping fail?',
                                ['Checked installed options', 'Compared current source fields'],
                                ['mail:msg-1', 'drive:file-2'], 120)
        work = task['items'][0]['payload']['pm']
        self.assertEqual('consult', work['work_kind'])
        self.assertEqual(['Checked installed options', 'Compared current source fields'], work['attempted'])
        self.assertEqual(['mail:msg-1', 'drive:file-2'], work['source_refs'])

    def test_execution_stub_receives_runtime_cli_for_current_database(self):
        node = self.node('local-runtime', ['configure'])
        self.ops.plan('project', 'runtime-cli', 'Runtime CLI', 'Use toolkit actions', [],
                      [self.case('runtime-cli-case')])
        captured = {}

        class Provider:
            name = 'stub'
            def run(_self, context, *_args, **_kwargs):
                captured.update(context)
                raise RuntimeError('stubbed provider; do not execute a real agent')

        with patch.object(project_operations, 'load_provider', return_value=Provider()):
            project_operations.execute(self.ops, node)

        argv = captured['runtime_cli']
        self.assertEqual(str(Path(self.ops.store.db).resolve()), str(Path(argv[argv.index('--db') + 1]).resolve()))
        self.assertEqual('app.py', Path(argv[1]).name)
        self.assertEqual('call', argv[-1])
        self.assertIn('runtime_cli', captured['runtime_instructions'])

    def test_verification_failure_preserves_case_and_adds_yonzone_research(self):
        self.node('verifier', ['verify', 'research'], model='gpt-6-luna', reasoning_effort='low')
        task = self.ops.plan('project', 'change-fail', 'Tax verification', 'Verify tax rule', [],
                             [self.case('verify-tax', kind='verify', capabilities=['verify'], seconds=45)])
        item = task['items'][0]
        claim = self.ops.claim('verifier')
        receipt = self.ops.report('verifier', item['id'], claim['item']['claim_token'],
                                  {'decision': 'failed', 'note': 'Expected tax code was absent',
                                   'checkpoint': {'observed': 'tax code absent'}}, 'failed-result', 20)
        self.assertEqual('failed', receipt['decision'])
        status = self.ops.status('project')
        original = next(row for row in status['items'] if row['id'] == item['id'])
        research = next(row for row in status['items'] if row['key'].startswith('diagnose:'))
        self.assertEqual('blocked', original['state'])
        self.assertEqual('verify', original['payload']['pm']['work_kind'])
        self.assertEqual('research', research['payload']['pm']['work_kind'])
        self.assertEqual(['yonzone', 'ikm'], research['payload']['pm']['knowledge_sources'])
        self.assertEqual(item['id'], research['payload']['pm']['original_item_id'])

    def test_email_wake_only_prepares_a_message(self):
        self.node('windows-mail', ['windows-config'], transport='email', platform='Windows',
                  address='taskbox@example.invalid')
        self.ops.plan('project', 'change-mail', 'Windows change', 'Configure local system', [],
                      [self.case('windows-step', capabilities=['windows-config'])])
        with patch.object(project_operations, 'urlopen') as send:
            prepared = self.ops.mail_request('windows-mail', 'http://127.0.0.1:9342')
        self.assertEqual('prepared', prepared['state'])
        self.assertEqual('claim', prepared['packet']['operation'])
        self.assertEqual('windows-mail', prepared['packet']['node_id'])
        self.assertIn('taskbox@example.invalid', prepared['mail'])
        send.assert_not_called()
        self.assertEqual([], self.ops.notifications())


class WindowsNodeReceiptTests(unittest.TestCase):
    setUp = ProjectOperationsTests.setUp
    tearDown = ProjectOperationsTests.tearDown
    node = ProjectOperationsTests.node
    case = staticmethod(ProjectOperationsTests.case)

    def test_local_node_reads_verified_recorder_run_and_rejects_reusing_it(self):
        self.node('windows-observer', ['browser'], slots=1, platform='Windows')
        task = self.ops.plan('project', 'browser-work', 'Inspect tax flow', 'Read its actual behavior', [], [
            self.case('browser-a', kind='configure', capabilities=['browser'], seconds=60),
            self.case('browser-b', kind='configure', capabilities=['browser'], seconds=60),
        ])
        first_id, second_id = [item['id'] for item in task['items']]
        run_id = str(uuid.uuid4())
        envelope = {'ok': True, 'data': {'memoryRunId': run_id, 'status': 'completed', 'pendingCommands': [],
            'feedbackRequired': False, 'feedback': {'outcome': 'succeeded', 'decision': 'confirmed',
                'evidenceCommandIds': ['cmd-1'], 'verification': {'commandId': 'cmd-1', 'path': 'invoice.taxCode', 'equals': 'TX-1'},
                'note': 'Observed verified tax code.'}}}

        class Response:
            def __enter__(self): return self
            def __exit__(self, *_args): return False
            def read(self): return json.dumps(envelope).encode()

        class Provider:
            cwd = Path(self.temp.name)
            def run(self, context, request_id, **_kwargs):
                source = Path(context['output_folder']) / 'verification-note.txt'
                source.write_text('Windows observation artifact', encoding='utf-8')
                return {'decision': 'done', 'bridge_url': 'http://127.0.0.1:9999', 'memory_run_id': run_id,
                    'checkpoint': {'deliveries': [{'title': 'Observation note', 'summary': 'Local evidence', 'path': str(source)}]}}

        calls = []
        provider_path = str(Path(self.temp.name) / 'provider.json')
        def central(_center, operation, arguments):
            calls.append((operation, arguments))
            if operation == 'claim': return self.ops.claim(arguments['node_id'])
            if operation == 'report': return self.ops.report(**arguments)
            if operation == 'task': return self.ops.task(arguments['action'], arguments['arguments'])
            raise AssertionError(operation)

        with patch.object(project_node, 'call', side_effect=central), \
             patch.object(project_node, 'load_provider', return_value=Provider()), \
             patch.object(project_node, 'urlopen', return_value=Response()):
            accepted = project_node.run('http://127.0.0.1:9342', 'windows-observer', provider_path)
            self.assertEqual('done', accepted['decision'])
            with self.assertRaisesRegex(TaskError, 'already credited'):
                project_node.run('http://127.0.0.1:9342', 'windows-observer', provider_path)

        task_state = self.ops.store.get_task(task['id'])
        states = {item['id']: item['state'] for item in task_state['items']}
        self.assertEqual('completed', states[first_id])
        self.assertEqual('running', states[second_id])
        self.assertEqual(2, len([call for call in calls if call[0] == 'claim']))
        saved = self.ops.store.get_task(task['id'])['items'][0]['checkpoint']['deliveries'][0]
        self.assertEqual('windows-observer', saved['source_host'])
        self.assertTrue(Path(saved['path']).is_relative_to(Path(task_state['output_folder'])))
        self.assertEqual('Windows observation artifact', Path(saved['path']).read_text(encoding='utf-8'))


class CodexProfileTests(unittest.TestCase):
    def test_execution_profile_is_passed_to_stubbed_cli_and_default_is_not_overridden(self):
        with tempfile.TemporaryDirectory() as temp:
            cwd = Path(temp) / 'cwd'; cwd.mkdir()
            provider = providers.CodexProvider({'executable': 'codex-stub', 'cwd': str(cwd),
                                                'artifact_dir': str(Path(temp) / 'artifacts')})
            commands = []
            def execute(command, directory, _metadata, _timeout, _on_tick, _on_event, _event_handler):
                commands.append(command)
                (directory / 'final.json').write_text(json.dumps({'decision': 'done', 'checkpoint_json': None,
                    'evidence_json': json.dumps({'summary': 'stub', 'source': 'fixture', 'expected': {'v': 1}, 'observed': {'v': 1}}),
                    'bridge_url': None, 'memory_run_id': None, 'wake_at': None, 'wait_for': None, 'failure_receipt_json': None, 'note': ''}))
            provider._execute = execute
            base = {'task': {'id': 'task'}, 'item': {'id': 'item', 'checkpoint': {}}}
            provider.run({**base, 'execution_profile': {'model': 'gpt-6-luna', 'reasoning_effort': 'low'}}, 'stub-luna')
            provider.run(base, 'stub-default')
            output = str(Path(temp) / 'central-task-output')
            write_provider = providers.CodexProvider({'executable': 'codex-stub', 'cwd': str(cwd),
                'artifact_dir': str(Path(temp) / 'write-artifacts'), 'sandbox': 'workspace-write'})
            write_provider._execute = execute
            write_provider.run({**base, 'output_folder': output}, 'stub-output')
            self.assertIn('--model', commands[0])
            self.assertEqual('gpt-6-luna', commands[0][commands[0].index('--model') + 1])
            self.assertIn('model_reasoning_effort="low"', commands[0])
            self.assertNotIn('--model', commands[1])
            self.assertNotIn('model_reasoning_effort=', ' '.join(commands[1]))
            self.assertEqual(output, commands[2][commands[2].index('--add-dir') + 1])
            self.assertNotIn('--add-dir', commands[1])


if __name__ == '__main__':
    unittest.main()
