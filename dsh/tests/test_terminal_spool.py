from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "dsh"))
sys.path.insert(0, str(ROOT / "runtime"))

from receipt_spool import ReceiptSpool, artifact_digest, observed_return


class TerminalSpoolTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.db = Path(temp.name).resolve() / "synthetic.db"
        with closing(sqlite3.connect(self.db)) as con:
            con.execute("CREATE TABLE sentinel(value)")
            con.commit()
        self.spool = ReceiptSpool(self.db)
        self.ids = {key: str(uuid4()) for key in ("task_id", "item_id", "request_id")}

    def record(self, **changes):
        args = dict(**self.ids, generation=1, claim_token="private-claim-value",
                    session_id="fixture-terminal-session", delivery_keys=["delivery"], process_id=123,
                    process_identity="a"*64+":123:1234567", returncode=0, stop_reason="end_turn",
                    observed_at=12345.25,
                    receipt={"format": "toolkit.return.v1", "assignment_id": self.ids["item_id"],
                             "results": [{"key": "delivery", "outcome": "observed",
                                          "evidence": {"source": "fixture://retained",
                                                       "summary": "synthetic-private-output",
                                                       "expected": {"number": 10}, "observed": {"number": 10}}}]})
        return observed_return(**{**args, **changes})

    def test_exact_durable_return_conflict_and_archive(self):
        record = self.record()
        path = self.spool.write(record)
        self.assertEqual(record, self.spool.read(self.ids["request_id"]))
        if os.name == "nt":
            self.assertNotIn(b"synthetic-private-output", path.read_bytes())
        else:
            self.assertEqual(0o600, path.stat().st_mode & 0o777)
        self.assertNotIn(b"private-claim-value", path.read_bytes())
        self.assertEqual(path, self.spool.write(record))
        with self.assertRaisesRegex(ValueError, "Conflicting"):
            self.spool.write(self.record(observed_at=12346.25))
        self.assertEqual([self.ids["request_id"]], self.spool.pending())
        self.spool.acknowledge(self.ids["request_id"], "review")
        self.assertEqual([], self.spool.pending())
        self.assertEqual(".review", self.spool.write(record).suffix)
        self.assertFalse(path.exists())

    def test_real_interprocess_writer_and_crash_before_any_db_ack(self):
        code = (
            "import sys; import os; import json; "
            "sys.path[:0]=[sys.argv[1],sys.argv[2]]; "
            "from receipt_spool import ReceiptSpool; "
            "ReceiptSpool(sys.argv[3]).write(json.load(sys.stdin)); os._exit(91)"
        )
        # A genuine file-backed write transaction cannot prevent durable capture.
        lock = sqlite3.connect(self.db, timeout=.1)
        lock.execute("BEGIN EXCLUSIVE")
        try:
            record = self.record()
            child = subprocess.run(
                [sys.executable, "-B", "-c", code, str(ROOT / "dsh"), str(ROOT / "runtime"), str(self.db)],
                input=json.dumps(record), text=True, capture_output=True, timeout=15,
            )
            self.assertEqual(91, child.returncode, child.stderr)
            self.assertEqual(record, self.spool.read(self.ids["request_id"]))
            self.assertEqual([self.ids["request_id"]], self.spool.pending())
        finally:
            lock.rollback()
            lock.close()
        with closing(sqlite3.connect(self.db)) as con:
            self.assertEqual([], con.execute("SELECT * FROM sentinel").fetchall())

    def test_real_duplicate_publisher_after_archive_keeps_only_exact_record(self):
        code = """
import json, sys
sys.path[:0] = sys.argv[1:3]
import receipt_spool as module
real_publish = module._publish_no_replace
if sys.argv[4] == "held":
    def publish(source, target):
        print("checked", flush=True)
        sys.stdin.readline()
        return real_publish(source, target)
    module._publish_no_replace = publish
spool = module.ReceiptSpool(sys.argv[3])
print(spool.write(json.loads(sys.stdin.readline())).suffix, flush=True)
"""
        for same in (True, False):
            with self.subTest(same=same):
                self.ids["request_id"] = str(uuid4())
                request = self.ids["request_id"]
                record = self.record()
                duplicate = record if same else self.record(observed_at=12346.25)
                launch = [sys.executable, "-B", "-c", code, str(ROOT / "dsh"),
                          str(ROOT / "runtime"), str(self.db)]
                with subprocess.Popen([*launch, "held"], stdin=subprocess.PIPE,
                                      stdout=subprocess.PIPE, text=True) as held:
                    held.stdin.write(json.dumps(duplicate) + "\n")
                    held.stdin.flush()
                    self.assertEqual("checked", held.stdout.readline().strip())
                    try:
                        first = subprocess.run([*launch, "immediate"], input=json.dumps(record)+"\n",
                                               text=True, capture_output=True, timeout=10)
                        self.assertEqual((0, ".pending"), (first.returncode, first.stdout.strip()), first.stderr)
                        self.spool.acknowledge(request, "recorded", artifact_digest(record))
                    finally:
                        held.stdin.write("\n")
                        held.stdin.flush()
                        self.assertEqual(0, held.wait(timeout=10))
                self.assertIn(request, self.spool.pending())
                archive = self.spool.path / (request + ".recorded")
                before = archive.read_bytes()
                if same:
                    self.spool.acknowledge(request, "recorded", artifact_digest(record))
                    self.assertNotIn(request, self.spool.pending())
                else:
                    # A conflicting pending observation has no matching native
                    # receipt, and must not replace the archived exact record.
                    with self.assertRaisesRegex(ValueError, "differs"):
                        self.spool.acknowledge(request, "recorded", artifact_digest(record))
                    self.assertEqual(duplicate, self.spool.read(request))
                self.assertEqual(before, archive.read_bytes())

    def test_no_exit_code_on_unverifiable_process_and_reject_wrong_request_or_scope(self):
        document = self.record(process_identity=None)
        self.assertIsNone(document["returncode"])
        with self.assertRaisesRegex(ValueError, "identity"):
            self.spool.write({**document, "request_id": str(uuid4())})
        with self.assertRaises(ValueError):
            self.spool.write({**document, "delivery_keys": ["unassigned"]})
        with self.assertRaises(ValueError):
            self.spool.read("../" + self.ids["request_id"])
        self.assertEqual([], self.spool.pending())

    def test_corrupt_pending_does_not_force_acceptance(self):
        doc = self.record()
        path = self.spool.write(doc)
        data = path.read_bytes()
        path.write_bytes(data[:-8])
        with self.assertRaises((OSError, ValueError)):
            self.spool.read(self.ids["request_id"])
        self.assertEqual([self.ids["request_id"]], self.spool.pending())

    @unittest.skipUnless(os.name == "nt", "Real Windows directory DACL test")
    def test_externally_created_broad_acl_fails_closed_before_touching_existing_files(self):
        def acl(*args):
            out = subprocess.run(["icacls", *map(str, args)], capture_output=True, timeout=10)
            self.assertEqual(0, out.returncode, out.stderr)
            return out.stdout

        self.spool.path.parent.mkdir()
        acl(self.spool.path.parent, "/grant", "*S-1-1-0:(OI)(CI)M")
        self.spool.path.mkdir()  # Real inherited Everyone Modify ACE.
        protected = self.spool.path / (self.ids["request_id"] + ".pending")
        protected.write_bytes(b"retain older unknown bytes")
        before = acl(self.spool.path)
        self.assertIn(b"(I)(OI)(CI)(M)", before)  # icacls permission flags are invariant.
        with self.assertRaises(PermissionError):
            self.spool.write(self.record())
        with self.assertRaises(PermissionError):
            self.spool.pending()
        with self.assertRaises(PermissionError):
            self.spool.read(self.ids["request_id"])
        with self.assertRaises(PermissionError):
            self.spool.acknowledge(self.ids["request_id"], "recorded", artifact_digest(self.record()))
        self.assertEqual(before, acl(self.spool.path))
        self.assertEqual(b"retain older unknown bytes", protected.read_bytes())
