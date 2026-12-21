"""Reconcile an Excel issue log in a Drive for desktop folder with its Toolkit member board."""
import argparse
from collections import Counter
from datetime import datetime, timedelta, timezone
import io
import json
import os
from pathlib import Path
import posixpath
import re
import time
from uuid import UUID, uuid4
import zipfile

from lxml import etree as ET
STATES = {s.casefold():s for s in ("Open","Queued","In progress","With YonCode","Investigating","Partial","Waiting","Blocked",
                                    "Changes needed","Awaiting review","Verified","Accepted")}
NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
ISSUE_DETAIL_COLUMNS = {"document_scope": ("B", "Document / scope"),
                        "field_control": ("C", "Field / control"),
                        "proposed_fix": ("D", "Proposed fix")}
def tag(name): return "{"+NS+"}"+name
def label(n):
    out=""
    while n: n,r=divmod(n-1,26);out=chr(65+r)+out
    return out


class Book:
    """Edit individual worksheet parts. Attachments, comments, drawings and other parts stay byte-for-byte intact."""
    def __init__(self,data):
        self.zip=zipfile.ZipFile(io.BytesIO(data))
        workbook=ET.fromstring(self.zip.read("xl/workbook.xml"))
        pr=workbook.find(tag("workbookPr"))
        self.date_epoch=datetime(1904,1,1) if pr is not None and pr.get("date1904") in ("1","true") else datetime(1899,12,30)
        rels={r.get("Id"):r.get("Target") for r in ET.fromstring(self.zip.read("xl/_rels/workbook.xml.rels"))}
        self.paths={}
        for s in workbook.find(tag("sheets")):
            target=rels[s.get("{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id")]
            self.paths[s.get("name")]=target.lstrip("/") if target.startswith("/") else posixpath.normpath("xl/"+target)
        self.parts={n:ET.fromstring(self.zip.read(self.paths[n])) for n in ("Issue log","Delivery steps") if n in self.paths}
        self.shared=[]
        if "xl/sharedStrings.xml" in self.zip.namelist():
            self.shared=["".join(si.itertext(tag("t"))) for si in ET.fromstring(self.zip.read("xl/sharedStrings.xml"))]
        self.changed=set()
        self.style_update=None
        self.issue_data=self.parts["Issue log"].find(tag("sheetData"))
        header=self.issue_data.find(f"{tag('row')}[@r='3']")
        self.has_issue_details=header is not None and all(
            self.cell_value(header,col)==name for col,name in ISSUE_DETAIL_COLUMNS.values())
        self.issue_columns={label(i):label(i+3) for i in range(2,28)} if self.has_issue_details else {}

    def physical_column(self,row,col):
        return self.issue_columns.get(col,col) if row.getparent() is self.issue_data else col

    def status_colors(self):
        # The extended issue log is customer-owned. Its progress, formatting and
        # Delivery steps are not a projection of the private execution ledger.
        if self.has_issue_details:return
        palette=[(("Open","Queued","Planned"),"E9EEF2"),(("With YonCode","In progress"),"DCECFB"),
                 (("Partial","Waiting","Investigating"),"FFF0CB"),(("Blocked","Changes needed"),"FADEDC"),
                 (("Awaiting review","Needs review"),"EEE4F8"),(("Verified",),"DAF1E9"),(("Accepted",),"BCE4CE")]
        styles=ET.fromstring(self.zip.read("xl/styles.xml"))
        dx=styles.find(tag("dxfs"))
        if dx is None:
            dx=ET.Element(tag("dxfs"))
            pos=next((i for i,e in enumerate(styles) if ET.QName(e).localname in ("tableStyles","colors","extLst")),len(styles))
            styles.insert(pos,dx)
        for name,end in (("Issue log","Y"),("Delivery steps","D")):
            if name not in self.parts:continue
            sheet=self.parts[name];area=f"A4:{end}1048576"
            groups=sheet.findall(tag("conditionalFormatting"))
            section=next((g for g in groups if g.get("sqref")==area),None)
            if section is None:
                section=ET.Element(tag("conditionalFormatting"),sqref=area)
                after=("dataValidations","hyperlinks","printOptions","pageMargins","pageSetup","headerFooter","rowBreaks","colBreaks","drawing","legacyDrawing","extLst")
                sheet.insert(next((i for i,e in enumerate(sheet) if ET.QName(e).localname in after),len(sheet)),section)
            present={r.findtext(tag("formula")) for r in section}
            priority=max((int(r.get("priority","0")) for r in sheet.iter(tag("cfRule"))),default=0)
            for states,color in palette:
                terms=[f'TRIM($B4)="{s}"' for s in states]
                formula=terms[0] if len(terms)==1 else "OR("+",".join(terms)+")"
                if formula in present:continue
                rgb="FF"+color
                cell=ET.Element(tag("dxf"));pattern=ET.SubElement(ET.SubElement(cell,tag("fill")),tag("patternFill"))
                ET.SubElement(pattern,tag("bgColor"),rgb=rgb)
                index=next((i for i,e in enumerate(dx) if len(e)==1 and e.find(f"{tag('fill')}/{tag('patternFill')}/{tag('bgColor')}[@rgb='{rgb}']") is not None),None)
                if index is None:
                    index=len(dx);dx.append(cell);dx.set("count",str(len(dx)));self.style_update=styles
                priority+=1
                rule=ET.SubElement(section,tag("cfRule"),type="expression",priority=str(priority),dxfId=str(index))
                ET.SubElement(rule,tag("formula")).text=formula
                self.changed.add(name)

    def value(self,row,col):
        return self.cell_value(row,self.physical_column(row,col))

    def cell_value(self,row,col):
        c=row.find(f"{tag('c')}[@r='{col}{row.get('r')}']")
        if c is None:return ""
        if c.get("t")=="inlineStr":return "".join(t.text or "" for t in c.iter(tag("t")))
        v=c.findtext(tag("v"),"")
        return self.shared[int(v)] if c.get("t")=="s" and v else v

    def set(self,row,col,value):
        return self.set_cell(row,self.physical_column(row,col),value)

    def set_cell(self,row,col,value):
        value="" if value is None else str(value)
        if self.cell_value(row,col)==value:return False
        ref=col+row.get("r"); c=row.find(f"{tag('c')}[@r='{ref}']")
        if c is None:
            c=ET.Element(tag("c"),r=ref)
            i=next((i for i,x in enumerate(row) if x.tag==tag("c") and (len(re.match('[A-Z]+',x.get("r"))[0]),re.match('[A-Z]+',x.get("r"))[0])>(len(col),col)),len(row))
            row.insert(i,c)
        for v in list(c):
            if v.tag in (tag("f"),tag("is"),tag("v")):c.remove(v)
        c.set("t","inlineStr")
        ET.SubElement(ET.SubElement(c,tag("is")),tag("t")).text=value
        return True

    def rows(self,name):
        if name not in self.parts:return []
        return [r for r in self.parts[name].find(tag("sheetData")).iterchildren(tag("row")) if int(r.get("r"))>=4]

    def set_issue(self,row,col,v):
        if self.set(row,col,v):self.changed.add("Issue log")

    def set_issued_at(self,row,when):
        # Excel stores local wall-clock time; keep the source offset separately in its receipt.
        serial=(when.replace(tzinfo=None)-self.date_epoch)/timedelta(days=1)
        self.set_issue(row,"E",str(serial))
        c=row.find(f"{tag('c')}[@r='{self.physical_column(row,'E')}{row.get('r')}']")
        for child in list(c):c.remove(child)
        c.set("t","n");ET.SubElement(c,tag("v")).text=str(serial)
        self.changed.add("Issue log")

    def next_issue(self):
        sd=self.parts["Issue log"].find(tag("sheetData"))
        rows=self.rows("Issue log")
        last=max((int(r.get("r")) for r in rows if any(c.find(tag("v")) is not None or c.find(tag("is")) is not None or c.find(tag("f")) is not None for c in r)),default=3)
        n=last+1
        row=next((r for r in rows if int(r.get("r"))==n),None)
        if row is None:row=ET.SubElement(sd,tag("row"),r=str(n))
        row.set("ht","44");row.set("customHeight","1")
        return row

    def format_exported_issue(self,row):
        # The editable log has preformatted date cells far below the styled body.
        # Copy body formats for machine-added records, without replacing user formats.
        first=self.parts["Issue log"].find(f"{tag('sheetData')}/{tag('row')}[@r='4']")
        if first is None or first is row:return
        styles={re.match("[A-Z]+",x.get("r"))[0]:x.get("s") for x in first.iterchildren(tag("c"))}
        for c in row.iterchildren(tag("c")):
            style=styles.get(re.match("[A-Z]+",c.get("r"))[0])
            if style and not c.get("s"):
                c.set("s",style);self.changed.add("Issue log")

    def outline(self,rows):
        if self.has_issue_details or "Delivery steps" not in self.parts:return
        sh=self.parts["Delivery steps"];sd=sh.find(tag("sheetData"));old=self.rows("Delivery steps")
        entries=[];expanded={}; current=None; parent_style={}; child_style={}
        for r in old:
            cells=tuple(self.value(r,c) for c in "ABCDE")
            child=r.get("outlineLevel")=="1" or cells[0].startswith("    ")
            if not child:
                current=cells[4]
            elif current:
                expanded[current]=r.get("hidden")!="1"
            entries.append((child,*cells))
            styles=child_style if child else parent_style
            if not styles:
                styles.update({re.match(r"[A-Z]+",c.get("r"))[0]:c.get("s") for c in r.iterchildren(tag("c")) if c.get("s")})
        wanted=[]
        for r in rows:
            wanted.append((False,r["title"],r["state"],progress(r),r.get("basis",""),r["id"]))
            wanted.extend((True,"    "+s["title"],s["state"],"","","") for s in r["steps"])
        if entries==wanted:return
        self.changed.add("Delivery steps")
        for r in old:sd.remove(r)
        pr=sh.find(tag("sheetPr"))
        if pr is None:pr=ET.Element(tag("sheetPr"));sh.insert(0,pr)
        op=pr.find(tag("outlinePr"))
        if op is None:op=ET.SubElement(pr,tag("outlinePr"))
        op.set("summaryBelow","0")
        sh.find(tag("sheetFormatPr")).set("outlineLevelRow","1")
        cols=sh.find(tag("cols"))
        if cols.find(f"{tag('col')}[@min='5']") is None:
            ET.SubElement(cols,tag("col"),min="5",max="5",hidden="1",width="0",customWidth="1")
        expanded_now=False
        for i,(child,*cells) in enumerate(wanted,4):
            row=ET.SubElement(sd,tag("row"),r=str(i),ht="32" if child else "37",customHeight="1")
            if child:
                row.set("outlineLevel","1");row.set("hidden","0" if expanded_now else "1")
            else:
                expanded_now=expanded.get(cells[4],False)
                if i-3<len(wanted) and wanted[i-3][0] and not expanded_now:row.set("collapsed","1")
            for col,val in zip("ABCDE",cells):
                self.set(row,col,val)
                c=row.find(f"{tag('c')}[@r='{col}{i}']")
                style=(child_style if child else parent_style).get(col)
                if c is not None and style:c.set("s",style)

    def bytes(self):
        buf=io.BytesIO()
        for n in self.changed:
            if self.has_issue_details and n=="Issue log":continue
            root=self.parts[n];dim=root.find(tag("dimension"))
            if dim is not None:
                last=max((int(r.get("r")) for r in root.find(tag("sheetData")) if r.tag==tag("row")),default=3)
                dim.set("ref",f"A1:{'AA' if n=='Issue log' else 'E'}{last}")
        edits={self.paths[n]:ET.tostring(self.parts[n],encoding="UTF-8",xml_declaration=True) for n in self.changed}
        if self.style_update is not None:
            edits["xl/styles.xml"]=ET.tostring(self.style_update,encoding="UTF-8",xml_declaration=True)
        with zipfile.ZipFile(buf,"w") as dest:
            for entry in self.zip.infolist():
                dest.writestr(entry,edits[entry.filename] if entry.filename in edits else self.zip.read(entry))
        result=buf.getvalue()
        with zipfile.ZipFile(io.BytesIO(result)) as check:
            if check.testzip():raise OSError("Workbook part failed its ZIP integrity check")
        return result


