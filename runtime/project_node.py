"""Windows/local observer awakened by a PM-WORK email; the central API owns state."""
import argparse
import base64
from email.parser import Parser
from email.policy import default
import json
import hashlib
from pathlib import Path
import time
from urllib.request import Request,urlopen
import uuid

from providers import load_provider

def call(center,operation,arguments):
    req=Request(center.rstrip('/')+'/call',data=json.dumps({'operation':operation,'arguments':arguments},ensure_ascii=False).encode(),headers={'Content-Type':'application/json'})
    with urlopen(req,timeout=30) as response:result=json.load(response)
    if not result['ok']:raise RuntimeError(result['error'])
    return result['data']

def run(center,node_id,provider_path):
    context=call(center,'claim',{'node_id':node_id})
    if context is None:return {'state':'no-ready-work'}
    item=context['item'];start=time.time();receipt_id=str(uuid.uuid4())
    context['control_url']=center;context['database']=None
    context['remote_instructions']='The central API owns this task. Never create a local task database. Save intermediate checkpoints using POST '+center+'/call with operation=task, arguments={action:checkpoint,arguments:{item_id,claim_token,checkpoint}}. Local file paths belong to this host; include source references and observations in the result. For browser work read the actual local Recorder run. Visual appearance remains for the user to judge.'
    provider=load_provider(provider_path)
    context['output_folder']=str(Path(provider.cwd)/'pm-output'/item['task_id'])
    Path(context['output_folder']).mkdir(parents=True,exist_ok=True)
    try:
        result=provider.run(context,receipt_id,timeout=1800,
            on_tick=lambda:call(center,'task',{'action':'heartbeat','arguments':{'item_id':item['id'],'claim_token':item['claim_token']}}))
        if result['decision']=='done' and item['kind']=='browser':
            url=result['bridge_url'].rstrip('/')+'/memory/runs/'+result['memory_run_id']
            with urlopen(url,timeout=30) as response:envelope=json.load(response)
            result['recorder_receipt']={'host_id':node_id,'bridge_url':result['bridge_url'],'observed_at':time.time(),'envelope':envelope}
        if (result.get('checkpoint') or {}).get('verification_failed'):
            result['decision']='failed'
        artifacts=[];seen=set()
        for entries in [(result.get('checkpoint') or {}).get('deliveries',[]),(result.get('evidence') or {}).get('deliveries',[])]:
            for entry in entries:
                if entry.get('path') and entry['path'] not in seen:
                    path=Path(entry['path']);path=path if path.is_absolute() else Path(context['output_folder'])/path
                    data=path.read_bytes();seen.add(entry['path'])
                    artifacts.append({'name':path.name,'source_path':entry['path'],'bytes_base64':base64.b64encode(data).decode(),'sha256':hashlib.sha256(data).hexdigest()})
        result['artifacts']=artifacts
    except Exception as error:
        result={'decision':'blocked','note':str(error),'checkpoint':{'execution_error':str(error)}}
    packet={'node_id':node_id,'item_id':item['id'],'claim_token':item['claim_token'],
        'result':result,'receipt_id':receipt_id,'elapsed_seconds':time.time()-start}
    path=Path(provider_path).resolve().parent/('pm-result-'+receipt_id+'.json')
    path.write_text(json.dumps(packet,ensure_ascii=False,indent=2),encoding='utf-8')
    return call(center,'report',packet)

def main():
    p=argparse.ArgumentParser();p.add_argument('--center');p.add_argument('--node');p.add_argument('--mail-file');p.add_argument('--provider',required=True);args=p.parse_args()
    center,node=args.center,args.node
    if args.mail_file:
        msg=Parser(policy=default).parsestr(Path(args.mail_file).read_text(encoding='utf-8-sig'))
        packet=json.loads(msg.get_body(preferencelist=('plain',)).get_content())
        center,node=packet['center_url'],packet['node_id']
    print(json.dumps(run(center,node,args.provider),ensure_ascii=False))

if __name__=='__main__':main()
