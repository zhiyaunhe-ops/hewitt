"""Prepare local evidence for a manual YonCode resume which exited without a session-ended message."""
from datetime import datetime
import json
from pathlib import Path
import re

from process_identity import identity_exited, observe_process


def reservation(con,item,gen,sid):
    return con.execute("""SELECT i.task_id,i.key,s.claim_token,s.reserved_at FROM provider_slots s
        JOIN items i ON i.id=s.item_id WHERE s.item_id=? AND s.generation=? AND i.attempt=s.generation
        AND s.provider='yoncode' AND s.state='reserved' AND s.request_id IS NULL AND s.released_at IS NULL
        AND i.session_id=? AND i.state='needs_verification' AND i.claim_token IS NULL AND i.lease_until IS NULL
        AND NOT EXISTS (SELECT 1 FROM provider_managed_prelaunch m WHERE m.item_id=i.id AND m.generation=s.generation)
        AND NOT EXISTS (SELECT 1 FROM attempts a WHERE a.item_id=i.id AND
            (a.generation=s.generation OR a.claim_token=s.claim_token))""",(item,gen,sid)).fetchone()


def inspect_resume_exit(store, workspace, native_home, live, ended):
    item, gen, sid, pid = (live[k] for k in ('item_id','generation','native_session','pid'))
    if (live.get('format') != 'native.manual.claim.live.v1' or type(gen) is not int
            or type(pid) is not int or not re.fullmatch(r'[0-9a-f-]{36}',sid)
            or (ended.get('item_id'),ended.get('generation'),ended.get('session_id'),ended.get('pid')) != (item,gen,sid,pid)):
        raise ValueError('Manual observations do not describe the same execution')
    with store.read_snapshot() as con:
        row = reservation(con,item,gen,sid)
        expiry = con.execute("SELECT at FROM events WHERE seq=? AND item_id=? AND task_id=? AND action='lease_expired'",
                             (ended['lease_expiry_event'], item, row[0])).fetchone() if row else None
    if not row or row[3]!=live['reserved_at']:
        raise ValueError('No matching unowned manual reservation')
    observed=live['observation']
    identity=observed.get('identity')
    if (observed.get('state')!='live' or observed!=ended.get('observed_identity')
            or not isinstance(identity,str) or not re.fullmatch(r'[0-9a-f]{64}:'+str(pid)+r':[0-9]+',identity)
            or ended['exit_observation'].get('identity')!=identity or type(ended['returncode']) is not int
            or not identity_exited(identity,pid,ended['exit_observation'])
            or not identity_exited(identity,pid,observe_process(pid))):
        raise ValueError('Exact process exit not confirmed')
    if not expiry or not row[3]<=live['observed_at']<=expiry[0]<=ended['at']:
        raise ValueError('Observations do not span the original expired lease')
    log=Path(native_home)/'logs'/'agent.log'
    pattern=re.compile(r'^(\d\d:\d\d:\d\d\.\d{3}) \[main\] INFO\s+\S+\.SessionStartupTiming -- '
                       r'\[PERF-session-startup-v1\] sessionId='+re.escape(sid)+r' surface=ACP appVersion=\S+ workerPid=(\d+) status=success ')
    with log.open(encoding='utf8') as stream:
        starts=[m.groups() for line in stream if (m:=pattern.match(line))]
    birth=int(identity.rsplit(':',1)[1])/10000000-11644473600
    if len(starts)!=1 or int(starts[0][1])!=pid:
        raise ValueError('No unique matching native startup')
    start=datetime.fromisoformat(f'{datetime.fromtimestamp(birth).date()}T{starts[0][0]}').timestamp()
    if not birth<=start<=row[3]:
        raise ValueError('Native startup does not belong to this process lifetime')
    project=str(Path(workspace).resolve()).replace(':','-').replace('\\','-')
    trace=Path(native_home)/'projects'/project/'transcripts'/f'{sid}.jsonl'
    calls=[]; returns=[]
    with trace.open(encoding='utf8') as stream:
        for line in stream:
            d=json.loads(line)
            if d['sessionId']!=sid:
                raise ValueError('Mixed native transcript')
            for part in (d.get('message') or {}).get('content',[]) or []:
                if not isinstance(part,dict) or part.get('toolUseId')!=live['claim_call']:continue
                if part.get('type')=='tool_use' and part.get('toolName')=='mcp':
                    req=json.loads(part['input']);args=req.get('arguments',{})
                    a=args.get('arguments',{})
                    if (req.get('server_name')=='yonclaw_tasks' and req.get('tool_name')=='task_call'
                            and args.get('action')=='resume_item' and a.get('item_id')==item
                            and a.get('session_id')==sid and a.get('expected_attempt')==gen-1):
                        calls.append(datetime.fromisoformat(d['timestamp']).timestamp())
                elif part.get('type')=='tool_result' and part.get('isError') is False:
                    v=json.loads(part['output'])
                    if tuple(v.get(k) for k in ('task_id','key','claim_token','id','attempt','session_id','state'))==(
                            row[0],row[1],row[2],item,gen,sid,'running'):
                        returns.append(datetime.fromisoformat(d['timestamp']).timestamp())
    if len(calls)!=1 or len(returns)!=1 or not start<=calls[0]<=row[3]<=returns[0]<=live['observed_at']:
        raise ValueError('Native resume and returned claim do not match the reserved seat')
    return dict(task_id=row[0],item_id=item,generation=gen,session_id=sid,pid=pid,
                reserved_at=row[3], identity=identity,returncode=ended['returncode'],lease_expiry_event=ended['lease_expiry_event'])

def apply_capacity(store, con, command, prepared):
    proof = command.params
    if prepared != command or command.request_id is not None:
        raise ValueError('No host-verified manual exit is pending')
    row = reservation(con,command.item_id,command.expected_generation,proof['session_id'])
    if (not row or row[0]!=command.task_id or row[3]!=proof['reserved_at']
            or (command.item_id,command.expected_generation)!=(proof['item_id'],proof['generation'])):
        raise ValueError('Original reservation changed after inspection')
    import time
    changed=con.execute("""UPDATE provider_slots SET state='released',released_at=?,terminal_detail=?
        WHERE provider='yoncode' AND item_id=? AND generation=? AND claim_token=?
            AND state='reserved' AND released_at IS NULL AND request_id IS NULL""",
        (time.time(),json.dumps(proof),command.item_id,command.expected_generation,row[2])).rowcount
    if changed!=1:
        raise ValueError('Reservation no longer held')
    store.event(con,command.task_id,command.item_id,'manual_resume_capacity_released',proof)
    return {'released':True,'item_id':command.item_id,'generation':command.expected_generation}