def progress(row):
    p=row["progress"];return f"{p['done']} / {p['total']}" if p["total"] else "Not planned"


def save_same_file(path,original,data,backup):
    # Keep the existing Drive file identity and sharing. Refuse to overwrite a local
    # edit made since reading; acquire an exclusive writer before comparing the bytes.
    if os.name=="nt":
        import ctypes, msvcrt
        from ctypes import wintypes
        create=ctypes.WinDLL("kernel32",use_last_error=True).CreateFileW
        create.argtypes=[wintypes.LPCWSTR,wintypes.DWORD,wintypes.DWORD,ctypes.c_void_p,wintypes.DWORD,wintypes.DWORD,wintypes.HANDLE]
        create.restype=wintypes.HANDLE
        handle=create(str(path),0xC0000000,1,None,3,0x80,None)
        if handle==ctypes.c_void_p(-1).value:raise ctypes.WinError(ctypes.get_last_error())
        f=os.fdopen(msvcrt.open_osfhandle(handle,os.O_RDWR|os.O_BINARY),"r+b")
    else:f=path.open("r+b")
    with f:
        if f.read()!=original:raise RuntimeError("Workbook changed during synchronization; retry next cycle")
        backup.parent.mkdir(parents=True,exist_ok=True);temp=backup.with_suffix(".tmp");temp.write_bytes(original);temp.replace(backup)
        try:
            f.seek(0);f.write(data);f.truncate();f.flush();os.fsync(f.fileno())
        except OSError:
            f.seek(0);f.write(original);f.truncate();f.flush();raise


