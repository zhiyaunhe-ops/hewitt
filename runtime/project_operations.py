"""Backend PM work orders: impact plans, host scheduling and specialist requests."""
import argparse
import base64
from contextlib import closing
from concurrent.futures import ThreadPoolExecutor
from email.message import EmailMessage
from email.policy import default as mail_policy
import json
import hashlib
from pathlib import Path
import re
import sqlite3
import threading
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.request import Request, urlopen
from urllib.parse import urlencode
import uuid

from runtime import Store, TaskError, packed
from providers import load_provider

SCHEMA='''
CREATE TABLE IF NOT EXISTS pm_nodes(id TEXT PRIMARY KEY,value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS pm_catalog(project_id TEXT NOT NULL,key TEXT NOT NULL,value TEXT NOT NULL,PRIMARY KEY(project_id,key));
CREATE TABLE IF NOT EXISTS pm_changes(project_id TEXT NOT NULL,change_key TEXT NOT NULL,task_id TEXT NOT NULL,PRIMARY KEY(project_id,change_key));
CREATE TABLE IF NOT EXISTS pm_assignments(item_id TEXT PRIMARY KEY,node_id TEXT NOT NULL,starts REAL NOT NULL,ends REAL NOT NULL,estimate TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS pm_results(id TEXT PRIMARY KEY,project_id TEXT NOT NULL,item_id TEXT NOT NULL,node_id TEXT NOT NULL,value TEXT NOT NULL,created REAL NOT NULL,notified INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS pm_mail(item_id TEXT PRIMARY KEY,value TEXT NOT NULL);
'''

