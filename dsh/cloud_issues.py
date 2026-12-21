"""The server owns issue status, membership decisions and the published board; DSH provides execution evidence."""
import argparse
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import sqlite3
import subprocess
import time
from uuid import UUID, uuid4

from issue_sync import STATES, issue_fields, prepare, reconcile, reserve_ids

def atom(path,data):
    path=Path(path)
    tmp=path.with_name(path.name+"."+uuid4().hex+".tmp")
    tmp.write_bytes(data);tmp.replace(path)


def write_json(path,data):
    atom(path,json.dumps(data,ensure_ascii=False,separators=(",",":")).encode())


def read(path):
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def mod_age_seconds(mod_time,now=None):
    if not mod_time:return None
    ts=datetime.fromisoformat(mod_time.replace("Z","+00:00"))
    if ts.tzinfo is None:ts=ts.replace(tzinfo=timezone.utc)
    now_dt=datetime.now(timezone.utc) if now is None else now
    return max(0.0,(now_dt-ts).total_seconds())


class Ledger:
    def __init__(self,c):
        self.c=c
        c.executescript("""
            CREATE TABLE IF NOT EXISTS issues(
                id TEXT PRIMARY KEY, base TEXT NOT NULL, rev INTEGER NOT NULL, workflow TEXT, details TEXT);
            CREATE TABLE IF NOT EXISTS decisions(
                id TEXT PRIMARY KEY,item TEXT NOT NULL,payload TEXT NOT NULL,status TEXT NOT NULL,active INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY,value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS origins(reference TEXT PRIMARY KEY, item TEXT NOT NULL,
                payload TEXT NOT NULL, applied INTEGER NOT NULL DEFAULT 0);
        """)

    def receive(self,board):
        previous=self.c.execute("SELECT value FROM meta WHERE key='project'").fetchone()
        if previous and json.loads(previous[0])!=board['project']:raise ValueError("Source project changed")
        history=[]; ids=set()
        for r in board["rows"]:
            if r["group"]!="Delivery":
                history.append(r);continue
            ident=str(UUID(r["id"]))
            if ident in ids:raise ValueError("Duplicate source item")
            ids.add(ident)
            if "humanReview" in r or r["state"]=="Accepted":raise ValueError("Execution feed must not supply human decisions")
            latest=self.c.execute("SELECT base,rev FROM issues WHERE id=?",(ident,)).fetchone()
            encoded=json.dumps(r,ensure_ascii=False)
            if not latest:
                self.c.execute("INSERT INTO issues VALUES(?,?,?,NULL,NULL)",(ident,encoded,r["reviewRevision"]))
            else:
                prior=json.loads(latest["base"])
                if prior==r:continue
                # A new tracking timestamp doesn't invalidate the decision someone is making.
                hidden_internal_steps = board["project"] == "SAMPLE" and bool(prior.get("steps")) and r.get("steps") == []
                material=any(prior.get(k)!=r.get(k) for k in ("reviewRevision","title","state","basis","progress"))
                # Removing only the private step projection is not a new result.
                material=material or (not hidden_internal_steps and prior.get("steps")!=r.get("steps"))
                self.c.execute("""UPDATE issues SET base=?,rev=rev+?,
                    workflow=CASE WHEN ? THEN NULL ELSE workflow END WHERE id=?""",
                    (encoded,int(material),prior["state"]!=r["state"],ident))
                if material:self.clear_changes(ident)
        for key,val in (("project",board["project"]),("history",history),("source_ids",sorted(ids))):
            self.c.execute("INSERT OR REPLACE INTO meta VALUES(?,?)",(key,json.dumps(val)))

    def clear_changes(self,ident):
        self.c.execute("UPDATE decisions SET active=0 WHERE item=? AND active=1 AND json_extract(payload,'$.decision')='changes'",(ident,))

    def bootstrap(self,source,seed):
        if self.c.execute("SELECT 1 FROM meta LIMIT 1").fetchone():raise ValueError("Store is already initialized")
        if source["project"]!=seed["project"]:raise ValueError("Bootstrap project mismatch")
        self.receive(source)
        for row in seed["rows"]:
            if not self.c.execute("UPDATE issues SET rev=?, workflow=? WHERE id=?",
                                  (row["rev"],row["workflow"],row["id"])).rowcount:
                raise ValueError("Bootstrap item missing from execution feed")
        for r,active in seed["decisions"]:
            self.c.execute("INSERT INTO decisions VALUES(?,?,?,?,?)",
                           (r["id"],r["itemId"],json.dumps(r),"applied",int(active)))

    def ensure(self,key,title,data):
        if self.c.execute("SELECT 1 FROM issues WHERE json_extract(base,'$.key')=?",(key,)).fetchone():return
        ident=str(UUID(key[7:]))
        row={"id":ident,"key":key,"title":title,"state":"Queued","group":"Delivery","steps":[],
             "progress":{"done":0,"total":0},"reviewRevision":0}
        self.c.execute("INSERT INTO issues VALUES(?,?,1,NULL,NULL)",(ident,json.dumps(row)))

    def attach_sources(self,batch):
        project=json.loads(self.c.execute("SELECT value FROM meta WHERE key='project'").fetchone()[0])
        if project!=batch["project"]:raise ValueError("Source batch belongs to a different project")
        for r in batch["entries"]:
            ident=str(UUID(r["item_id"]));ref=r["reference"]
            if not self.c.execute("SELECT 1 FROM issues WHERE id=?",(ident,)).fetchone():
                raise ValueError("Select an existing issue; resolve historical duplicates before attaching a source")
            if not all(isinstance(r[k],str) and r[k].strip() for k in ("reference","reporter","description","note")):
                raise ValueError("The source receipt needs an identifier, reporter, quotation and source note")
            if datetime.fromisoformat(r["raised_at"]).utcoffset() is None:raise ValueError("Source time needs its original offset")
            old=self.c.execute("SELECT payload FROM origins WHERE reference=?",(ref,)).fetchone()
            if old and json.loads(old[0])!=r:raise ValueError("Source reference is already bound to different evidence")
            self.c.execute("INSERT OR IGNORE INTO origins(reference,item,payload) VALUES(?,?,?)",(ref,ident,json.dumps(r,ensure_ascii=False)))

    def apply_sources(self,b,rows):
        refs=[]; keys={}
        for row in rows:
            if b.value(row,"B").strip().casefold() in STATES:
                keys.setdefault(b.value(row,"Z"),[]).append(row)
        for origin in self.c.execute("SELECT * FROM origins WHERE applied=0"):
            item=self.c.execute("SELECT base FROM issues WHERE id=?",(origin["item"],)).fetchone()
            base=json.loads(item[0]); key=base["key"] if base["key"].startswith("intake:") else base["id"]
            matches=keys.get(key,[])
            if len(matches)!=1:continue
            row=matches[0];r=json.loads(origin["payload"]);when=datetime.fromisoformat(r["raised_at"])
            existing=issue_fields(b,row)
            if (existing["raised_by"] not in ("",r["reporter"]) or
                existing["description"] not in ("",base.get("basis",""),r["description"]) or
                existing["raised_at"] not in ("",when.replace(tzinfo=None).isoformat(timespec="minutes"))):
                continue  # A member has entered different metadata. Keep their edit and the pending source.
            b.set_issue(row,"D",r["reporter"]);b.set_issue(row,"F",r["description"])
            if not existing["raised_at"]:b.set_issued_at(row,when)
            note=b.value(row,"Y")
            if r["note"] not in note.splitlines():b.set_issue(row,"Y",(note+"\n"+r["note"]).strip())
            refs.append(origin["reference"])
        return refs

    def entries(self):
        included=set(json.loads(self.c.execute("SELECT value FROM meta WHERE key='source_ids'").fetchone()[0]))
        rows=[]
        for item in self.c.execute("SELECT * FROM issues ORDER BY rowid"):
            row=json.loads(item["base"])
            if row["id"] not in included and not row["key"].startswith("intake:"):continue
            row["reviewRevision"]=item["rev"]
            row["state"]=item["workflow"] or row["state"]
            h=self.review(item["id"])
            if h:
                row["humanReview"]={"at":h["at"],"decision":h["decision"]}
                row["state"]="Accepted" if h["decision"]=="accept" else "Changes needed"
            rows.append(row)
        return rows

    def report(self,web,state):
        if state=="Accepted" or web["state"]=="Accepted":return False
        changed=self.c.execute("UPDATE issues SET workflow=?,rev=rev+1 WHERE id=? AND rev=?",
                               (state,web["id"],web["reviewRevision"])).rowcount
        if changed:self.clear_changes(web["id"])
        return bool(changed)

    def details(self,item,data):
        self.c.execute("UPDATE issues SET details=? WHERE id=?",(json.dumps(data,ensure_ascii=False),item))

    def review(self,ident):
        row=self.c.execute("SELECT payload FROM decisions WHERE item=? AND active=1",(ident,)).fetchone()
        return json.loads(row[0]) if row else None

    def decide(self,r,reviewers):
        rid=str(UUID(r["id"]));ident=str(UUID(r["itemId"]))
        old=self.c.execute("SELECT payload,status FROM decisions WHERE id=?",(rid,)).fetchone()
        if old:
            if json.loads(old["payload"])!=r:raise ValueError("Receipt changed after delivery")
            return old["status"]
        if r["actor"].strip().casefold() not in reviewers or r["decision"] not in ("changes","accept") or (r["decision"]=="changes" and not r["note"].strip()):
            raise ValueError("Portal receipt is not from an authorized reviewer or has an invalid decision")
        item=next((v for v in self.entries() if v["id"]==ident),None)
        status="stale"
        if item and item["reviewRevision"]==r["revision"] and item["state"]!="Accepted":
            self.clear_changes(ident)
            self.c.execute("UPDATE issues SET rev=rev+1 WHERE id=?",(ident,))
            status="applied"
        self.c.execute("INSERT INTO decisions VALUES(?,?,?,?,?)",(rid,ident,json.dumps(r),status,int(status=="applied")))
        return status

    def publish(self,cfg):
        meta={r["key"]:json.loads(r["value"]) for r in self.c.execute("SELECT * FROM meta")}
        rows=self.entries()
        write_json(cfg["portal_board"],{"project":meta["project"],"rows":rows+meta["history"],"asOf":time.time()})
        feedback=[]
        for r in self.c.execute("SELECT * FROM issues"):
            base=json.loads(r["base"])
            if base["id"] not in meta["source_ids"] and not base["key"].startswith("intake:"):continue
            feedback.append({"id":r["id"],"key":base["key"],"title":base["title"],
                             "native":base["state"],"state":r["workflow"],
                             "details":json.loads(r["details"]) if r["details"] else None})
        receipts=[json.loads(r[0]) for r in self.c.execute("SELECT payload FROM decisions WHERE status='applied' ORDER BY rowid")]
        write_json(cfg["feedback"],{"project":meta["project"],"rows":feedback,"receipts":receipts})