def prepare(path):
    source=path.read_bytes();book=Book(source)
    rows=book.rows("Issue log");header=book.parts["Issue log"].find(f"{tag('sheetData')}/{tag('row')}[@r='3']")
    if [book.value(header,c) for c in ("A","B","C","F","Z","AA")]!=["Issue / task","Status","Progress","Issue description","Task ID","Last synced status"]:
        raise ValueError("Issue log headers changed; reconcile the column mapping before writing")
    return source,book,rows


def issue_fields(b,row):
    data={k:b.value(row,col) for k,col in (("title","A"),("raised_by","D"),("raised_at","E"),
          ("description","F"),("attachments","G"))}
    date=row.find(f"{tag('c')}[@r='{b.physical_column(row,'E')}{row.get('r')}']")
    if date is not None and date.get("t","n")=="n" and data["raised_at"]:
        data["raised_at"]=(b.date_epoch+timedelta(days=float(data["raised_at"]))).isoformat(timespec="minutes")
    sheet=b.paths["Issue log"]; relpath=posixpath.join(posixpath.dirname(sheet),"_rels",posixpath.basename(sheet)+".rels")
    if b.has_issue_details:
        data.update({key:b.cell_value(row,col) for key,(col,_) in ISSUE_DETAIL_COLUMNS.items()})
    link=b.parts["Issue log"].find(f"{tag('hyperlinks')}/{tag('hyperlink')}[@ref='{b.physical_column(row,'G')}{row.get('r')}']")
    if link is not None and relpath in b.zip.namelist():
        rid=link.get("{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id")
        rel=next((r for r in ET.fromstring(b.zip.read(relpath)) if rid and r.get("Id")==rid),None)
        if rel is not None:data["attachment_url"]=rel.get("Target")
    return data


