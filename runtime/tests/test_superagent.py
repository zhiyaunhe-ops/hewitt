"""Local HTTP and process integration tests for the autonomous request/result loop."""
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from runtime import TaskError
from pilot_store import PilotStore as Store
from github_source import GitHubSource, JsonAPI, NetworkError, deliver_once, github_token
from router_model import ChatRouter, load_router, route_once
from providers import load_provider, ProviderError
from superagent import Service

ROOT = Path(__file__).resolve().parents[1]


def issue(number=1, body='/yonclaw fix the fixture', actor='alice'):
    return {'id': number, 'number': number, 'title': 'Fixture ' + str(number), 'body': body,
            'user': {'login': actor, 'type': 'User'}}


def comment(ident, actor='alice', body='additional context', number=1):
    return {'id': ident, 'body': body, 'user': {'login': actor, 'type': 'User'},
            'issue_url': 'https://api.github.com/repos/o/r/issues/' + str(number)}


class Handler(BaseHTTPRequestHandler):
    def reply(self, value, status=200):
        raw = json.dumps(value).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        state = self.server.state
        path = urlparse(self.path).path
        state['gets'].append(self.path)
        if path == '/user':
            return self.reply({'login': state.get('identity', 'agent')})
        if path == '/repos/o/r/issues':
            return self.reply(state['issues'])
        if path == '/repos/o/r/issues/comments':
            return self.reply(state['comments'], 500 if state.get('fail_poll') else 200)
        if path.startswith('/repos/o/r/issues/') and path.endswith('/comments'):
            if state.get('fail_lookup'):
                return self.reply({}, 500)
            number = path.split('/')[-2]
            return self.reply([c for c in state['comments'] if c['issue_url'].endswith('/' + number)])
        self.reply({}, 404)

    def do_POST(self):
        value = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        state = self.server.state
        if self.path == '/chat/completions':
            state['models'].append(value)
            context = json.loads(value['messages'][1]['content'])
            hook = state.get('model_hook')
            if hook:
                hook()
            decision = {'decision': 'accept', 'title': 'Fix fixture', 'scope': 'Fix only this local fixture and verify the result',
                        'task_id': None, 'matched_rules': [], 'note': 'Explicit request from the configured actor'}
            if 'decision' in state:
                decision = state['decision']
            state['contexts'].append(context)
            return self.reply({'choices': [{'message': {'content': json.dumps(decision)}}]})
        if self.path.startswith('/repos/o/r/issues/') and self.path.endswith('/comments'):
            number = int(self.path.split('/')[-2])
            saved = comment(1000 + len(state['posts']), 'agent', value['body'], number)
            state['comments'].append(saved)
            state['posts'].append(saved)
            if state.pop('lose_ack', False):
                self.connection.shutdown(socket.SHUT_RDWR)
                self.connection.close()
                return
            return self.reply(saved, 201)
        self.reply({}, 404)

    def log_message(self, *_):
        pass


class LoopTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = Store(self.root / 'tasks.db')
        self.store.configure_source('github:o/r', ['alice'], mode='off')
        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.server.state = {'issues': [], 'comments': [], 'gets': [], 'posts': [], 'models': [], 'contexts': []}
        self.state = self.server.state
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.close_server)
        self.url = 'http://127.0.0.1:' + str(self.server.server_port)
        self.source = GitHubSource({'repository': 'o/r', 'agent_login': 'agent', 'api_url': self.url,
                                    'start_at': '2000-01-01T00:00:00Z'}, api=JsonAPI(self.url, 'test-github-token', timeout=2))
        self.env = patch.dict(os.environ, {'TEST_ROUTER_KEY': 'test-model-token'})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.router = ChatRouter({'base_url': self.url, 'model': 'local-test-model', 'token_env': 'TEST_ROUTER_KEY', 'timeout': 2})
        self.provider_config = {'type': 'command', 'command': [sys.executable, str(ROOT / 'tests/fixtures/provider_stub.py')],
                                'workspace_root': str(self.root / 'work'), 'artifact_dir': str(self.root / 'runs')}

    def close_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(3)

    def service(self, **kwargs):
        return Service(self.store, self.source, self.router, lambda: load_provider(self.provider_config),
                       poll=.01, concurrency=2, delivery_enabled=True, **kwargs)

    def accepted(self):
        self.state['issues'] = [issue()]
        self.source.poll(self.store)
        return route_once(self.store, self.router, self.source.source)

    def retry_now(self):
        with self.store.tx() as con:
            con.execute('UPDATE reply_outbox SET next_at=0,lease_until=0')
            con.execute('UPDATE router_jobs SET next_at=0,lease_until=0')

    def test_real_http_model_command_worker_and_delivery_then_idle(self):
        legacy = self.store.create_task('unrelated local work', 'must stay untouched')
        self.store.add_item(legacy['id'], 'local', 'local')
        self.store.configure_task(legacy['id'])
        self.state['issues'] = [issue(1), issue(2)]
        result = self.service().once()
        self.assertEqual(result['intake']['ingested'], 2)
        self.assertEqual(len(result['workers']), 2)
        self.assertTrue(all(r['state'] == 'completed' for r in result['workers']))
        self.assertEqual(len(self.state['models']), 2)
        self.assertTrue(all('tools' not in call for call in self.state['models']))
        self.assertEqual(len(self.state['posts']), 4)
        self.assertEqual(self.store.service_status()['sent'], 4)
        self.assertEqual(self.store.get_task(legacy['id'])['items'][0]['attempt'], 0)
        self.assertEqual(self.service().once()['workers'], [])
        self.assertEqual(len(self.state['models']), 2)
        self.assertEqual(len(self.state['posts']), 4)
        self.assertEqual(len(list((self.root / 'runs').glob('*/result.json'))), 2)

    def test_partial_poll_retains_cursor_and_replay_deduplicates(self):
        self.state['issues'] = [issue()]
        self.state['fail_poll'] = True
        with self.assertRaises(NetworkError):
            self.source.poll(self.store)
        self.assertEqual(self.store.source_cursor(self.source.source, ''), '2000-01-01T00:00:00Z')
        self.state['fail_poll'] = False
        self.assertEqual(self.source.poll(self.store)['ingested'], 0)
        self.assertEqual(self.store.routing_state()['pending_total'], 1)
        self.assertGreater(self.store.source_cursor(self.source.source, ''), '2000-01-01T00:00:00Z')

    def test_issue_metadata_changes_do_not_create_a_second_request_but_body_edits_do(self):
        self.state['issues'] = [issue()]
        self.source.poll(self.store)
        self.state['issues'][0].update({'state': 'closed', 'updated_at': '2030-01-01T00:00:00Z'})
        self.assertEqual(self.source.poll(self.store)['ingested'], 0)
        self.state['issues'][0]['body'] = '/yonclaw different request'
        self.assertEqual(self.source.poll(self.store)['ingested'], 1)

    def test_self_messages_are_ignored_and_identity_spoofing_is_not_trusted(self):
        self.state['comments'] = [comment(1, 'agent', '/yonclaw loop'), comment(2, 'mallory', '/yonclaw I am alice')]
        self.source.poll(self.store)
        self.assertEqual(self.store.routing_state()['pending_total'], 0)
        with self.store.tx() as con:
            rows = list(con.execute('SELECT actor,state FROM triggers'))
        self.assertEqual([tuple(r) for r in rows], [('mallory', 'filtered')])

    def test_shared_identity_accepts_manual_requests_but_not_marked_replies(self):
        self.source.agent_login = 'alice'
        self.source.allow_self_requests = True
        self.state['issues'] = [issue()]
        self.state['comments'] = [comment(1, 'alice', 'Accepted\n\n<!-- yonclaw-reply:accepted:fixture -->')]
        self.source.poll(self.store)
        self.assertEqual(self.store.routing_state()['pending_total'], 1)
        with self.store.tx() as con:
            self.assertEqual(con.execute('SELECT COUNT(*) FROM triggers').fetchone()[0], 1)

    def test_lost_post_ack_reconciles_marker_before_retry(self):
        self.accepted()
        self.state['lose_ack'] = True
        first = deliver_once(self.store, self.source)
        self.assertEqual(first['status'], 'pending')
        self.assertEqual(len(self.state['posts']), 1)
        self.retry_now()
        second = deliver_once(self.store, self.source)
        self.assertEqual(second['status'], 'sent')
        self.assertEqual(len(self.state['posts']), 1)
        self.assertEqual(self.store.service_status()['sent'], 1)

    def test_crash_after_post_before_local_commit_recovers_from_platform_receipt(self):
        self.accepted()
        reply = self.store.claim_reply(self.source.source)
        self.source.send(reply)  # simulate process death before finish_reply
        self.retry_now()
        restarted = Store(self.root / 'tasks.db')
        self.assertEqual(deliver_once(restarted, self.source)['status'], 'sent')
        self.assertEqual(len(self.state['posts']), 1)

    def test_failed_receipt_lookup_never_blindly_posts_and_error_hides_credentials(self):
        self.accepted()
        self.state['fail_lookup'] = True
        result = deliver_once(self.store, self.source)
        self.assertEqual(result['status'], 'pending')
        self.assertEqual(self.state['posts'], [])
        self.assertNotIn('test-github-token', json.dumps(self.store.service_status()))

    def test_wrong_token_identity_cannot_post(self):
        self.accepted()
        self.state['identity'] = 'someone-else'
        self.assertEqual(deliver_once(self.store, self.source)['status'], 'pending')
        self.assertEqual(self.state['posts'], [])

    def test_outbox_lease_fences_senders_and_preserves_ack_before_result(self):
        result = self.service()
        self.state['issues'] = [issue()]
        result.delivery_enabled = False
        result.once()
        ack = self.store.claim_reply(self.source.source)
        self.assertTrue(ack['id'].startswith('accepted:'))
        self.assertIsNone(self.store.claim_reply(self.source.source))
        self.store.finish_reply(ack['id'], ack['token'], remote_id=10)
        final = self.store.claim_reply(self.source.source)
        self.assertTrue(final['id'].startswith('report:'))
        with self.assertRaises(TaskError):
            self.store.finish_reply(final['id'], 'old-token', remote_id=11)

    def test_policy_change_during_model_call_rejects_old_response(self):
        self.state['issues'] = [issue()]
        self.source.poll(self.store)
        self.state['model_hook'] = lambda: self.store.configure_source(self.source.source, [], mode='off')
        result = route_once(self.store, self.router, self.source.source)
        self.assertEqual(result['outcome'], 'retry')
        self.assertEqual(self.store.list_tasks(), [])
        self.assertEqual(self.store.routing_state()['pending_total'], 0)

    def test_router_invalid_fields_are_retried_without_partial_work(self):
        self.state['issues'] = [issue()]
        self.state['decision'] = {'decision': 'accept', 'routing_token': 'forged'}
        self.source.poll(self.store)
        result = route_once(self.store, self.router, self.source.source)
        self.assertEqual(result['outcome'], 'retry')
        self.assertEqual(self.store.list_tasks(), [])
        self.assertEqual(self.store.service_status()['routing_errors'][0]['attempts'], 1)
        self.assertIsNone(route_once(self.store, self.router, self.source.source))

    def test_router_expired_lease_cannot_apply_a_model_response(self):
        self.state['issues'] = [issue()]
        self.source.poll(self.store)
        old = self.store.claim_routing(self.source.source)
        self.assertIsNone(self.store.claim_routing(self.source.source))
        self.retry_now()
        new = self.store.claim_routing(self.source.source)
        with self.assertRaises(TaskError):
            self.store.route_trigger(old['trigger']['id'], 'accept', 'late', 1, title='old', scope='old', routing_token=old['token'])
        self.assertNotEqual(old['token'], new['token'])
        self.assertEqual(self.store.list_tasks(), [])

    def test_blocked_worker_sends_one_attention_notice_not_completion(self):
        self.provider_config['env'] = {'YONCLAW_PROVIDER_MODE': 'blocked-with-receipt'}
        self.state['issues'] = [issue()]
        result = self.service().once()
        self.assertEqual(result['workers'][0]['state'], 'blocked')
        self.assertEqual(len(self.state['posts']), 2)
        self.assertTrue(self.state['posts'][1]['body'].startswith('需要你处理'))
        self.service().once()
        self.assertEqual(len(self.state['posts']), 2)

    def test_waiting_worker_resumes_on_context_without_new_model_routing(self):
        self.provider_config['env'] = {'YONCLAW_PROVIDER_MODE': 'wait'}
        self.state['issues'] = [issue()]
        first = self.service().once()
        self.assertEqual(first['workers'][0]['state'], 'waiting')
        # Match the event type used by subscribed source delivery.
        item = self.store.get_task(first['routing'][0]['task_id'])['items'][0]
        with self.store.tx() as con:
            con.execute("UPDATE item_waits SET wait_for='thread_context' WHERE item_id=?", (item['id'],))
        self.provider_config.pop('env')
        self.state['comments'].append(comment(9, body='the external result is ready'))
        second = self.service().once()
        self.assertEqual(second['workers'][0]['state'], 'completed')
        self.assertEqual(len(self.state['models']), 1)
        self.assertEqual(len(self.state['posts']), 2)

    def test_continuous_service_routes_new_work_while_a_worker_is_busy(self):
        busy, release, stop = threading.Event(), threading.Event(), threading.Event()
        failures = []

        class Provider:
            name = 'blocking-fixture'

            def run(self, context, request_id, **kwargs):
                busy.set()
                release.wait(5)
                return {'decision': 'wait', 'wait_for': 'thread_context', 'note': 'waiting'}

        self.state['issues'] = [issue()]
        service = Service(self.store, self.source, self.router, Provider, concurrency=1, poll=.01)

        def run():
            try:
                service.run(lambda _: None, stop)
            except BaseException as error:
                failures.append(error)

        thread = threading.Thread(target=run)
        thread.start()
        try:
            self.assertTrue(busy.wait(4))
            self.state['issues'].append(issue(2))
            deadline = time.monotonic() + 4
            while len(self.store.list_tasks()) < 2 and time.monotonic() < deadline:
                time.sleep(.02)
            self.assertEqual(len(self.store.list_tasks()), 2)
            self.assertTrue(any(t['state'] == 'running' for t in self.store.list_tasks()))
        finally:
            stop.set()
            release.set()
            thread.join(6)
        self.assertFalse(thread.is_alive())
        self.assertEqual(failures, [])

    def test_command_router_runs_as_real_process_with_durable_input_artifact(self):
        self.state['issues'] = [issue()]
        self.source.poll(self.store)
        router = load_router({'type': 'command', 'command': [sys.executable, '-c',
            'import json,sys;c=json.load(sys.stdin);print(json.dumps(dict(decision="ignore",note="fixture",title=None,scope=None,task_id=None,matched_rules=[])))'],
            'artifact_dir': str(self.root / 'routing-artifacts')})
        self.assertEqual(route_once(self.store, router, self.source.source)['outcome'], 'ignore')
        self.assertEqual(len(list((self.root / 'routing-artifacts').glob('*/context.json'))), 1)
        run = next((self.root / 'routing-artifacts').glob('*/run.json'))
        self.assertEqual(json.loads(run.read_text())['status'], 'finished')
        self.assertEqual(json.loads(run.with_name('result.json').read_text())['decision'], 'ignore')

    def test_service_cli_uses_config_relative_provider_and_bootstraps_policy_once(self):
        config = self.root / 'service.json'
        worker = self.root / 'worker.json'
        worker.write_text(json.dumps(self.provider_config))
        config.write_text(json.dumps({'github': {'repository': 'o/r', 'agent_login': 'agent', 'api_url': self.url,
            'start_at': '2000-01-01T00:00:00Z'}, 'policy': {'allowed': ['alice'], 'mode': 'off'},
            'router': {'type': 'chat', 'base_url': self.url, 'model': 'fixture', 'token_env': 'TEST_ROUTER_KEY'},
            'worker_provider': 'worker.json'}))
        self.state['issues'] = [issue()]
        db = self.root / 'cli.db'
        proc = subprocess.run([sys.executable, str(ROOT / 'superagent.py'), '--db', str(db),
            '--config', str(config), '--once'], text=True, capture_output=True, timeout=15)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(Store(db).list_tasks()[0]['state'], 'completed')
        self.assertEqual(self.state['posts'], [])  # delivery defaults off
        changed = Store(db)
        changed.configure_source(self.source.source, ['operator'], mode='off')
        check = subprocess.run([sys.executable, str(ROOT / 'superagent.py'), '--db', str(db),
            '--config', str(config), '--check'], text=True, capture_output=True, timeout=10)
        self.assertEqual(check.returncode, 0, check.stderr)
        self.assertEqual(changed.routing_state()['policies'][0]['allowed'], ['operator'])


class PagingAndWorktreeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def test_router_output_budget_is_validated_before_network_access(self):
        with self.assertRaises(ValueError):
            load_router({'type': 'chat', 'base_url': 'https://example.test', 'model': 'fixture', 'max_tokens': 0})

    def test_gh_credential_bridge_captures_without_exposing_token_in_arguments(self):
        with patch('github_source.subprocess.run', return_value=subprocess.CompletedProcess([], 0, 'fixture-token\n', '')) as run:
            self.assertEqual(github_token({'credential_provider': 'gh'}), 'fixture-token')
        self.assertEqual(run.call_args.args[0], ['gh', 'auth', 'token', '--hostname', 'github.com'])
        self.assertTrue(run.call_args.kwargs['capture_output'])

    def test_gh_credentials_cannot_be_forwarded_to_another_endpoint(self):
        with patch('github_source.subprocess.run') as run:
            with self.assertRaises(ValueError):
                github_token({'credential_provider': 'gh', 'api_url': 'https://example.test'})
            run.assert_not_called()

    def test_gh_credential_failure_does_not_echo_cli_output(self):
        with patch('github_source.subprocess.run', return_value=subprocess.CompletedProcess([], 1, '', 'sensitive fixture diagnostic')):
            with self.assertRaises(NetworkError) as error:
                github_token({'credential_provider': 'gh'})
        self.assertNotIn('sensitive', str(error.exception))

    def test_pagination_limit_retains_cursor_and_next_poll_recovers_late_page(self):
        class API:
            token = 'fake'
            timeout = 1

            def request(self, path, **kwargs):
                parsed = urlparse(path)
                if parsed.path.endswith('/comments'):
                    return []
                page = int(parse_qs(parsed.query)['page'][0])
                return [issue(n) for n in range(1, 101)] if page == 1 else [issue(101)]

        store = Store(self.root / 'state.db')
        store.configure_source('github:o/r', ['alice'])
        source = GitHubSource({'repository': 'o/r', 'agent_login': 'agent', 'max_pages': 1,
                               'start_at': '2000-01-01T00:00:00Z'}, API())
        with self.assertRaises(NetworkError):
            source.poll(store)
        self.assertEqual(store.source_cursor(source.source, ''), '2000-01-01T00:00:00Z')
        source.max_pages = 2
        self.assertEqual(source.poll(store)['ingested'], 1)
        self.assertEqual(store.routing_state()['pending_total'], 101)

    def test_worktree_is_reused_without_resetting_local_changes(self):
        repo = self.root / 'repo'
        repo.mkdir()

        def git(*args):
            return subprocess.check_output(['git', '-C', str(repo), *args], stderr=subprocess.STDOUT).decode().strip()

        git('init', '-q')
        (repo / 'base.txt').write_text('baseline')
        git('add', '.')
        git('-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.test', 'commit', '-qm', 'baseline')
        provider = load_provider({'type': 'command', 'command': [sys.executable, '-c', 'pass'],
            'repository_path': str(repo), 'workspace_root': str(self.root / 'work')})
        first = provider.for_task('ticket-1')
        self.assertEqual((first.cwd / 'base.txt').read_text(), 'baseline')
        (first.cwd / 'base.txt').write_text('in progress')
        second = provider.for_task('ticket-1')
        self.assertEqual(second.cwd, first.cwd)
        self.assertEqual((second.cwd / 'base.txt').read_text(), 'in progress')
        other = provider.for_task('ticket-2')
        self.assertEqual((other.cwd / 'base.txt').read_text(), 'baseline')
        self.assertEqual((repo / 'base.txt').read_text(), 'baseline')

    def test_existing_directory_is_never_overwritten_by_worktree_preparation(self):
        root = self.root / 'work' / 'ticket'
        root.mkdir(parents=True)
        (root / 'keep.txt').write_text('keep')
        provider = load_provider({'type': 'command', 'command': ['unused'],
            'repository_path': str(self.root), 'workspace_root': str(self.root / 'work')})
        with self.assertRaises(ProviderError):
            provider.for_task('ticket')
        self.assertEqual((root / 'keep.txt').read_text(), 'keep')


if __name__ == '__main__':
    unittest.main()
