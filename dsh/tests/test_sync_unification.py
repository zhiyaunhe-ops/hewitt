"""Keep customer issue layouts while retaining main's state reconciliation rules."""
from datetime import datetime, timedelta, timezone
import io
import json
from pathlib import Path
import re
import shlex
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4
import zipfile

DSH = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(DSH))
import cloud_issues
from cloud_issues import Ledger
from issue_sync import Book, ISSUE_DETAIL_COLUMNS, issue_fields, label, prepare, reconcile, reserve_ids, tag
import member_sync
from lxml import etree as ET


def customer_book():
    """Build the actual three-column customer layout from the tracked template."""
    book = Book((DSH / "templates/Issue log.xlsx").read_bytes())
    for row in book.parts["Issue log"].find(tag("sheetData")):
        for cell in row.iterchildren(tag("c")):
            col = re.match("[A-Z]+", cell.get("r"))[0]
            index = 0
            for letter in col:
                index = index * 26 + ord(letter) - ord("A") + 1
            if index >= 2:
                cell.set("r", label(index + 3) + row.get("r"))
    header = book.parts["Issue log"].find(f"{tag('sheetData')}/{tag('row')}[@r='3']")
    for col, title in ISSUE_DETAIL_COLUMNS.values():
        book.set_cell(header, col, title)
    for row in book.rows("Issue log"):
        book.set_cell(row, "A", "")
    first = book.rows("Issue log")[0]
    for col, value in (("A", "Customer issue"), ("B", "Expense form"), ("C", "Cost center"),
                       ("D", "Hide unused control"), ("F", "With finance")):
        book.set_cell(first, col, value)
    steps = book.parts["Delivery steps"].find(tag("sheetData"))
    manual = ET.SubElement(steps, tag("row"), r="4")
    book.set_cell(manual, "A", "Agree release date with customer")
    edits = {book.paths[name]: ET.tostring(part, encoding="UTF-8", xml_declaration=True)
             for name, part in book.parts.items()}
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as archive:
        for entry in book.zip.infolist():
            archive.writestr(entry, edits.get(entry.filename, book.zip.read(entry)))
    return Book(output.getvalue())


class SyncUnificationTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        self.ledger = Ledger(self.db)
        self.ident = str(uuid4())
        self.source = {"project": "SAMPLE", "rows": [{"id": self.ident, "key": "R1",
            "title": "Customer issue", "state": "Partial", "group": "Delivery",
            "steps": [{"title": "Private verification", "state": "Planned"}],
            "progress": {"done": 0, "total": 1}, "reviewRevision": 1}]}
        self.ledger.receive(self.source)

    def linked_book(self):
        book = customer_book()
        row = book.rows("Issue log")[0]
        book.set_issue(row, "Z", self.ident)
        book.set_issue(row, "B", "Blocked")
        book.set_issue(row, "AA", "Blocked")
        self.assertTrue(self.ledger.report(self.ledger.entries()[0], "Blocked"))
        return book, row

    def new_verdict(self):
        self.source["rows"][0].update(state="Verified", reviewRevision=3,
                                      progress={"done": 1, "total": 1})
        self.ledger.receive(self.source)

    def test_new_verdict_expires_workflow_without_resurrecting_old_sheet_status(self):
        book, row = self.linked_book()
        original_steps = book.zip.read(book.paths["Delivery steps"])
        original_styles = book.zip.read("xl/styles.xml")
        self.new_verdict()
        self.assertIsNone(self.db.execute("SELECT workflow FROM issues").fetchone()[0])
        result = reconcile(book, book.rows("Issue log"), self.ledger)
        self.assertEqual((result["from_excel"], result["conflicts"]), (0, 0))
        self.assertEqual((book.value(row, "B"), book.value(row, "AA")), ("Verified", "Verified"))
        self.assertIsNone(self.db.execute("SELECT workflow FROM issues").fetchone()[0])
        self.assertEqual(book.value(row, "C"), "With finance")
        after = Book(book.bytes())
        self.assertEqual(after.zip.read(after.paths["Delivery steps"]), original_steps)
        self.assertEqual(after.zip.read("xl/styles.xml"), original_styles)

    def test_concurrent_customer_edit_keeps_main_three_way_conflict_resolution(self):
        book, row = self.linked_book()
        self.new_verdict()
        book.set_issue(row, "B", "Waiting")
        result = reconcile(book, book.rows("Issue log"), self.ledger)
        self.assertEqual(result["conflicts"], 1)
        self.assertEqual(book.value(row, "B"), "Waiting")
        self.assertIn("Webpage: Verified", book.value(row, "H"))
        self.assertIsNone(self.db.execute("SELECT workflow FROM issues").fetchone()[0])
        book.set_issue(row, "H", "Use webpage")
        self.assertEqual(reconcile(book, book.rows("Issue log"), self.ledger)["conflicts"], 0)
        self.assertEqual(book.value(row, "B"), "Verified")

    def test_extended_columns_and_dates_are_mapped_without_overwriting_customer_fields(self):
        book, row = self.linked_book()
        self.assertTrue(book.has_issue_details)
        when = datetime(2026, 12, 9, 9, 30)
        book.set_issued_at(row, when)
        fields = issue_fields(book, row)
        self.assertEqual((fields["document_scope"], fields["field_control"], fields["proposed_fix"]),
                         ("Expense form", "Cost center", "Hide unused control"))
        self.assertEqual(fields["raised_at"], "2026-12-09T09:30")
        self.assertEqual(book.cell_value(row, "E"), "Blocked")
        self.assertEqual(row.find(f"{tag('c')}[@r='H4']").get("t"), "n")
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "customer.xlsx"
            target.write_bytes(book.bytes())
            _, reread, rows = prepare(target)
            self.assertEqual(reread.value(rows[0], "C"), "With finance")

    def test_customer_layout_does_not_export_unlinked_internal_items(self):
        book, row = self.linked_book()
        self.source["rows"].append({**self.source["rows"][0], "id": str(uuid4()),
                                    "key": "internal", "title": "Private diagnostic"})
        self.ledger.receive(self.source)
        reconcile(book, book.rows("Issue log"), self.ledger)
        titles = [book.value(r, "A") for r in book.rows("Issue log")]
        self.assertNotIn("Private diagnostic", titles)
        self.assertEqual([t for t in titles if t], ["Customer issue"])

    def test_blank_intake_requires_explicit_configuration_and_retains_stable_identity(self):
        book = customer_book()
        rows = book.rows("Issue log")
        reserve_ids(book, rows)
        self.assertFalse(book.value(rows[0], "Z"))
        reserve_ids(book, rows, blank_intake_status="In progress")
        ident = book.value(rows[0], "Z")
        self.assertTrue(ident.startswith("intake:"))
        reconcile(book, rows, self.ledger, blank_intake_status="In progress")
        reserve_ids(book, rows, blank_intake_status="In progress")
        reconcile(book, rows, self.ledger, blank_intake_status="In progress")
        self.assertEqual(book.value(rows[0], "Z"), ident)
        self.assertEqual(book.value(rows[0], "B"), "In progress")
        self.assertEqual(self.db.execute("SELECT count(*) FROM issues WHERE id=?", (ident[7:],)).fetchone()[0], 1)
        with self.assertRaisesRegex(ValueError, "blank_intake_status"):
            reserve_ids(book, rows, blank_intake_status="Accepted")

    def test_hiding_sample_private_steps_preserves_revision_but_not_stale_native_state(self):
        self.ledger.report(self.ledger.entries()[0], "Waiting")
        before = self.ledger.entries()[0]["reviewRevision"]
        self.source["rows"][0]["steps"] = []
        self.ledger.receive(self.source)
        self.assertEqual(self.ledger.entries()[0]["reviewRevision"], before)
        self.assertEqual(self.ledger.entries()[0]["state"], "Waiting")
        self.new_verdict()
        self.assertEqual(self.ledger.entries()[0]["state"], "Verified")

    def test_idle_write_batches_intake_and_rolls_back_on_defer_or_upload_failure(self):
        class Drive:
            def __init__(self, data):
                self.data, self.writes, self.fail = data, 0, False
                self.last_mod_time = None
            def download(self):
                return self.data
            def replace(self, original, candidate):
                if self.fail:
                    raise OSError("Concurrent workbook edit")
                if original != self.data:
                    raise AssertionError("Wrong revision")
                self.data, self.writes = candidate, self.writes + 1
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source, reviewers = root / "source.json", root / "reviewers.json"
            source.write_text(json.dumps({"project": "SAMPLE", "rows": []}))
            reviewers.write_text(json.dumps({"emails": []}))
            cfg = {"source": str(source), "reviewers": str(reviewers), "review_cli": "unused",
                   "portal_board": str(root / "board.json"), "feedback": str(root / "feedback.json"),
                   "cache": str(root / "cache.xlsx"), "health": str(root / "health.json"),
                   "drive": {}, "blank_intake_status": "In progress", "write_idle_seconds": 600}
            drive = Drive(customer_book().bytes())
            db = sqlite3.connect(":memory:")
            self.addCleanup(db.close)
            db.row_factory = sqlite3.Row
            with patch.object(cloud_issues, "portal", return_value=[]):
                result = cloud_issues.cycle(cfg, db, drive=drive)
                self.assertTrue(result["writeDeferred"])
                self.assertEqual(db.execute("SELECT count(*) FROM issues").fetchone()[0], 0)
                self.assertEqual(drive.writes, 0)
                drive.last_mod_time = (datetime.now(timezone.utc) - timedelta(seconds=900)).isoformat()
                drive.fail = True
                with self.assertRaisesRegex(OSError, "Concurrent"):
                    cloud_issues.cycle(cfg, db, drive=drive)
                self.assertEqual(db.execute("SELECT count(*) FROM issues").fetchone()[0], 0)
                drive.fail = False
                result = cloud_issues.cycle(cfg, db, drive=drive)
                self.assertFalse(result["writeDeferred"])
                self.assertEqual(drive.writes, 1)
                self.assertEqual(db.execute("SELECT count(*) FROM issues").fetchone()[0], 1)
                cloud_issues.cycle(cfg, db, drive=drive)
                self.assertEqual(drive.writes, 1)

    def test_member_transport_round_trips_utf8_through_ascii_shell_relay(self):
        payload = json.dumps({"title": "费用与部门", "note": "ตรวจสอบ"}, ensure_ascii=False).encode("utf-8")
        run = subprocess.run
        def relay(command, **kwargs):
            self.assertEqual(command[0], "pwsh.exe")
            remote = shlex.split(command[-1])
            self.assertEqual(remote[0], "python3")
            remote[0] = sys.executable
            return run(remote, capture_output=True)
        with patch.object(member_sync.subprocess, "CREATE_NO_WINDOW", 0, create=True), \
             patch.object(member_sync.subprocess, "run", side_effect=relay):
            value = member_sync._remote({"publisher": {"sshx": "relay.ps1", "host": "test"}},
                [sys.executable, "-c", "import sys;sys.stdout.buffer.write(" + repr(payload) + ")"])
        self.assertEqual(value, payload)


if __name__ == "__main__":
    unittest.main()