def store_details(store,item,data):
    encoded=json.dumps(data,ensure_ascii=False,sort_keys=True)
    with store.tx() as con:
        con.execute("CREATE TABLE IF NOT EXISTS dsh_issue_details (item_id TEXT PRIMARY KEY REFERENCES items(id), details TEXT NOT NULL)")
        old=con.execute("SELECT details FROM dsh_issue_details WHERE item_id=?",(item,)).fetchone()
        if not old or old[0]!=encoded:
            con.execute("INSERT OR REPLACE INTO dsh_issue_details VALUES(?,?)",(item,encoded))
            store.event(con,store.row(con,"items",item)["task_id"],item,"issue_details_updated",{})


def reported(store,ident,state,base,rev):
    from planning import latest_review, revision, schema
    with store.tx() as con:
        schema(con); existing=latest_review(con,ident)
        if state=="Accepted" or (existing and existing["decision"]=="accept"):return False
        plan=con.execute("SELECT plan_id FROM dsh_item_plans WHERE item_id=?",(ident,)).fetchone()
        if revision(con,ident,plan[0] if plan else None)!=rev: return False
        con.execute("""CREATE TABLE IF NOT EXISTS dsh_issue_workflow(
            item_id TEXT PRIMARY KEY REFERENCES items(id),native_state TEXT NOT NULL,state TEXT NOT NULL)""")
        con.execute("INSERT OR REPLACE INTO dsh_issue_workflow VALUES(?,?,?)",(ident,base,state))
        item=store.row(con,"items",ident)
        store.event(con,item["task_id"],ident,"issue_status_changed",{"state":state,"source":"issue_log"})
        store._ingest_locked(con,item["task_id"],f"issue-log:{ident}:{rev}:{state}","issue_status",
                             {"item_id":ident,"status":state},time.time())
        return True


