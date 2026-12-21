import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from uuid import uuid4

DSH = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(DSH))
from bridge import public_board
from issue_sync import Book, sync
from planning import action, apply_receipt, decorate
from runtime import Store


class IssueLogTests(unittest.TestCase):
    def setUp(self):
        session = tempfile.TemporaryDirectory()
        self.addCleanup(session.cleanup)
        root = Path(session.name)
        self.file = root / "Issues.xlsx"
        shutil.copyfile(DSH/"templates"/"Issue log.xlsx",self.file)
        self.store = Store(root/"ledger.sqlite")
        self.intake = self.store.create_task("Intake","Report issues",project_tag="P")["id"]
        self.cfg = {"db":str(self.store.db),"queue":self.intake,"workspace":str(root),"board_project_tag":"P",
                    "member_board":{"reviewers":["owner@example.invalid"]},
                    "issue_log":{"intake":self.intake,"path":str(self.file)}}

    def edit(self,n,col,value):
        b = Book(self.file.read_bytes())
        row = next(r for r in b.rows("Issue log") if int(r.get("r"))==n)
        b.set_issue(row,col,value)
        self.file.write_bytes(b.bytes())

    def test_status_only_intake_and_portal_only_signoff(self):
        self.edit(4,"B","Open")
        self.edit(5,"B","unknown")
        self.edit(6,"D","Reporter without a status")
        self.assertEqual(sync(self.store,self.cfg)["linked"],1)
        self.assertEqual(len(self.store.get_task(self.intake)["items"]),1)
        row = decorate(self.store,public_board(self.store,self.cfg))["rows"][0]
        self.assertEqual(row["state"],"Open")
        self.edit(4,"B","Accepted")
        sync(self.store,self.cfg)
        row = decorate(self.store,public_board(self.store,self.cfg))["rows"][0]
        self.assertNotIn("humanReview",row)
        receipt = {"id":str(uuid4()),"itemId":row["id"],"revision":row["reviewRevision"],"decision":"accept",
                   "note":"","actor":"owner@example.invalid","at":1000}
        self.assertEqual(apply_receipt(self.store,self.cfg,receipt),"applied")
        sync(self.store,self.cfg)
        b = Book(self.file.read_bytes())
        r4,r5,r6 = b.rows("Issue log")[:3]
        self.assertEqual(b.value(r4,"B"),"Accepted")
        self.assertEqual(b.value(r4,"V"),"owner@example.invalid")
        self.assertFalse(b.value(r5,"Z") or b.value(r6,"Z"))
        self.assertFalse(sync(self.store,self.cfg)["changed"])

    def test_grouped_steps_use_native_dependencies_and_stale_signoffs_do_not_apply(self):
        item = self.store.add_item(self.intake,"delivery","Prepare release")
        sync(self.store,self.cfg)
        before = decorate(self.store,public_board(self.store,self.cfg))["rows"][0]
        action(self.store,self.cfg,"plan",{"item_id":item["id"],"operation":"set","change_id":"v1",
               "expected_revision":0,"steps":[{"key":"prepare","title":"Prepare release notes"},
               {"key":"review","title":"Review the release notes","depends_on":["prepare"]}]})
        self.assertEqual(apply_receipt(self.store,self.cfg,{"id":str(uuid4()),"itemId":item["id"],
            "revision":before["reviewRevision"],"decision":"accept","note":"","at":1,"actor":"owner@example.invalid"}),"stale")
        sync(self.store,self.cfg)
        b = Book(self.file.read_bytes()); parent,ready,waiting = b.rows("Delivery steps")
        self.assertEqual((parent.get("collapsed"),ready.get("hidden"),waiting.get("outlineLevel")),("1","1","1"))
        self.assertEqual(b.value(waiting,"B"),"Waiting")

    def test_member_can_return_a_reviewed_issue_to_its_previous_business_status(self):
        self.edit(4,"B","Open")
        sync(self.store,self.cfg)
        row = decorate(self.store,public_board(self.store,self.cfg))["rows"][0]
        receipt = {"id":str(uuid4()),"itemId":row["id"],"revision":row["reviewRevision"],"decision":"changes",
                   "note":"Revise the estimate","actor":"owner@example.invalid","at":1000}
        self.assertEqual(apply_receipt(self.store,self.cfg,receipt),"applied")
        sync(self.store,self.cfg)
        b = Book(self.file.read_bytes())
        self.assertEqual(b.value(b.rows("Issue log")[0],"B"),"Changes needed")
        self.edit(4,"B","Open")
        self.assertEqual(sync(self.store,self.cfg)["from_excel"],1)
        self.assertFalse(sync(self.store,self.cfg)["changed"])
        self.assertEqual(decorate(self.store,public_board(self.store,self.cfg))["rows"][0]["state"],"Open")