class Drive:
    def __init__(self,cfg):
        self.remote=cfg["remote"];self.file_id=cfg["file_id"];self.recovery=Path(cfg["recovery"])
        self.recovery.mkdir(mode=0o700,parents=True,exist_ok=True)
        self.cmd=[*cfg["rclone"],"--drive-root-folder-id",cfg["folder_id"],"--retries","1","--low-level-retries","2","--log-level","ERROR"]
        self.last_mod_time=None

    def run(self,*args):
        return subprocess.run(self.cmd+list(args),capture_output=True,check=True,timeout=55).stdout

    def identity(self):
        meta=json.loads(self.run("lsjson","--stat",self.remote))
        if meta["ID"]!=self.file_id:raise ValueError("Workbook moved or replaced; check its Drive ID before writing")
        return meta["ModTime"],meta["Size"]

    def download(self):
        before=self.identity()
        data=self.run("cat",self.remote)
        if self.identity()!=before:raise OSError("Workbook changed during download")
        self.last_mod_time=before[0]
        return data

    def replace(self,original,candidate):
        if self.download()!=original:raise OSError("Workbook changed during reconciliation; retry using the current revision")
        suffix=Path(self.remote).suffix
        atom(self.recovery/("previous"+suffix),original)
        proposed=self.recovery/("proposed"+suffix);atom(proposed,candidate)
        self.run("copyto",str(proposed),self.remote,"--no-traverse","--ignore-times")
        if self.download()!=candidate:raise OSError("Drive content verification failed; previous and proposed files retained")


