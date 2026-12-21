"""Focused checks for auditable legacy output-directory records."""
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from runtime import Store, TaskError  # noqa: E402
import workbench as workbench_module  # noqa: E402
from workbench import Workbench  # noqa: E402


class LegacyOutputHistoryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.store = Store(self.root / 'tasks.sqlite3')
        self.task = self.store.create_task('Legacy outputs', 'Review old directories')
        self.task_id = self.task['id']
        self.item = self.store.add_item(self.task_id, 'evidence', 'Review source files',
                                        payload={'archive_root': str(self.root / 'legacy')})
        self.primary_before = self.task['output_folder']

    def tearDown(self):
        self.temp.cleanup()

    def source(self, source, pointer, recorded_path, resolved_path, base_dir=None):
        result = {'source': source, 'pointer': pointer, 'recorded_path': recorded_path,
                  'resolved_path': str(Path(resolved_path).resolve())}
        if base_dir is not None:
            result['base_dir'] = str(Path(base_dir).resolve())
        return result

    def test_valid_goal_item_and_event_locators_link_real_directories_without_moving_primary(self):
        legacy = self.root / 'legacy'
        deliverables = legacy / 'deliverables'
        evidence = legacy / 'evidence'
        deliverables.mkdir(parents=True)
        evidence.mkdir(parents=True)
        report = deliverables / 'report.md'
        source_copy = evidence / 'source.xlsx'
        report.write_text('reviewed report', encoding='utf-8')
        source_copy.write_text('reviewed source', encoding='utf-8')
        with self.store.tx() as con:
            con.execute('UPDATE tasks SET goal=? WHERE id=?',
                        (f'Prior delivery folder: {deliverables}', self.task_id))
            con.execute('UPDATE items SET checkpoint=? WHERE id=?',
                        (json.dumps({'deliveries': [{'path': 'report.md'}]}), self.item['id']))
            self.store.event(con, self.task_id, self.item['id'], 'legacy_reference',
                             {'source_file': str(source_copy)})
            event_seq = con.execute('SELECT MAX(seq) FROM events WHERE task_id=? AND action=?',
                                    (self.task_id, 'legacy_reference')).fetchone()[0]

        # Claiming makes state/owner preservation observable; the directory audit must remain read-only.
        claim = self.store.claim(self.task_id, 'legacy-audit-test')
        before = self.store.get_task(self.task_id)
        directories = [
            {'path': str(deliverables), 'role': 'deliverable', 'sources': [
                self.source(f'tasks:{self.task_id}:goal', '', str(deliverables), deliverables),
                self.source(f'items:{self.item["id"]}:checkpoint', '/deliveries/0/path', 'report.md',
                            report, base_dir=deliverables),
            ]},
            {'path': str(evidence), 'role': 'evidence', 'sources': [
                self.source(f'events:{event_seq}:data', '/source_file', str(source_copy), source_copy),
            ]},
        ]
        result = self.store.call('record_output_history', {'task_id': self.task_id, 'directories': directories,
            'unresolved': [], 'note': 'Verified from saved task records.'})
        record = result['output_history']
        after = self.store.get_task(self.task_id)

        self.assertEqual('linked', record['status'])
        self.assertFalse(record['needs_attention'])
        self.assertEqual([str(deliverables), str(evidence)], [entry['path'] for entry in record['directories']])
        self.assertEqual(self.primary_before, after['output_folder'])
        live_before = before['items'][0]
        live_after = after['items'][0]
        self.assertEqual((live_before['state'], live_before['worker'], live_before['attempt'], live_before['claim_token']),
                         (live_after['state'], live_after['worker'], live_after['attempt'], live_after['claim_token']))
        self.assertEqual(claim['claim_token'], live_after['claim_token'])
        self.assertEqual(record, after['output_history'])

    def test_relative_source_must_resolve_exactly_from_declared_base_within_folder(self):
        folder = self.root / 'old-files'
        folder.mkdir()
        file = folder / 'final.pdf'
        file.write_bytes(b'pdf fixture')
        with self.store.tx() as con:
            con.execute('UPDATE items SET checkpoint=? WHERE id=?',
                        (json.dumps({'result_path': 'final.pdf'}), self.item['id']))
        source = self.source(f'items:{self.item["id"]}:checkpoint', '/result_path', 'final.pdf', file, folder)
        valid = {'path': str(folder), 'role': 'deliverable', 'sources': [source]}
        record = self.store.record_output_history(self.task_id, [valid], unresolved=[])['output_history']
        self.assertEqual('linked', record['status'])

        outside = self.root / 'outside.pdf'
        outside.write_bytes(b'outside')
        bad = {'path': str(folder), 'role': 'deliverable', 'sources': [
            self.source(f'items:{self.item["id"]}:checkpoint', '/result_path', 'final.pdf', outside, folder)]}
        with self.assertRaises(TaskError):
            self.store.record_output_history(self.task_id, [bad], unresolved=[])

    def test_foreign_source_and_mismatched_recorded_value_are_rejected(self):
        other = self.store.create_task('Other task', 'Do not borrow provenance')
        folder = self.root / 'real-folder'
        folder.mkdir()
        file = folder / 'result.txt'
        file.write_text('real', encoding='utf-8')
        with self.store.tx() as con:
            con.execute('UPDATE items SET checkpoint=? WHERE id=?',
                        (json.dumps({'path': str(file)}), self.item['id']))
        foreign = {'path': str(folder), 'role': 'deliverable', 'sources': [
            self.source(f'items:{other["id"]}:checkpoint', '/path', str(file), file)]}
        with self.assertRaises(TaskError):
            self.store.record_output_history(self.task_id, [foreign], unresolved=[])
        mismatched = {'path': str(folder), 'role': 'deliverable', 'sources': [
            self.source(f'items:{self.item["id"]}:checkpoint', '/path', str(self.root / 'wrong.txt'), file)]}
        with self.assertRaises(TaskError):
            self.store.record_output_history(self.task_id, [mismatched], unresolved=[])
        self.assertIsNone(self.store.get_task(self.task_id).get('output_history'))

    def test_explicit_unresolved_paths_are_persisted_idempotently_without_creating_directories(self):
        missing = self.root / 'old-laptop' / 'deliverables'
        unresolved = [{'path': str(missing), 'reason': 'Source mentions the former folder; it is absent here.'}]
        first = self.store.record_output_history(self.task_id, [], unresolved=unresolved,
                                                 note='One path needs the original workstation.')['output_history']
        with self.store.tx() as con:
            saved = dict(con.execute('SELECT record,reviewed_at FROM task_output_history WHERE task_id=?',
                                     (self.task_id,)).fetchone())
        second = self.store.record_output_history(self.task_id, [], unresolved=unresolved,
                                                  note='One path needs the original workstation.')['output_history']
        with self.store.tx() as con:
            saved_again = dict(con.execute('SELECT record,reviewed_at FROM task_output_history WHERE task_id=?',
                                           (self.task_id,)).fetchone())
        self.assertEqual('missing', first['status'])
        self.assertTrue(first['needs_attention'])
        self.assertEqual('missing', second['status'])
        self.assertEqual(first, second)
        self.assertEqual(saved, saved_again)
        self.assertFalse(missing.exists(), 'history review must never create a missing historical directory')

    def test_previously_linked_directory_becoming_unavailable_is_flagged_without_recreating_it(self):
        folder = self.root / 'remove-after-review'
        folder.mkdir()
        proof = folder / 'prior.txt'
        proof.write_text('seen', encoding='utf-8')
        with self.store.tx() as con:
            con.execute('UPDATE items SET checkpoint=? WHERE id=?',
                        (json.dumps({'path': str(proof)}), self.item['id']))
        directories = [{'path': str(folder), 'role': 'evidence', 'sources': [
            self.source(f'items:{self.item["id"]}:checkpoint', '/path', str(proof), proof)]}]
        saved = self.store.record_output_history(self.task_id, directories, unresolved=[])['output_history']
        self.assertEqual('linked', saved['status'])
        shutil.rmtree(folder)

        current = self.store.get_task(self.task_id)['output_history']
        self.assertEqual('linked', current['status'], 'the original audit record should remain intact')
        self.assertFalse(current['directories'][0]['available'])
        self.assertTrue(current['needs_attention'])
        self.assertFalse(folder.exists(), 'reading an old record must not create its missing path again')

    def test_partial_status_and_existing_primary_are_preserved(self):
        folder = self.root / 'old-deliveries'
        folder.mkdir()
        file = folder / 'actual.txt'
        file.write_text('valid', encoding='utf-8')
        with self.store.tx() as con:
            con.execute('UPDATE items SET checkpoint=? WHERE id=?',
                        (json.dumps({'path': str(file)}), self.item['id']))
        directories = [{'path': str(folder), 'role': 'deliverable', 'sources': [
            self.source(f'items:{self.item["id"]}:checkpoint', '/path', str(file), file)]}]
        unresolved = [{'path': str(self.root / 'offline' / 'archive'), 'reason': 'Original volume not connected.'}]
        record = self.store.record_output_history(self.task_id, directories, unresolved=unresolved)['output_history']
        current = self.store.get_task(self.task_id)
        self.assertEqual('partial', record['status'])
        self.assertTrue(record['needs_attention'])
        self.assertEqual(self.primary_before, current['output_folder'])

    def test_history_directory_can_be_opened_without_changing_primary_path(self):
        folder = self.root / 'historical'
        folder.mkdir()
        file = folder / 'proof.txt'
        file.write_text('proof', encoding='utf-8')
        with self.store.tx() as con:
            con.execute('UPDATE items SET checkpoint=? WHERE id=?',
                        (json.dumps({'path': str(file)}), self.item['id']))
        self.store.record_output_history(self.task_id, [{'path': str(folder), 'role': 'evidence',
            'sources': [self.source(f'items:{self.item["id"]}:checkpoint', '/path', str(file), file)]}], unresolved=[])
        workbench = Workbench(self.store)
        try:
            with mock.patch.object(workbench_module.os,
                                   'startfile', create=True) as opener:
                result = workbench.act('open_output', {'task_id': self.task_id, 'path': str(folder)})
            opener.assert_called_once_with(str(folder.resolve()))
            self.assertEqual(self.primary_before, result['task']['output_folder'])
        finally:
            workbench.close()

    def test_existing_primary_cannot_be_replaced_and_missing_directory_is_never_created(self):
        folder = self.root / 'historic'
        folder.mkdir()
        file = folder / 'proof.txt'
        file.write_text('proof', encoding='utf-8')
        with self.store.tx() as con:
            con.execute('UPDATE items SET payload=? WHERE id=?',
                        (json.dumps({'path': str(file)}), self.item['id']))
        directories = [{'path': str(folder), 'role': 'evidence', 'sources': [
            self.source(f'items:{self.item["id"]}:payload', '/path', str(file), file)]}]
        with self.assertRaisesRegex(TaskError, 'cannot be replaced'):
            self.store.record_output_history(self.task_id, directories, unresolved=[], primary_path=str(folder))
        self.assertEqual(self.primary_before, self.store.get_task(self.task_id)['output_folder'])

        missing = self.root / 'unavailable-volume' / 'old'
        bad = [{'path': str(missing), 'role': 'evidence', 'sources': [
            self.source(f'items:{self.item["id"]}:payload', '/path', str(file), file)]}]
        with self.assertRaisesRegex(TaskError, 'must already exist'):
            self.store.record_output_history(self.task_id, bad, unresolved=[])
        self.assertFalse(missing.exists())

    def test_primary_path_can_be_initialized_only_when_evidenced_and_unset(self):
        folder = self.root / 'known-output'
        folder.mkdir()
        proof = folder / 'result.txt'
        proof.write_text('result', encoding='utf-8')
        with self.store.tx() as con:
            con.execute('DELETE FROM task_output_folders WHERE task_id=?', (self.task_id,))
            con.execute('UPDATE items SET evidence=? WHERE id=?',
                        (json.dumps({'deliveries': [{'path': str(proof)}]}), self.item['id']))
        self.assertIsNone(self.store.get_task(self.task_id)['output_folder'])
        directories = [{'path': str(folder), 'role': 'deliverable', 'sources': [
            self.source(f'items:{self.item["id"]}:evidence', '/deliveries/0/path', str(proof), proof)]}]
        result = self.store.record_output_history(self.task_id, directories, unresolved=[],
                                                  primary_path=str(folder))
        self.assertEqual(str(folder.resolve()), result['output_folder'])
        self.assertEqual(str(folder.resolve()), self.store.get_task(self.task_id)['output_folder'])


if __name__ == '__main__':
    unittest.main()
