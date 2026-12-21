"""Opt-in, two-turn real Codex supervision smoke in a fresh isolated workspace.

This test never opens the installed business ledger or starts YonCode. It uses
the installed Codex provider configuration unchanged except for the temporary
working directory and artifact directory. The model reviews local fixtures;
the real host independently verifies them and applies each original result.
"""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'runtime'))
sys.path.insert(0, str(ROOT / 'dsh'))

from providers import load_provider
from runtime import Store
from supervisor_dispatch import Coordinator
from supervisor_state import redact


def _json_write(path, value):
    path.write_text(json.dumps(redact(value), ensure_ascii=False, indent=2) + '\n', encoding='utf-8')


@unittest.skipUnless(os.environ.get('RUN_SUPERVISOR_CODEX_SMOKE') == '1',
                     'opt-in real Codex smoke; set RUN_SUPERVISOR_CODEX_SMOKE=1')
class RealCodexSupervisorSmoke(unittest.TestCase):
    def test_two_real_reviews_continue_without_another_user_prompt(self):
        config_name = os.environ.get('SUPERVISOR_CODEX_PROVIDER_CONFIG')
        output_name = os.environ.get('SUPERVISOR_CODEX_SMOKE_OUTPUT_DIR')
        self.assertTrue(config_name, 'SUPERVISOR_CODEX_PROVIDER_CONFIG must name the installed provider JSON')
        self.assertTrue(output_name, 'SUPERVISOR_CODEX_SMOKE_OUTPUT_DIR must name a persistent diagnostics directory')
        timeout = int(os.environ.get('SUPERVISOR_CODEX_SMOKE_TIMEOUT', '300'))
        self.assertTrue(30 <= timeout <= 600, 'Per-turn timeout must be between 30 and 600 seconds')
        config_path = Path(config_name).expanduser().resolve()
        config_before = config_path.read_bytes()
        installed = load_provider(config_path)
        self.assertEqual('codex', installed.config.get('type'), 'A command fixture cannot satisfy the real-model smoke')
        output = Path(output_name).expanduser().resolve()
        output.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).astimezone(timezone(timedelta(hours=7))).strftime('%Y%m%dT%H%M%S')
        run_root = Path(tempfile.mkdtemp(prefix='supervisor-codex-' + stamp + '-', dir=output))
        workspace = run_root / 'isolated fixture workspace'
        workspace.mkdir()
        subprocess.run(['git', 'init', str(workspace)], check=True, capture_output=True, timeout=15)
        db = run_root / 'isolated-ledger.sqlite3'
        artifacts = run_root / 'provider-artifacts'
        report_path = run_root / 'supervisor-codex-smoke.json'
        provider_config = {**installed.config, 'cwd': str(workspace), 'artifact_dir': str(artifacts)}
        self.assertEqual({'cwd', 'artifact_dir'},
                         {key for key in provider_config if provider_config.get(key) != installed.config.get(key)},
                         'Only isolated output paths may differ from installed provider policy')
        store = Store(db)
        originals, fixtures, task_ids = [], {}, []
        coordinator = None
        passed, failure = False, None
        observed_statuses = []

        def collect():
            with store.tx() as con:
                items = [dict(row) for row in con.execute(
                    'SELECT id,task_id,key,state,attempt,payload,checkpoint,evidence FROM items ORDER BY rowid')]
                jobs = [store._public_supervision_job(row) for row in con.execute(
                    'SELECT * FROM supervisor_handoffs ORDER BY created,rowid')]
                events = [dict(row) for row in con.execute(
                    "SELECT seq,task_id,item_id,action,data,at FROM events WHERE action LIKE 'supervis%' ORDER BY seq")]
                yoncode_attempts = con.execute("SELECT COUNT(*) FROM attempts WHERE provider='yoncode'").fetchone()[0]
                slots = con.execute("SELECT COUNT(*) FROM provider_slots WHERE state<>'released'").fetchone()[0]
            for item in items:
                for field in ('payload', 'checkpoint', 'evidence'):
                    item[field] = json.loads(item[field]) if item[field] else None
            for event in events:
                event['data'] = json.loads(event['data'])
            runs = []
            for path in sorted(artifacts.glob('*/run.json')) if artifacts.exists() else []:
                raw = json.loads(path.read_text(encoding='utf-8-sig'))
                # No raw provider config, environment, stdout, stderr or claim
                # capabilities are included in the shareable report.
                runs.append({key: raw.get(key) for key in (
                    'provider', 'provider_type', 'request_id', 'status', 'process_id',
                    'provider_session_id', 'returncode', 'started_at', 'finished_at', 'artifact_dir')})
            return {'items': items, 'handoffs': jobs, 'events': events, 'runs': runs,
                    'yoncode_attempts': yoncode_attempts, 'occupied_yoncode_slots': slots}

        try:
            # The fixture producer is explicit test setup, not a fabricated
            # DeepSeek/YonCode provider run. Only the supervisor below is real.
            for number in range(2):
                name = 'review-fixture-' + str(number + 1) + '.json'
                marker = hashlib.sha256((str(run_root) + name).encode()).hexdigest()[:20]
                value = {'fixture': number + 1, 'marker': marker, 'value': 17 + number}
                path = workspace / name
                path.write_text(json.dumps(value, sort_keys=True) + '\n', encoding='utf-8')
                path.chmod(0o444)
                fixtures[path] = hashlib.sha256(path.read_bytes()).hexdigest()
                goal = (
                    'This is an isolated scheduler acceptance test. Independently read only the local file '
                    + str(path) + ' and compare its entire JSON object to ' + json.dumps(value) + '. '
                    'The test fixture producer already wrote it; no real lower-model execution is claimed. '
                    'Use only local read commands within this fixture workspace. Do not use MCP, browser, '
                    'web search, network tools, connected services or business systems. Do not change files, '
                    'configuration, validators or any database. The host already configured an independent '
                    'json_file validator. If the actual file matches, return supervision action verified '
                    'with evidence.source equal to this exact file path and actual matching expected/observed '
                    'objects. Give a concise explanation of what you read. The host alone completes the '
                    'existing original; do not ask the user for input or create further work.'
                )
                task = store.create_task('Local supervisor smoke ' + str(number + 1), goal)
                task_ids.append(task['id'])
                item = store.add_item(task['id'], 'read-fixture', 'Verify existing local fixture',
                                      payload={'brief': goal, 'criteria': 'Entire JSON object matches ' + json.dumps(value)})
                store.set_validator(item['id'], {'type': 'json_file', 'path': str(path), 'expected': value})
                claim = store.claim(task['id'], 'isolated fixture producer', item_key=item['key'])
                handoff = {
                    'goal': goal, 'acceptance': 'Read the exact existing file and compare its full typed JSON object',
                    'actions_taken': [{'action': 'Create isolated test fixture', 'result': str(path)}],
                    'evidence': [{'source': str(path), 'summary': 'Host fixture exists; independent model review still pending'}],
                    'current_state': {'file': str(path), 'sha256': fixtures[path]},
                    'blockers': ['A separate model has not yet inspected this fixture'],
                    'why_escalate': 'Exercise automatic advanced-model verification of the original task',
                    'questions': ['Does the actual file satisfy the original exact acceptance criterion?'],
                    'next_action': 'Read the named file and return the typed verified decision if it matches',
                }
                store.checkpoint(item['id'], claim['claim_token'], {'receipt': {'handoff': handoff}})
                store.abandon(item['id'], claim['claim_token'], handoff['why_escalate'])
                originals.append({'id': item['id'], 'task_id': task['id'], 'key': item['key'], 'attempt': claim['attempt']})

            cfg = {'db': str(db), 'workspace': str(workspace), 'queue': task_ids[0],
                   'supervisor': {'enabled': True, 'task_ids': task_ids, 'provider_config': provider_config,
                                  'timeout': timeout, 'scan_interval': 0.2, 'lease_seconds': 300,
                                  'heartbeat_seconds': 15}}
            coordinator = Coordinator(cfg, store)
            deadline = time.monotonic() + 2 * timeout + 30
            last_status = None
            while time.monotonic() < deadline:
                coordinator.tick()
                status = coordinator.status()
                if status != last_status:
                    observed_statuses.append(status)
                    last_status = status
                state = collect()
                if all(item['state'] == 'completed' for item in state['items']):
                    break
                # This is a bounded acceptance run, not permission to hide a
                # failed turn behind unlimited provider retries.
                if any(job['execution_count'] > 1 for job in state['handoffs']):
                    self.fail('The same handoff retried; inspect the retained first result before another smoke')
                if any(job['state'] in ('needs_human', 'unknown', 'waiting') for job in state['handoffs']):
                    self.fail('A real-model handoff did not continue automatically: ' + json.dumps(status))
                time.sleep(0.2)
            self.assertTrue(coordinator.close(timeout=10), 'The real provider has not finished its terminal receipt')
            state = collect()
            self.assertEqual(2, len(state['items']))
            self.assertTrue(all(item['state'] == 'completed' for item in state['items']), state['items'])
            self.assertEqual(originals, [{key: item[key] for key in ('id', 'task_id', 'key', 'attempt')}
                                         for item in state['items']])
            self.assertEqual(2, len(state['handoffs']))
            self.assertTrue(all(job['state'] == 'resolved' and job['disposition'] == 'completed'
                                and job['execution_count'] == 1 for job in state['handoffs']))
            self.assertEqual(2, len(state['runs']))
            self.assertEqual(2, len({run['request_id'] for run in state['runs']}))
            self.assertEqual(2, len({run['provider_session_id'] for run in state['runs']}))
            for run in state['runs']:
                self.assertEqual('codex', run['provider_type'])
                self.assertEqual('finished', run['status'])
                self.assertEqual(0, run['returncode'])
                self.assertIsInstance(run['process_id'], int)
                self.assertGreater(run['process_id'], 0)
                self.assertTrue(run['provider_session_id'])
            for job in state['handoffs']:
                self.assertTrue(job['provider_started'] and job['provider_terminal'])
                self.assertTrue(job['packet']['already_done']['checkpoint']['receipt']['handoff']['why_escalate'])
                self.assertEqual(job['item_id'], job['packet']['original']['item_id'])
            self.assertEqual(0, state['yoncode_attempts'])
            self.assertEqual(0, state['occupied_yoncode_slots'])
            self.assertEqual(config_before, config_path.read_bytes(), 'Installed provider configuration changed')
            for path, digest in fixtures.items():
                self.assertEqual(digest, hashlib.sha256(path.read_bytes()).hexdigest(), 'The review modified its fixture')
            # Restarting the host scan must not invent another task or model run.
            replay = Coordinator(cfg, store)
            try:
                for _ in range(3):
                    self.assertFalse(replay.tick())
                    time.sleep(0.25)
            finally:
                replay.close(timeout=10, cancel=True)
            self.assertEqual(2, len(collect()['runs']))
            passed = True
        except Exception as error:
            failure = {'type': type(error).__name__, 'message': str(error)}
            raise
        finally:
            if coordinator is not None:
                coordinator.close(timeout=10, cancel=not passed)
            report = {'passed': passed, 'failure': failure, 'test': 'two-real-codex-supervisor-reviews',
                      'observed_at': datetime.now(timezone(timedelta(hours=7))).isoformat(timespec='seconds'),
                      'fixture_producer': 'test host; no lower-model execution asserted',
                      'provider': 'installed Codex configuration; no model or permission override',
                      'config_path': str(config_path), 'isolated_workspace': str(workspace),
                      'isolated_ledger': str(db), 'report_path': str(report_path),
                      'originals': originals, 'coordinator_states': observed_statuses,
                      'scope': 'local fixture review only; no live ledger and no YonCode execution'}
            try:
                report.update(collect())
            except Exception as capture_error:
                report['capture_error'] = str(capture_error)
            _json_write(report_path, report)
            print('Supervisor Codex smoke report: ' + str(report_path), flush=True)


if __name__ == '__main__':
    unittest.main()
