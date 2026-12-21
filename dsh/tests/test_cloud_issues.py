from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import shutil
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import cloud_issues
from cloud_issues import Ledger, cycle
from issue_sync import Book,prepare,reconcile,reserve_ids,sync,tag
from member_sync import receive_cloud
from bridge import Store
from business_sheet_sync import issue_view


class OfflineSync(unittest.TestCase):
    def test_blank_status_intake_reserves_id_before_publishing_status(self):
        template=Path(__file__).resolve().parents[1]/"templates"/"Issue log.xlsx"
        _,book,rows=prepare(template)
        new,explicit,cleared,empty,unknown=rows[:5]
        book.set_issue(new,"A","New issue")
        book.set_issue(explicit,"A","Explicit status")
        book.set_issue(explicit,"B","Blocked")
        book.set_issue(cleared,"A","Existing issue with cleared status")
        book.set_issue(cleared,"Z","intake:"+str(uuid4()))
        book.set_issue(cleared,"AA","Open")
        book.set_issue(unknown,"A","Unknown status")
        book.set_issue(unknown,"B","Unrecognized")
        reserve_ids(book,rows,blank_intake_status="In progress")
        key=book.value(new,"Z")
        self.assertTrue(key.startswith("intake:"))
        self.assertEqual(book.value(new,"B"),"")
        self.assertFalse(book.value(empty,"Z") or book.value(unknown,"Z"))
        db=sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.row_factory=sqlite3.Row
        cloud=Ledger(db)
        cloud.receive({"project":"SAMPLE","rows":[]})
        result=reconcile(book,rows,cloud,blank_intake_status="In progress")
        self.assertEqual((result["linked"],result["to_excel"]),(2,1))
        self.assertEqual([book.value(row,"B") for row in (new,explicit,cleared,empty,unknown)],
                         ["In progress","Blocked","","","Unrecognized"])
        reserve_ids(book,rows,blank_intake_status="In progress")
        result=reconcile(book,rows,cloud,blank_intake_status="In progress")
        self.assertEqual((book.value(new,"Z"),result["from_excel"],result["to_excel"]),(key,0,0))

    def test_hiding_sample_internal_steps_preserves_member_review_revision(self):
        db=sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.row_factory=sqlite3.Row
        ledger=Ledger(db)
        row={"id":str(uuid4()),"key":"receipt","title":"Receipt","state":"Verified",
             "group":"Delivery","steps":[{"title":"Internal check","state":"Verified"}],
             "progress":{"done":1,"total":1},"reviewRevision":4}
        board={"project":"SAMPLE","rows":[row]}
        ledger.receive(board)
        revision=ledger.entries()[0]["reviewRevision"]
        row["steps"]=[]
        ledger.receive(board)
        after=ledger.entries()[0]
        self.assertEqual((after["steps"],after["reviewRevision"]),([],revision))
        row["reviewRevision"]+=1
        ledger.receive(board)
        self.assertEqual(ledger.entries()[0]["reviewRevision"],revision+1)

    def test_offline_round_trip_and_reconnect(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            book=root/"log.xlsx"
            shutil.copyfile(Path(__file__).resolve().parents[1]/"templates"/"Issue log.xlsx",book)
            opaque=str(uuid4())
            source={"project":"P","rows":[{"key":"R1","id":opaque,"title":"Reimbursement form","state":"Partial",
                    "group":"Delivery","steps":[{"title":"Verify the form","state":"Planned"}],
                    "progress":{"done":0,"total":1},"reviewRevision":2}]}
            db=sqlite3.connect(":memory:");self.addCleanup(db.close); db.row_factory=sqlite3.Row
            cloud=Ledger(db);cloud.bootstrap(source,{"project":"P","rows":[{"id":opaque,"rev":12,"workflow":None}],"decisions":[]})
            _,b,rows=prepare(book); reconcile(b,rows,cloud);book.write_bytes(b.bytes())
            saved=Book(book.read_bytes())
            for tab,area in (("Issue log","A4:Y1048576"),("Delivery steps","A4:D1048576")):
                cf=saved.parts[tab].find(tag("conditionalFormatting"))
                self.assertEqual(cf.get("sqref"),area)
                self.assertEqual(len({rule.get("dxfId") for rule in cf}),7)
            saved.status_colors()
            self.assertFalse(saved.changed)
            _,b,rows=prepare(book);b.set_issue(rows[0],"B","Blocked");b.set_issue(rows[1],"B","Open");reserve_ids(b,rows)
            stat=reconcile(b,rows,cloud);self.assertEqual(stat["from_excel"],2)
            self.assertEqual(cloud.entries()[0]["state"],"Blocked")
            # Successful and stale portal decisions are adjudicated on the server without a desktop.
            r={"id":str(uuid4()),"itemId":opaque,"actor":"member@example.invalid","revision":12,"decision":"accept","note":"","at":12345}
            self.assertEqual(cloud.decide(r,{"member@example.invalid"}),"stale")
            r.update(id=str(uuid4()),revision=cloud.entries()[0]["reviewRevision"])
            self.assertEqual(cloud.decide(r,{"member@example.invalid"}),"applied")
            self.assertEqual(cloud.decide(r,{"member@example.invalid"}),"applied")
            reconcile(b,rows,cloud)
            self.assertEqual(b.value(rows[0],"B"),"Accepted");self.assertEqual(b.value(rows[0],"V"),r["actor"])
            cloud.receive(source); cfg={"portal_board":str(root/"board.json"),"feedback":str(root/"feedback.json")}
            cloud.publish(cfg);feedback=json.loads((root/"feedback.json").read_text())
            self.assertEqual([x["status"] for x in db.execute("SELECT status FROM decisions")],["stale","applied"])
            # Reconnect a native worker. The signed decision, stable intake ID and details are mirrored once.
            home=Store(root/"native.sqlite");task=home.create_task("Intake","Intake",project_tag="P")["id"]
            home.add_item(task,"R1","Reimbursement form",item_id=opaque)
            local={"board_project_tag":"P","issue_log":{"intake":task},"member_board":{"reviewers":[r["actor"]],"cloud":{"source":"source"}}}
            for _ in range(2):receive_cloud(home,local,feedback)
            self.assertEqual(len(home.get_task(task)["items"]),2)
            with home.tx() as con:
                self.assertEqual(con.execute("SELECT COUNT(*) FROM dsh_member_reviews").fetchone()[0],1)
            book.write_bytes(b.bytes())
            Path(str(book)+":user.drive.id").write_text("bound-file",encoding="utf-8")
            local.update(queue=task)
            local["issue_log"].update(path=str(book),file_id="bound-file")
            with self.assertRaisesRegex(ValueError,"cloud issue service owns"):
                sync(home,local)
            view=issue_view(home,local)
            self.assertEqual((view["source"]["status"],view["unresolved_rows"]),("read",[]))
            accepted,reported=view["items"]
            self.assertEqual((accepted["business"]["status"],accepted["execution"]["state"],accepted["member_review"]["receipt_id"]),
                             ("Accepted","pending",r["id"]))
            self.assertEqual(reported["key"],"intake:"+reported["item_id"])
            self.assertEqual((reported["business"]["status"],reported["member_review"]),("Open",None))
            _,b,rows=prepare(book)
            b.set_issue(rows[1],"Z",opaque)
            book.write_bytes(b.bytes())
            # Replacing a normal NTFS file removes its streams; DriveFS supplies
            # this identity for each revision of the mounted workbook.
            Path(str(book)+":user.drive.id").write_text("bound-file",encoding="utf-8")
            view=issue_view(home,local)
            self.assertEqual([row["reason"] for row in view["unresolved_rows"]],["duplicate_task_id"]*2)
            self.assertTrue(all(row["business"] is None for row in view["items"]))
            local["issue_log"]["file_id"]="different-file"
            view=issue_view(home,local)
            self.assertEqual(view["source"]["status"],"unavailable")
            self.assertTrue(all(row["business"] is None for row in view["items"]))

    def test_cycle_batches_intake_into_single_upload_and_defers_while_active(self):
        class FakeDrive:
            def __init__(self,data,mod_time):
                self.data=data
                self.last_mod_time=mod_time
                self.writes=0
                self.fail_next=False
            def download(self):
                return self.data
            def replace(self,original,candidate):
                if self.fail_next:
                    raise OSError("Workbook changed during reconciliation")
                assert original==self.data
                self.data=candidate
                self.writes+=1

        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            template=Path(__file__).resolve().parents[1]/"templates"/"Issue log.xlsx"
            _,b,rows=prepare(template)
            b.set_issue(rows[0],"A","Fresh user issue")
            initial=b.bytes()
            source=root/"source.json";source.write_text(json.dumps({"project":"SAMPLE","rows":[]}),encoding="utf-8")
            reviewers=root/"reviewers.json";reviewers.write_text(json.dumps({"emails":[]}),encoding="utf-8")
            cfg={
                "source":str(source),
                "reviewers":str(reviewers),
                "portal_board":str(root/"board.json"),
                "feedback":str(root/"feedback.json"),
                "cache":str(root/"cache.xlsx"),
                "health":str(root/"health.json"),
                "review_cli":"unused",
                "drive":{},
                "blank_intake_status":"In progress",
                "write_idle_seconds":600,
            }
            db=sqlite3.connect(":memory:");self.addCleanup(db.close);db.row_factory=sqlite3.Row
            # 1. Recently edited (30s ago): writeback must be deferred with 0 Drive uploads and 0 DB inserts.
            recent=(datetime.now(timezone.utc)-timedelta(seconds=30)).isoformat().replace("+00:00","Z")
            drive=FakeDrive(initial,recent)
            with patch.object(cloud_issues,"portal",return_value=[]):
                res=cycle(cfg,db,drive=drive)
            self.assertTrue(res["writeDeferred"])
            self.assertFalse(res["changed"])
            self.assertEqual(drive.writes,0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM issues").fetchone()[0],0)
            # 2. Idle > 600s but Drive replace fails mid-flight: DB must roll back with 0 orphan rows.
            quiet=(datetime.now(timezone.utc)-timedelta(seconds=900)).isoformat().replace("+00:00","Z")
            drive.last_mod_time=quiet
            drive.fail_next=True
            with patch.object(cloud_issues,"portal",return_value=[]):
                with self.assertRaises(OSError):
                    cycle(cfg,db,drive=drive)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM issues").fetchone()[0],0)
            # 3. Idle > 600s and upload succeeds: BOTH Task ID and Status written in ONE single replace() call.
            drive.fail_next=False
            with patch.object(cloud_issues,"portal",return_value=[]):
                res=cycle(cfg,db,drive=drive)
            self.assertFalse(res["writeDeferred"])
            self.assertTrue(res["changed"])
            self.assertEqual(drive.writes,1)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM issues").fetchone()[0],1)
            _,after_book,after_rows=prepare(Path(cfg["cache"]))
            self.assertTrue(after_book.value(after_rows[0],"Z").startswith("intake:"))
            self.assertEqual(after_book.value(after_rows[0],"B"),"In progress")
            self.assertEqual(after_book.value(after_rows[0],"AA"),"In progress")