def validate_blank_intake_status(value):
    if value not in (None,"Open","In progress"):
        raise ValueError("blank_intake_status must be Open or In progress")


def reserve_ids(b,rows,*,blank_intake_status=None):
    validate_blank_intake_status(blank_intake_status)
    for r in rows:
        status=b.value(r,"B").strip().casefold()
        new_issue=blank_intake_status and not status and b.value(r,"A").strip() and not b.value(r,"AA")
        if (status in STATES or new_issue) and not b.value(r,"Z"):
            b.set_issue(r,"Z","intake:"+str(uuid4()))


class NativeLedger:
    def __init__(self,store,cfg):
        self.store,self.cfg=store,cfg

    def ensure(self,key,title,data):
        intake=self.cfg["issue_log"]["intake"]
        with self.store.tx() as con:
            if con.execute("SELECT 1 FROM items WHERE task_id=? AND key=?",(intake,key)).fetchone():return
        self.store.add_item(intake,key,title,payload={"criteria":data["description"].strip(),
            "reported_by":data["raised_by"],"reported_at":data["raised_at"],"attachment":data["attachments"]})

    def entries(self):
        from bridge import public_board
        from planning import decorate
        raw=public_board(self.store,self.cfg)
        self.native={r["id"]:("Verified" if r["state"]=="Accepted" else r["state"]) for r in raw["rows"] if r["group"]=="Delivery"}
        return [r for r in decorate(self.store,raw)["rows"] if r["group"]=="Delivery"]

    def report(self,web,state):
        return reported(self.store,web["id"],state,self.native[web["id"]],web["reviewRevision"])

    def details(self,item,data):
        store_details(self.store,item,data)

    def review(self,item):
        from planning import latest_review
        with self.store.tx() as con:return latest_review(con,item)