class Operations:
    def __init__(self, db, *, allow_outbound=False):
        path = Path(db).resolve()
        if path.is_file():
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as con:
                tables = {row[0] for row in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                if tables and not {'pm_nodes', 'pm_changes', 'pm_assignments', 'pm_results'} <= tables:
                    raise TaskError('Use a dedicated PM pilot database; never attach the live Hewitt ledger')
        self.store = Store(path)
        self.allow_outbound = allow_outbound
        with self.store.tx() as con:
            con.executescript(SCHEMA)

    def register_node(self,node):
        if node['transport'] not in ('local','email'):raise TaskError('transport must be local/email')
        if int(node['slots'])<1:raise TaskError('slots must be positive')
        with self.store.tx() as con:
            con.execute('INSERT INTO pm_nodes VALUES(?,?) ON CONFLICT(id) DO UPDATE SET value=excluded.value',(node['id'],packed(node)))
        return node

    def catalogue(self,project_id,entries=None):
        with self.store.tx() as con:
            for entry in entries or []:
                con.execute('INSERT INTO pm_catalog VALUES(?,?,?) ON CONFLICT(project_id,key) DO UPDATE SET value=excluded.value',(project_id,entry['key'],packed(entry)))
            return [json.loads(r['value']) for r in con.execute('SELECT value FROM pm_catalog WHERE project_id=?',(project_id,))]

    def plan(self,project_id,change_key,title,goal,changed_features,cases=None,source_refs=None,revision_key='initial'):
        with self.store.tx() as con:
            old=con.execute('SELECT task_id FROM pm_changes WHERE project_id=? AND change_key=?',(project_id,change_key)).fetchone()
        if old and cases is None:return self.store.get_task(old['task_id'])
        catalog={e['key']:e for e in self.catalogue(project_id)}
        affected=set(changed_features)
        while True:
            more={k for k,e in catalog.items() if set(e.get('depends_on',[])) & affected}
            if more<=affected:break
            affected|=more
        definitions=list(cases or [])
        if not definitions:
            for key in sorted(affected):
                entry=catalog.get(key)
                if entry and entry.get('cases'):
                    definitions.extend({**c,'key':key+':'+c['key'],'feature':key,
                        'depends_on':[key+':'+dep for dep in c.get('depends_on',[])]} for c in entry['cases'])
                else:
                    definitions.append({'key':'learn:'+key,'title':'查清 '+key+' 的配置与验证方法',
                        'work_kind':'research','required_capabilities':['research'],'estimated_seconds':900,
                        'estimate_basis':'initial planning estimate; no execution history',
                        'feature':key,'expected':'给出带来源的配置入口、依赖及可执行验证步骤',
                        'knowledge_sources':['ikm','yonzone'],'depends_on':[]})
        task=self.store.get_task(old['task_id']) if old else self.store.create_task(title,goal,project_tag=project_id)
        steps=[]
        for case in definitions:
            if case['work_kind'] not in ('research','configure','verify','consult'):raise TaskError('Unknown work kind')
            if case['estimated_seconds']<=0:raise TaskError('Provide a positive planning estimate')
            known=catalog.get(case.get('feature'),{})
            steps.append({'key':case['key'],'title':case['title'],
                'kind':'browser' if 'browser' in case['required_capabilities'] else 'manual',
                'depends_on':case.get('depends_on',[]),
                'payload':{'pm':{**case,'project_id':project_id,'change_key':change_key,
                    'source_refs':[*known.get('source_refs',[]),*case.get('source_refs',[]),*(source_refs or [])],
                    'known_configuration':known.get('current_configuration'),
                    'knowledge_status':known.get('knowledge_status','unverified'),'affected_features':sorted(affected),
                    'impact_basis':'catalogue dependencies; uncatalogued features require research',
                    'instructions':'Study the saved sources before acting. Research/consult work must not run tests or browser tools. For verification, record actual business observations, environment and expected result. On failure, retain the failure and investigate YonZone; do not mark configuration or acceptance complete. CI tests run only on gpt-6-luna with low reasoning; visual acceptance belongs to the user.'}}})
        self.store.set_plan(task['id'],'pm:'+change_key+':'+revision_key,steps)
        self.store.configure_task(task['id'],enabled=True)
        with self.store.tx() as con:
            con.execute('INSERT OR IGNORE INTO pm_changes VALUES(?,?,?)',(project_id,change_key,task['id']))
        self.schedule(project_id)
        return self.store.get_task(task['id'])

    def consult(self,project_id,request_key,question,attempted,source_refs=None,estimated_seconds=900):
        return self.plan(project_id,request_key,'Codex 求助：'+question[:80],question,[],[{
            'key':'consult','title':question,'work_kind':'consult','required_capabilities':['codex'],
            'estimated_seconds':estimated_seconds,'estimate_basis':'initial bounded consultation estimate',
            'question':question,'attempted':attempted,'expected':'带来源的答复、未决点和可执行下一步；不替代实施或验收',
            'instructions':'Answer the question using the supplied sources and attempted approaches. Do not run tests or browsers. Save a concise report and actual source references. Do not modify business systems.'}],source_refs)

    def _nodes(self,con):return [json.loads(r['value']) for r in con.execute('SELECT value FROM pm_nodes ORDER BY id')]

    def _items(self,con,project_id=None):
        return [self.store.decode(r) for r in con.execute('''SELECT i.* FROM items i JOIN pm_changes c ON c.task_id=i.task_id
            WHERE (? IS NULL OR c.project_id=?) ORDER BY i.rowid''',(project_id,project_id)) if not self.store._is_obsolete(con,r['id'])]

    def _estimate(self,con,item):
        pm=item['payload']['pm'];samples=[]
        for row in con.execute('SELECT value FROM pm_results WHERE node_id<>\'\''):
            result=json.loads(row['value'])
            if result.get('decision')=='done' and result.get('work_kind')==pm['work_kind'] and result.get('feature')==pm.get('feature') and result.get('elapsed_seconds',0)>0:
                samples.append(result['elapsed_seconds'])
        return {'seconds':sum(samples)/len(samples) if samples else pm['estimated_seconds'],
            'basis':'observed mean' if samples else pm['estimate_basis'],'samples':len(samples)}

    def schedule(self,project_id=None):
        now=time.time();scheduled=[]
        with self.store.tx() as con:
            nodes=[n for n in self._nodes(con) if n.get('enabled',True)]
            slots={n['id']:[max(now,n.get('available_at',now))]*n['slots'] for n in nodes}
            for row in con.execute("SELECT a.* FROM pm_assignments a JOIN items i ON i.id=a.item_id WHERE i.state='running'"):
                if row['node_id'] in slots:
                    times=slots[row['node_id']];idx=min(range(len(times)),key=times.__getitem__)
                    times[idx]=max(now,row['ends'])
            items=self._items(con,project_id);ends={i['id']:now for i in items if i['state']=='completed'}
            for row in con.execute("SELECT a.item_id,a.ends FROM pm_assignments a JOIN items i ON i.id=a.item_id WHERE i.state='running'"):
                ends[row['item_id']]=max(now,row['ends'])
            remaining=[i for i in items if i['state']=='pending']
            while remaining:
                progress=False
                for item in remaining[:]:
                    if not set(item['deps'])<=ends.keys():continue
                    pm=item['payload']['pm'];estimate=self._estimate(con,item)
                    candidates=[n for n in nodes if set(pm['required_capabilities'])<=set(n['capabilities'])]
                    if pm['work_kind']=='verify':
                        candidates=[n for n in candidates if n.get('model')=='gpt-6-luna' and n.get('reasoning_effort')=='low']
                    if not candidates:
                        con.execute('DELETE FROM pm_assignments WHERE item_id=?',(item['id'],))
                        scheduled.append({'item_id':item['id'],'state':'waiting-for-capability',
                            'required':pm['required_capabilities'],'verification_model':'gpt-6-luna/low' if pm['work_kind']=='verify' else None})
                        remaining.remove(item);progress=True;continue
                    ready=max([now,*[ends[d] for d in item['deps']]])
                    node=min(candidates,key=lambda n:max(ready,min(slots[n['id']])))
                    times=slots[node['id']];idx=min(range(len(times)),key=times.__getitem__)
                    start=max(ready,times[idx]);end=start+estimate['seconds'];times[idx]=end;ends[item['id']]=end
                    con.execute('INSERT INTO pm_assignments VALUES(?,?,?,?,?) ON CONFLICT(item_id) DO UPDATE SET node_id=excluded.node_id,starts=excluded.starts,ends=excluded.ends,estimate=excluded.estimate',
                        (item['id'],node['id'],start,end,packed(estimate)))
                    scheduled.append({'item_id':item['id'],'node_id':node['id'],'start':start,'end':end,'estimate':estimate})
                    remaining.remove(item);progress=True
                if not progress:break
            scheduled.extend({'item_id':i['id'],'state':'waiting-for-dependency'} for i in remaining)
        return scheduled

    def claim(self,node_id):
        with self.store.tx() as con:
            node=json.loads(con.execute('SELECT value FROM pm_nodes WHERE id=?',(node_id,)).fetchone()['value'])
            if not node.get('enabled',True):return None
            self.store.recover_locked(con)
            active=con.execute("SELECT COUNT(*) FROM items i JOIN pm_assignments a ON a.item_id=i.id WHERE a.node_id=? AND i.state='running'",(node_id,)).fetchone()[0]
            if active>=node['slots']:return None
            rows=con.execute("SELECT a.*,i.task_id FROM pm_assignments a JOIN items i ON i.id=a.item_id WHERE a.node_id=? AND i.state='pending' ORDER BY a.starts",(node_id,)).fetchall()
            for row in rows:
                candidate=self.store.decode(self.store.row(con,'items',row['item_id']))['payload']['pm']
                if not set(candidate['required_capabilities'])<=set(node['capabilities']):continue
                if candidate['work_kind']=='verify' and (node.get('model')!='gpt-6-luna' or node.get('reasoning_effort')!='low'):continue
                item = self.store._claim_locked(con, row['task_id'], 'pm:'+node_id, 300,
                    eligible=lambda _, candidate: candidate['id'] == row['item_id'])
                if item:
                    con.execute('UPDATE pm_assignments SET starts=?,ends=? WHERE item_id=?',(time.time(),time.time()+json.loads(row['estimate'])['seconds'],item['id']))
                    break
            else:return None
        context=self.store.resume_packet(item['id'],item['claim_token'])
        context['host']={'id':node_id,'platform':node['platform']}
        if item['payload']['pm']['work_kind']=='verify':context['execution_profile']={'model':'gpt-6-luna','reasoning_effort':'low'}
        return context

    def report(self,node_id,item_id,claim_token,result,receipt_id,elapsed_seconds=0):
        if not isinstance(receipt_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,100}', receipt_id):
            raise TaskError('The receipt ID must be an opaque portable identifier')
        with self.store.tx() as con:
            old=con.execute('SELECT value FROM pm_results WHERE id=?',(receipt_id,)).fetchone()
            if old:return json.loads(old['value'])
            item=self.store.decode(self.store.owned(con,item_id,claim_token))
            assignment=con.execute('SELECT node_id FROM pm_assignments WHERE item_id=?',(item_id,)).fetchone()
            if not assignment or assignment['node_id']!=node_id:raise TaskError('Result must come from the assigned host')
        pm=item['payload']['pm'];decision=result['decision'];checkpoint=result.get('checkpoint') or item['checkpoint']
        if result.get('artifacts'):
            folder=Path(self.store.get_task(item['task_id'])['output_folder'])
            transferred={}
            manifests=[]
            for index,artifact in enumerate(result['artifacts']):
                data=base64.b64decode(artifact['bytes_base64']);digest=hashlib.sha256(data).hexdigest()
                if digest!=artifact['sha256']:raise TaskError('Transferred artifact bytes differ from the observed file')
                target=folder/(receipt_id+'-'+str(index)+'-'+Path(artifact['name']).name);target.write_bytes(data)
                transferred[artifact['source_path']]=str(target)
                manifests.append({'host_id':node_id,'source_path':artifact['source_path'],'path':str(target),'sha256':digest,'size':len(data)})
            for entries in [checkpoint.get('deliveries',[]),(result.get('evidence') or {}).get('deliveries',[])]:
                for entry in entries:
                    if entry.get('path') in transferred:
                        entry['source_host']=node_id;entry['source_path']=entry['path'];entry['path']=transferred[entry['path']]
            result={**result,'artifacts':manifests}
        self.store.checkpoint(item_id,claim_token,checkpoint)
        if decision=='done':
            if item['kind']=='browser':
                # The registered Windows observer reads its own loopback Bridge.
                self._browser_receipt(node_id,item,claim_token,result['recorder_receipt'])
            else:self.store.complete(item_id,claim_token,result['evidence'])
        elif decision=='failed':
            self.store.defer(item_id,claim_token,checkpoint,result['note'],blocked=True)
            self.store.add_item(item['task_id'],'diagnose:'+item['key']+':'+str(item['attempt']),
                '核查失败原因：'+item['title'],payload={'pm':{**pm,'work_kind':'research',
                    'required_capabilities':['research'],'estimated_seconds':900,'estimate_basis':'initial diagnosis estimate',
                    'knowledge_sources':['yonzone','ikm'],'failure':result,'original_item_id':item_id,
                    'expected':'给出带来源的失败原因、适用配置与下一步；保留原失败case，不自动重跑'}})
        else:self.store.defer(item_id,claim_token,checkpoint,result['note'],wake_at=result.get('wake_at'),wait_for=result.get('wait_for'),blocked=decision=='blocked')
        record={'receipt_id':receipt_id,'task_id':item['task_id'],'item_id':item_id,'node_id':node_id,'decision':decision,
            'work_kind':pm['work_kind'],'feature':pm.get('feature'),'elapsed_seconds':elapsed_seconds,
            'result':result,'project_id':pm['project_id']}
        with self.store.tx() as con:
            con.execute('INSERT INTO pm_results VALUES(?,?,?,?,?,?,0)',(receipt_id,pm['project_id'],item_id,node_id,packed(record),time.time()))
        return record

    def _browser_receipt(self,node_id,item,token,receipt):
        run=receipt['envelope'].get('data',{});feedback=run.get('feedback') or {};v=feedback.get('verification') or {}
        if (receipt['host_id']!=node_id or receipt['envelope'].get('ok') is not True or run.get('status')!='completed'
            or feedback.get('outcome')!='succeeded' or run.get('pendingCommands') or run.get('feedbackRequired') is not False
            or feedback.get('decision') not in ('confirmed','learned','corrected','no-change')
            or not v.get('commandId') or v['commandId'] not in feedback.get('evidenceCommandIds',[])
            or 'path' not in v or 'equals' not in v):raise TaskError('Windows observer did not return a completed business-verified Recorder run')
        run_id=str(uuid.UUID(run['memoryRunId']))
        if item['checkpoint'].get('memory_run_id') and item['checkpoint']['memory_run_id']!=run_id:raise TaskError('Recorder run differs from checkpoint')
        with self.store.tx() as con:
            old=con.execute('SELECT item_id FROM runs WHERE run_id=?',(run_id,)).fetchone()
            if old and old['item_id']!=item['id']:raise TaskError('Recorder run already credited')
            if old:return
            current=self.store.owned(con,item['id'],token)
            source='host://'+node_id+'/recorder/memory/runs/'+run_id
            con.execute('INSERT INTO runs VALUES(?,?,?,?)',(source,run_id,item['id'],packed(run)))
            self.store.completed(con,current,{'source':source,'summary':feedback.get('note','Remote business observation'),
                'observer_host':node_id,'observer_bridge':receipt['bridge_url'],'observed_at':receipt['observed_at'],'memory_run':run})

    def mail_request(self,node_id,center_url,from_account='yonyou',send=False):
        with self.store.tx() as con:
            node=json.loads(con.execute('SELECT value FROM pm_nodes WHERE id=?',(node_id,)).fetchone()['value'])
            done={r['id'] for r in con.execute("SELECT id FROM items WHERE state='completed'")}
            ready=[{**self.store.decode(r),'estimate':json.loads(r['estimate'])} for r in con.execute('''SELECT i.*,a.estimate FROM items i
                JOIN pm_assignments a ON a.item_id=i.id LEFT JOIN pm_mail m ON m.item_id=i.id
                WHERE a.node_id=? AND i.state='pending' AND m.item_id IS NULL ORDER BY a.starts''',(node_id,)) if set(json.loads(r['deps']))<=done]
        if not node.get('address'):return {'state':'waiting-for-node-mailbox','node_id':node_id}
        if not ready:return {'state':'idle','node_id':node_id}
        packet={'protocol':'pm-work/1','node_id':node_id,'center_url':center_url,'operation':'claim',
            'cases':[{'item_id':i['id'],'title':i['title'],'estimate':i['estimate'],'work_order':i['payload']['pm']} for i in ready],
            'instructions':'Wake this registered node; claim one ready case from the central task API. Reply with the same item/claim identity, actual observations and source references. Do not create a separate task database.'}
        body=json.dumps(packet,ensure_ascii=False,indent=2)
        message=EmailMessage(policy=mail_policy);message['To']=node['address'];message['Subject']='[PM-WORK] '+node_id;message.set_content(body)
        if not send:return {'state':'prepared','mail':message.as_string(),'packet':packet}
        if not self.allow_outbound:
            raise TaskError('PM outbound delivery requires explicit operator enablement')
        data=urlencode({'from_account':from_account,'to':node['address'],'subject':str(message['Subject']),
            'body':body,'client_token':'pm-work:'+node_id+':'+str(int(time.time()//300))}).encode()
        with urlopen(Request('http://127.0.0.1:8791/api/send',data=data),timeout=30) as response:delivery=json.load(response)
        with self.store.tx() as con:
            for item in ready:con.execute('INSERT INTO pm_mail VALUES(?,?)',(item['id'],packed({'packet':packet,'delivery':delivery})))
        return delivery

    def notifications(self,ack=None):
        with self.store.tx() as con:
            if ack:con.execute('UPDATE pm_results SET notified=1 WHERE id=?',(ack,))
            return [json.loads(r['value']) for r in con.execute('SELECT value FROM pm_results WHERE notified=0 ORDER BY created')]

    def task(self,action,arguments):
        return self.store.call(action,arguments)

    def status(self,project_id=None):
        with self.store.tx() as con:
            return {'nodes':self._nodes(con),'items':self._items(con,project_id),
                'results':[json.loads(r['value']) for r in con.execute('SELECT value FROM pm_results WHERE (? IS NULL OR project_id=?) ORDER BY created DESC LIMIT 30',(project_id,project_id))]}

    def call(self,operation,arguments):
        if operation not in ('register_node','catalogue','plan','consult','schedule','claim','report','mail_request','notifications','status','task'):raise TaskError('Unknown PM operation')
        return getattr(self,operation)(**arguments)

def execute(ops,node):
    context=ops.claim(node['id'])
    if not context:return
    item=context['item'];started=time.time();provider=load_provider(node['provider_path'])
    context['runtime_cli']=[sys.executable,str(Path(__file__).with_name('app.py')),'--db',ops.store.db,'call']
    context['runtime_instructions']='The exact native toolkit CLI argv prefix is in runtime_cli. Append get_task, checkpoint or set_validator and pass that action’s arguments as stdin JSON. Use the existing claimed task/item and its database. The scheduler owns final completion; do not complete or release the claim. These tools are available through this CLI even when no task MCP tools are installed.'
    attempt=ops.store.attempt_start(item['id'],item['claim_token'],provider.name)
    try:
        result=provider.run(context,attempt['id'],timeout=1800,
            on_tick=lambda:ops.store.heartbeat(item['id'],item['claim_token']),
            on_event=lambda e:ops.store.attempt_event(attempt['id'],e))
        record=ops.report(node['id'],item['id'],item['claim_token'],result,attempt['id'],time.time()-started)
        ops.store.attempt_finish(attempt['id'],result['decision'],{'receipt_id':record['receipt_id']},result.get('usage'))
    except Exception as error:
        ops.store.abandon(item['id'],item['claim_token'],str(error))
        ops.store.attempt_finish(attempt['id'],'unknown',{'error':str(error)})
        pm=item['payload']['pm']
        record={'receipt_id':attempt['id'],'task_id':item['task_id'],'item_id':item['id'],'node_id':node['id'],
            'decision':'unknown','work_kind':pm['work_kind'],'feature':pm.get('feature'),
            'elapsed_seconds':time.time()-started,'result':{'error':str(error)},'project_id':pm['project_id']}
        with ops.store.tx() as con:
            con.execute('INSERT INTO pm_results VALUES(?,?,?,?,?,?,0)',(attempt['id'],pm['project_id'],item['id'],node['id'],packed(record),time.time()))

def serve(ops, host, port, *, run_workers=False):
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            try:
                size = int(self.headers['Content-Length'])
                if not 1 <= size <= 16 * 1024 * 1024:
                    raise TaskError('Unsupported PM request size')
                body=json.loads(self.rfile.read(size))
                data={'ok':True,'data':ops.call(body['operation'],body.get('arguments',{}))};code=200
            except Exception as error:data={'ok':False,'error':str(error)};code=400
            wire=json.dumps(data,ensure_ascii=False).encode();self.send_response(code);self.send_header('Content-Type','application/json');self.end_headers();self.wfile.write(wire)
        def do_GET(self):
            wire=json.dumps({'ok':True,'data':ops.status()},ensure_ascii=False).encode()
            self.send_response(200);self.send_header('Content-Type','application/json');self.end_headers();self.wfile.write(wire)
        def log_message(self,*args):pass
    def workers():
        with ThreadPoolExecutor(max_workers=8) as pool:
            running={}
            while True:
                ops.schedule()
                for result in ops.notifications() if ops.allow_outbound else []:
                    try:
                        request=Request('http://127.0.0.1:3082/orchestrator/api/projects/'+result['project_id']+'/execution-result',
                            headers={'x-orchestrator-request':'1','Content-Type':'application/json'},
                            data=json.dumps(result,ensure_ascii=False).encode())
                        with urlopen(request,timeout=10) as response:json.load(response)
                        ops.notifications(ack=result['receipt_id'])
                    except OSError:pass
                for node in ops.status()['nodes']:
                    if ops.allow_outbound and node.get('enabled',True) and node['transport']=='email' and node.get('address') and node.get('center_url'):
                        try:ops.mail_request(node['id'],node['center_url'],node.get('mail_account','yonyou'),send=True)
                        except OSError:pass
                    if node.get('enabled',True) and node['transport']=='local':
                        for slot in range(node['slots']):
                            key=(node['id'],slot)
                            if key not in running or running[key].done():running[key]=pool.submit(execute,ops,node)
                time.sleep(10)
    if run_workers:
        threading.Thread(target=workers, daemon=True).start()
    ThreadingHTTPServer((host,port),Handler).serve_forever()

def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--db', required=True)
    p.add_argument('mode', choices=['call', 'serve'])
    p.add_argument('operation', nargs='?')
    p.add_argument('--host', default='127.0.0.1', choices=['127.0.0.1'])
    p.add_argument('--port', type=int, default=9343)
    p.add_argument('--run-workers', action='store_true')
    p.add_argument('--allow-outbound', action='store_true')
    args = p.parse_args()
    ops = Operations(args.db, allow_outbound=args.allow_outbound)
    if args.mode == 'serve':
        serve(ops, args.host, args.port, run_workers=args.run_workers)
    else:
        import sys
        print(json.dumps(ops.call(args.operation,json.load(sys.stdin)),ensure_ascii=False))

if __name__=='__main__':main()
