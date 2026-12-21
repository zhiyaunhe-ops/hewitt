"""Actual OOXML range validation, including missing and damaged exports."""
import sys
import tempfile
import unittest
from pathlib import Path
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from runtime import Store, TaskError  # noqa: E402


def workbook(path):
    parts = {
        '[Content_Types].xml': '''<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
          <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
          <Default Extension="xml" ContentType="application/xml"/>
          <Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>
          <Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>
        </Types>''',
        '_rels/.rels': '''<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
          <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>
        </Relationships>''',
        'xl/workbook.xml': '''<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"
          xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets>
          <sheet name="Summary" sheetId="1" r:id="rId1"/></sheets></workbook>''',
        'xl/_rels/workbook.xml.rels': '''<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
          <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>
        </Relationships>''',
        'xl/worksheets/sheet1.xml': '''<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>
          <row r="1"><c r="A1" t="inlineStr"><is><t>Budget</t></is></c><c r="B1"><v>150</v></c></row>
          <row r="2"><c r="A2" t="b"><v>1</v></c><c r="B2"><f>SUM(B1:B1)</f><v>150</v></c></row>
        </sheetData></worksheet>''',
    }
    with ZipFile(path, 'w') as book:
        for name, xml in parts.items():
            book.writestr(name, xml)


class XlsxRangeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.store = Store(self.root / 'tasks.sqlite3')
        self.task = self.store.create_task('xlsx fixture', 'verify saved workbook cells')

    def tearDown(self):
        self.temp.cleanup()

    def test_independent_validator_reads_strings_numbers_booleans_and_formula_text(self):
        path = self.root / 'result.xlsx'
        workbook(path)
        item = self.store.add_item(self.task['id'], 'xlsx', 'check workbook')
        self.store.set_validator(item['id'], {'type': 'xlsx_range', 'path': str(path), 'sheet': 'Summary',
                                               'range': 'A1:B2', 'expected': [['Budget', 150], [True, '=SUM(B1:B1)']]})
        checked = self.store.verify_item(item['id'])
        self.assertTrue(checked['verified'])
        receipt = checked['evidence']['checks'][0]
        self.assertEqual('valid', receipt['artifact_status'])
        self.assertEqual('keep', receipt['next_action'])
        self.assertEqual([['Budget', 150], [True, '=SUM(B1:B1)']], receipt['observed'])

    def test_mismatch_missing_and_damaged_export_have_distinct_next_actions(self):
        path = self.root / 'result.xlsx'
        workbook(path)
        item = self.store.add_item(self.task['id'], 'xlsx', 'check workbook')
        self.store.set_validator(item['id'], {'type': 'xlsx_range', 'path': str(path), 'sheet': 'Summary',
                                               'range': 'B1', 'expected': [[151]]})
        mismatch = self.store.verify_item(item['id'])['evidence']['checks'][0]
        self.assertEqual(('mismatch', 'retry_export', [[150]]),
                         (mismatch['artifact_status'], mismatch['next_action'], mismatch['observed']))

        missing = self.store._check_validator({'type': 'xlsx_range', 'path': str(self.root / 'missing.xlsx'),
            'sheet': 'Summary', 'range': 'A1', 'expected': [['Budget']]})[0]
        self.assertEqual(('missing', 'retry_export'), (missing['artifact_status'], missing['next_action']))

        damaged_path = self.root / 'damaged.xlsx'
        damaged_path.write_bytes(b'not an OOXML zip')
        damaged = self.store._check_validator({'type': 'xlsx_range', 'path': str(damaged_path),
            'sheet': 'Summary', 'range': 'A1', 'expected': [['Budget']]})[0]
        self.assertEqual(('damaged', 'retry_export'), (damaged['artifact_status'], damaged['next_action']))

    def test_range_shape_and_sheet_are_validated_before_a_claim(self):
        item = self.store.add_item(self.task['id'], 'xlsx', 'check workbook')
        with self.assertRaisesRegex(TaskError, 'row-major matrix'):
            self.store.set_validator(item['id'], {'type': 'xlsx_range', 'path': str(self.root / 'missing.xlsx'),
                'sheet': 'Summary', 'range': 'A1:B2', 'expected': [['only one row']]})

    def test_retry_is_blocked_for_valid_or_inconclusive_exports_but_allowed_for_failed_readback(self):
        valid_path = self.root / 'valid.xlsx'
        workbook(valid_path)
        valid = self.store.add_item(self.task['id'], 'valid-export', 'verify unchanged valid export')
        self.store.set_validator(valid['id'], {'type': 'xlsx_range', 'path': str(valid_path), 'sheet': 'Summary',
                                                'range': 'B1', 'expected': [[150]]})
        claim = self.store.claim(self.task['id'], 'fixture')
        self.store.abandon(valid['id'], claim['claim_token'], 'simulate uncertain response')
        with self.assertRaisesRegex(TaskError, 'Workbook already verifies'):
            self.store.resolve(valid['id'], 'retry', 'do not repeat a verified export')
        self.assertEqual('needs_verification', self.store.get_task(self.task['id'])['items'][0]['state'])

        unknown_path = self.root / 'unreadable-directory'
        unknown_path.mkdir()
        unknown = self.store.add_item(self.task['id'], 'unknown-export', 'inspect unreadable export')
        self.store.set_validator(unknown['id'], {'type': 'xlsx_range', 'path': str(unknown_path), 'sheet': 'Summary',
                                                  'range': 'A1', 'expected': [['Budget']]})
        claim = self.store.claim(self.task['id'], 'fixture')
        self.store.abandon(unknown['id'], claim['claim_token'], 'simulate uncertain response')
        with self.assertRaisesRegex(TaskError, 'readback is inconclusive'):
            self.store.resolve(unknown['id'], 'retry', 'inspect before replay')
        self.assertEqual('needs_verification', next(i for i in self.store.get_task(self.task['id'])['items']
                                                      if i['id'] == unknown['id'])['state'])

        damaged_path = self.root / 'retry-export.xlsx'
        damaged_path.write_bytes(b'not an OOXML zip')
        failed = self.store.add_item(self.task['id'], 'failed-export', 'retry damaged export')
        self.store.set_validator(failed['id'], {'type': 'xlsx_range', 'path': str(damaged_path), 'sheet': 'Summary',
                                                 'range': 'A1', 'expected': [['Budget']]})
        claim = self.store.claim(self.task['id'], 'fixture')
        self.store.abandon(failed['id'], claim['claim_token'], 'simulate uncertain response')
        resolved = self.store.resolve(failed['id'], 'retry', 'readback confirms output needs retry')
        self.assertEqual('pending', resolved['state'])
        event = self.store.get_task(self.task['id'])['events'][0]
        self.assertEqual('resolved', event['action'])
        self.assertEqual('damaged', event['data']['checks'][0]['artifact_status'])

    def test_batch_retry_cannot_requeue_a_valid_file_with_another_failed_file(self):
        valid_path, damaged_path = self.root / 'valid.xlsx', self.root / 'damaged.xlsx'
        workbook(valid_path)
        damaged_path.write_bytes(b'damaged')
        item = self.store.add_item(self.task['id'], 'batch', 'avoid replaying a valid workbook')
        validator = {'validators': [
            {'type': 'xlsx_range', 'path': str(valid_path), 'sheet': 'Summary', 'range': 'B1', 'expected': [[150]]},
            {'type': 'xlsx_range', 'path': str(damaged_path), 'sheet': 'Summary', 'range': 'A1', 'expected': [['Budget']]},
        ]}
        self.store.set_validator(item['id'], validator)
        claim = self.store.claim(self.task['id'], 'fixture')
        self.store.abandon(item['id'], claim['claim_token'], 'simulate uncertain batch export')
        with self.assertRaisesRegex(TaskError, 'Workbook already verifies'):
            self.store.resolve(item['id'], 'retry', 'retrying all outputs would repeat a verified file')
        self.assertEqual('needs_verification', self.store.get_task(self.task['id'])['items'][0]['state'])


if __name__ == '__main__':
    unittest.main()