def portal(cfg,*args):
    p=subprocess.run(["python3",cfg["review_cli"],*args],capture_output=True,check=True,timeout=15)
    return json.loads(p.stdout) if p.stdout.strip() else None


def cycle(cfg,db,*,board_only=False,drive=None):
    ledger=Ledger(db)
    with db: ledger.receive(read(cfg["source"]))
    reviewers={e.casefold() for e in read(cfg["reviewers"])["emails"]}
    outcomes=[]
    with db:
        for r in portal(cfg,"pending"):
            outcomes.append((r["id"],ledger.decide(r,reviewers)))
    ledger.publish(cfg)
    for rid,state in outcomes:portal(cfg,"ack",rid,state)
    if board_only:return {"reviews":len(outcomes)}
    drive=Drive(cfg["drive"]) if drive is None else drive;path=Path(cfg["cache"])
    blank_intake_status=cfg.get("blank_intake_status")
    if blank_intake_status not in (None,"Open","In progress"):
        raise ValueError("blank_intake_status must be Open or In progress")
    write_idle_seconds=float(cfg.get("write_idle_seconds") or 0)
    if not math.isfinite(write_idle_seconds) or write_idle_seconds<0:
        raise ValueError("write_idle_seconds must be finite and non-negative")
    original=drive.download();atom(path,original);_,book,rows=prepare(path)
    idle=mod_age_seconds(getattr(drive,"last_mod_time",None))
    can_write=(write_idle_seconds<=0) or (idle is not None and idle>=write_idle_seconds)
    deferred=False
    with db:
        reserve_ids(book,rows,blank_intake_status=blank_intake_status)
        refs=ledger.apply_sources(book,rows)
        result=reconcile(book,rows,ledger,blank_intake_status=blank_intake_status)
        if book.changed:
            if can_write:
                candidate=book.bytes()
                drive.replace(original,candidate)
                atom(path,candidate)
                db.executemany("UPDATE origins SET applied=1 WHERE reference=?",[(r,) for r in refs])
            else:
                deferred=True
                db.rollback()
        else:
            db.executemany("UPDATE origins SET applied=1 WHERE reference=?",[(r,) for r in refs])
    if deferred:
        result.update(changed=False,from_excel=0,to_excel=0,writeDeferred=True)
    else:
        ledger.publish(cfg)
        result["writeDeferred"]=False
    if idle is not None:
        result["idleSeconds"]=round(idle,1)
    if write_idle_seconds>0:
        result["writeIdleSeconds"]=write_idle_seconds
    result["pendingSources"]=db.execute("SELECT count(*) FROM origins WHERE applied=0").fetchone()[0]
    host=os.uname().nodename if hasattr(os,"uname") else os.environ.get("COMPUTERNAME","unknown")
    result.update(at=time.time(),reviews=len(outcomes),host=host)
    write_json(cfg["health"],result)
    return result


if __name__=="__main__":
    import fcntl
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument("config")
    mode=parser.add_mutually_exclusive_group()
    mode.add_argument("--board-only",action="store_true")
    mode.add_argument("--bootstrap",metavar="SEED",help="Initialize an empty store with original review revisions and signed receipts")
    mode.add_argument("--record-sources",metavar="JSON",help="Bind original reports to existing issues using stable source references")
    args=parser.parse_args();cfg=read(args.config);os.umask(0o077)
    with Path(cfg["db"]+".lock").open("a") as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        db=sqlite3.connect(cfg["db"],timeout=20);db.row_factory=sqlite3.Row
        try:
            if args.bootstrap:
                ledger=Ledger(db)
                with db:ledger.bootstrap(read(cfg["source"]),read(args.bootstrap))
            elif args.record_sources:
                ledger=Ledger(db)
                with db:ledger.attach_sources(read(args.record_sources))
            else:print(json.dumps(cycle(cfg,db,board_only=args.board_only)))
        finally:db.close()
