"""Native Windows writer contention around one already returned synthetic ACP turn."""
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import unittest
from unittest.mock import patch

import bridge
import test_dsh_recovery_continuation as fixture


class PostturnReceiptTests(unittest.TestCase):
    setUp = fixture.RecoveryContinuationTests.setUp
    unsafe = fixture.RecoveryContinuationTests.unsafe
    current = fixture.RecoveryContinuationTests.current
    request = fixture.RecoveryContinuationTests.request
    submit = fixture.RecoveryContinuationTests.submit
    claim_request = fixture.RecoveryContinuationTests.claim_request
    fake_workspace = fixture.RecoveryContinuationTests.fake_workspace
    add_competitor = fixture.RecoveryContinuationTests.add_competitor
    previous = fixture.RecoveryContinuationTests.previous
    proof = fixture.RecoveryContinuationTests.proof

    def test_native_writer_during_evidence_or_checkpoint_keeps_one_original_return(self):
        for index, (target, sustained) in enumerate((('record_attempt_evidence', False),
                  ('checkpoint', False), ('record_attempt_evidence', True), ('checkpoint', True))):
            with self.subTest(target=target, sustained=sustained):
                if index:
                    self.setUp()
                item = self.unsafe()
                competitor = self.add_competitor()
                self.submit(item)
                claim = self.claim_request()
                db = str(self.store.db)
                code = ("import sqlite3,sys; c=sqlite3.connect(sys.argv[1]); sys.stdin.readline(); "
                        "c.execute('BEGIN IMMEDIATE'); c.execute('UPDATE tasks SET goal=goal WHERE id=?',(sys.argv[2],)); "
                        "print('held',flush=True); sys.stdin.readline(); c.commit(); c.close()")
                with subprocess.Popen([sys.executable, '-B', '-c', code, db, self.task_id],
                                      stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as child:
                    original = getattr(self.store, target)
                    connect = sqlite3.connect
                    is_busy = bridge._sqlite_busy
                    held = False
                    calls = 0
                    busy_count = 0
                    def release():
                        nonlocal held
                        if held:
                            child.stdin.write('release\n'); child.stdin.flush()
                            self.assertEqual(0, child.wait(timeout=5)); held = False
                    def hook(*args, **kwargs):
                        nonlocal held, calls
                        if target == 'checkpoint' and 'receipt' not in args[2]:
                            return original(*args, **kwargs)
                        calls += 1
                        if calls == 1:
                            child.stdin.write('hold\n'); child.stdin.flush()
                            self.assertEqual('held', child.stdout.readline().strip())
                            held = True
                            # The actual board snapshot runs while a separate writer
                            # owns RESERVED and this receipt write is about to wait.
                            out = bridge._public_board_initial_snapshot(self.store, {}, 'SAMPLE')
                            self.assertEqual(4, len(out))
                        return original(*args, **kwargs)
                    def bounded(path, *args, **kwargs):
                        if held and str(path).partition('?')[0] in (db, Path(db).resolve().as_uri()) and kwargs.get('timeout') == 15:
                            kwargs['timeout'] = .04
                        return connect(path, *args, **kwargs)
                    def record_busy(error):
                        nonlocal busy_count
                        hit = is_busy(error)
                        if held and hit:
                            busy_count += 1
                            if not sustained:
                                release()
                        return hit
                    outcome = {'key': item['key'], 'outcome': 'observed',
                               'evidence': {'summary': 'Synthetic typed receipt', 'source': 'synthetic.json',
                                            'expected': 17, 'observed': 17, 'api_key': 'synthetic-do-not-copy'}}
                    try:
                        with patch.object(self.store, target, side_effect=hook), \
                             patch.object(sqlite3, 'connect', side_effect=bounded), \
                             patch.object(bridge, '_sqlite_busy', side_effect=record_busy), self.fake_workspace(item, result=outcome) as sdk:
                            bridge.run_item(self.store, self.cfg, claim)
                    finally:
                        release()
                        if child.poll() is None:
                            child.stdin.close(); child.wait(timeout=5)
                self.assertEqual(1, len(sdk))
                self.assertEqual(2, calls)
                self.assertEqual(2 if sustained else 1, busy_count)
                self.assertIsNone(self.store.claim(competitor, 'old unknown effects remain protected'))
                attempt = self.store.list_attempts(self.task_id)[0]
                folder = Path(attempt['detail']['artifact_dir'])
                journal = json.loads((folder / 'returned-receipt.json').read_text(encoding='utf8'))
                self.assertTrue(journal['observation_only'])
                self.assertEqual((attempt['id'], item['id'], 2),
                                 (journal['request_id'], journal['item_id'], journal['generation']))
                self.assertEqual([{'delivery_index': 0, 'outcome': 'observed'}], journal['deliveries'])
                self.assertNotIn('synthetic-do-not-copy', (folder / 'returned-receipt.json').read_text(encoding='utf8'))
                self.assertFalse((folder / 'result.json').exists())
                inspected = self.store.inspect_attempt(attempt['id'])
                self.assertEqual('unknown', inspected['certainty'])
                self.assertEqual(journal, inspected['return_observation'])
                run = json.loads((folder / 'run.json').read_text(encoding='utf8'))
                if sustained:
                    self.assertEqual('unconfirmed', run['return_recording'])
                    self.assertEqual('attempt_evidence' if target.startswith('record') else target, run['return_stage'])
                    self.assertNotIn('receipt', self.current(item)['checkpoint'])
                else:
                    self.assertNotIn('return_recording', run)
                    self.assertEqual('observed', self.current(item)['checkpoint']['receipt']['results'][0]['outcome'])
                    self.assertEqual('needs_verification', self.current(item)['state'])

    def test_actual_filesystem_denial_sidecar_optional_and_pointer_not_required(self):
        for index, target in enumerate(('sidecar_healthy', 'sidecar_busy', 'run_pointer_busy')):
            with self.subTest(target=target):
                if index:
                    self.setUp()
                item = self.unsafe()
                competitor = self.add_competitor()
                self.submit(item)
                claim = self.claim_request()
                db = str(self.store.db)
                writer = sqlite3.connect(db, isolation_level=None)
                write = bridge._write_json
                checkpoint = self.store.checkpoint
                connect = sqlite3.connect
                held = False
                denied = []
                def deny_output(path, data):
                    if (path.name == 'returned-receipt.json' and target != 'run_pointer_busy') or (
                            path.name == 'run.json' and target == 'run_pointer_busy' and data.get('return_recording') == 'unconfirmed'):
                        if path.is_file():
                            path.rename(path.with_suffix('.previous'))
                        path.mkdir()
                        try:
                            return write(path, data)
                        except OSError as error:
                            denied.append((path, error.errno))
                            raise
                    return write(path, data)
                def lock_checkpoint(*args):
                    nonlocal held
                    if target != 'sidecar_healthy' and 'receipt' in args[2] and not held:
                        writer.execute('BEGIN IMMEDIATE')
                        held = True
                    return checkpoint(*args)
                def bounded(path, *args, **kwargs):
                    if held and str(path).partition('?')[0] in (db, Path(db).resolve().as_uri()) and kwargs.get('timeout') == 15:
                        kwargs['timeout'] = .04
                    return connect(path, *args, **kwargs)
                marker = 'synthetic-refresh-token-must-not-leave-transcript'
                result = {'key': item['key'], 'outcome': 'observed', 'evidence':
                          {'summary': marker, 'source': 'synthetic.json', 'expected': 17, 'observed': 17}}
                try:
                    with patch.object(sqlite3, 'connect', side_effect=bounded), \
                         patch.object(bridge, '_write_json', side_effect=deny_output), \
                         patch.object(self.store, 'checkpoint', side_effect=lock_checkpoint), self.fake_workspace(item, result=result) as sdk:
                        bridge.run_item(self.store, self.cfg, claim)
                finally:
                    writer.close()
                self.assertEqual(1, len(sdk))
                self.assertEqual(1, len(denied))
                attempt = self.store.list_attempts(self.task_id)[0]
                path = Path(attempt['detail']['artifact_dir'])
                self.assertIsNone(self.store.claim(competitor, 'old unknown effect remains protected'))
                # Any optional artifact and failed atomic replacement temp copy
                # carry only allowlisted data, not evidence prose or error text.
                for f in path.glob('returned-receipt.json*'):
                    if f.is_file():
                        self.assertNotIn(marker, f.read_text(encoding='utf8'))
                cp = self.current(item)['checkpoint']
                if target == 'sidecar_healthy':
                    self.assertEqual('observed', cp['receipt']['results'][0]['outcome'])
                else:
                    self.assertNotIn('receipt', cp)
                # Normal inspect must not compete for a writer reservation.
                from contextlib import closing
                with closing(sqlite3.connect(db, isolation_level=None)) as blocker:
                    blocker.execute('BEGIN IMMEDIATE')
                    inspection = self.store.inspect_attempt(attempt['id'])
                self.assertEqual('unknown', inspection['certainty'])
                self.assertEqual(target == 'run_pointer_busy', 'return_observation' in inspection)
                self.assertFalse((path / 'result.json').exists())

    def test_malformed_key_or_valid_evidence_prose_not_copied(self):
        for index, malformed in enumerate((False, True)):
            if index:
                self.setUp()
            item = self.unsafe(); self.submit(item); claim = self.claim_request()
            needle = 'synthetic-refresh-token-must-not-enter-index'
            result = {'key': needle if malformed else item['key'], 'outcome': 'observed', 'evidence':
                      {'summary': needle, 'source': 'synthetic.json', 'expected': 17, 'observed': 17}}
            with self.fake_workspace(item, result=result) as sdk:
                bridge.run_item(self.store, self.cfg, claim)
            self.assertEqual(1, len(sdk))
            attempt = self.store.list_attempts(self.task_id)[0]
            p = Path(attempt['detail']['artifact_dir']) / 'returned-receipt.json'
            text = p.read_text(encoding='utf8')
            self.assertNotIn(needle, text)
            self.assertEqual('rejected' if malformed else 'valid', json.loads(text)['validation'])
            payload = json.loads(text); payload['generation'] += 1
            p.write_text(json.dumps(payload), encoding='utf8')
            inspection = self.store.inspect_attempt(attempt['id'])
            self.assertNotIn('return_observation', inspection)
            self.assertEqual('unknown', inspection['certainty'])
            # Below byte cap but deeper than the native JSON parser limit.
            n = sys.getrecursionlimit() + 100
            p.write_text('{"entry":' + '[' * n + '0' + ']' * n + '}', encoding='utf8')
            inspection = self.store.inspect_attempt(attempt['id'])
            self.assertNotIn('return_observation', inspection)
            self.assertEqual('unknown', inspection['certainty'])


if __name__ == '__main__':
    unittest.main()