def reconcile(b,rows,ledger,*,blank_intake_status=None):
    validate_blank_intake_status(blank_intake_status)
    b.status_colors()
    counts=Counter(b.value(r,"Z") for r in rows if b.value(r,"Z"))
    eligible=[]
    for r in rows:
        status=b.value(r,"B").strip().casefold()
        if status in STATES:
            eligible.append((r,STATES[status]))
        elif blank_intake_status and not status and b.value(r,"Z").startswith("intake:") and b.value(r,"A").strip() and not b.value(r,"AA"):
            eligible.append((r,blank_intake_status))
    for r,_ in eligible:
        key=b.value(r,"Z")
        if not key.startswith("intake:") or counts[key]!=1:continue
        try: UUID(key[7:])
        except ValueError: continue
        title=b.value(r,"A").strip() or ("Issue "+key[7:15])
        ledger.ensure(key,title[:160],issue_fields(b,r))
    projected=ledger.entries()
    keys={r["key"] if r["key"].startswith("intake:") else r["id"]:r for r in projected}
    inbound=outbound=conflicts=0;shown=[]
    for r,sheet in eligible:
        key=b.value(r,"Z");web=keys.get(key);baseline=b.value(r,"AA");note=b.value(r,"H").strip()
        if counts[key]>1 or not web:
            b.set_issue(r,"H","Duplicate task ID. Keep the original row." if counts[key]>1 else "Unknown task ID. Check the row before syncing.")
            conflicts+=1;continue
        target=web["state"];ident=web["id"]
        if target=="Accepted":pass
        elif sheet=="Accepted":
            b.set_issue(r,"H","Sign off on the Delivery page. Excel cannot accept on a reviewer's behalf.")
            sheet=target
        elif sheet!=target and (sheet!=baseline or not baseline):
            if baseline and target!=baseline and note.casefold() not in ("use excel","use webpage"):
                b.set_issue(r,"H",f"Webpage: {target}. Enter Use Excel or Use webpage here to resolve.")
                conflicts+=1;shown.append(web);continue
            if note.casefold()!="use webpage":
                if not ledger.report(web,sheet):
                    conflicts+=1;continue
                inbound+=1;target=sheet;web["state"]=target
        if sheet!="Accepted" and not (b.value(r,"H").startswith("Sign off on") and b.value(r,"B").strip().casefold()=="accepted"):
            b.set_issue(r,"H","")
        if b.value(r,"B")!=target:outbound+=1
        b.set_issue(r,"B",target);b.set_issue(r,"AA",target)
        if not b.has_issue_details:b.set_issue(r,"C",progress(web))
        if not b.value(r,"A"):b.set_issue(r,"A",web["title"])
        if not key.startswith("intake:") and not b.has_issue_details:b.format_exported_issue(r)
        ledger.details(ident,issue_fields(b,r))
        if web.get("humanReview"):
            hr=ledger.review(ident)
            if hr:
                b.set_issue(r,"V",hr["actor"]);b.set_issue(r,"W",datetime.fromtimestamp(hr["at"],timezone.utc).strftime("%Y-%m-%d %H:%M UTC"));b.set_issue(r,"X","Accepted" if hr["decision"]=="accept" else "Changes requested")
        shown.append(web)
    for key,web in keys.items():
        if b.has_issue_details:break
        if key in counts:continue  # An existing blank or unknown state is deliberately untouched.
        if web["state"].casefold() not in STATES:continue
        r=b.next_issue()
        for col,val in (("A",web["title"]),("B",web["state"]),("C",progress(web)),("F",web.get("basis","")),("Z",key),("AA",web["state"])):
            b.set_issue(r,col,val)
        b.format_exported_issue(r)
        shown.append(web);outbound+=1
    b.outline(shown)
    return {"linked":len(shown),"from_excel":inbound,"to_excel":outbound,"conflicts":conflicts,"changed":bool(b.changed)}


def sync(store,cfg):
    if cfg.get("member_board",{}).get("cloud"):
        raise ValueError("The cloud issue service owns this workbook. Read the toolkit overview or mirror its feedback; do not run a desktop writer.")
    path=Path(cfg["issue_log"]["path"]);backup=Path(cfg["db"]).parent/"issue-log-recovery"/path.name
    if not path.is_file():raise FileNotFoundError("Drive issue log unavailable: "+str(path))
    if (path.parent/("~$"+path.name)).exists():raise OSError("Excel has the workbook open for editing")
    original,b,rows=prepare(path)
    reserve_ids(b,rows)
    if b.changed:
        save_same_file(path,original,b.bytes(),backup);original,b,rows=prepare(path)
    result=reconcile(b,rows,NativeLedger(store,cfg))
    if b.changed:save_same_file(path,original,b.bytes(),backup)
    return result


if __name__=="__main__":
    from bridge import load,worker_lock
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument("config",type=Path)
    cfg,store=load(parser.parse_args().config)
    with worker_lock(Path(cfg["db"]).with_name("issue-log-sync.lock")) as owner:
        if owner:
            res=sync(store,cfg)
            # Last successful run is private and independent of workbook revisions.
            health=Path(cfg["db"]).parent/"issue-log-sync-status.json"
            temp=health.with_suffix(".tmp");temp.write_text(json.dumps(dict(res,at=time.time())),encoding="utf-8");temp.replace(health)
            print(json.dumps(res))
