"""Opt-in live synthetic Telegram routing evaluation; invokes the configured model.

Run from repository root with the service Python: python evaluation/telegram_routing_eval.py
This costs model calls and never invokes a task worker or Telegram API.
"""
import json
import os
import statistics
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'runtime'))
from telegram_task_router import decide, DEFAULT_MODEL

TARGETS = [
    {'id':'invoice-a', 'title':'甲公司差旅报销', 'state':'working', 'context':'甲公司 3 月差旅发票核对'},
    {'id':'invoice-b', 'title':'乙公司差旅报销', 'state':'working', 'context':'乙公司 4 月差旅发票核对'},
    {'id':'deploy', 'title':'应用部署', 'state':'working', 'context':'安排生产应用部署'},
    {'id':'report', 'title':'月度报告', 'state':'working', 'context':'编写月度经营报告'},
]
# Expected ordered (kind, target) pairs are established before any inference.
CASES = [
 ('mixed','甲公司报销发票金额改为300元；部署先暂停。','',[('update','invoice-a'),('pause','deploy')]),
 ('mixed','暂停乙公司报销，继续完成月度报告并补充销售数据。','',[('pause','invoice-b'),('update','report')]),
 ('mixed','告诉我部署进度，另外新建任务整理客户名单。','',[('status','deploy'),('new',None)]),
 ('constraint','甲公司报销只核对发票，不要提交付款。','',[('update','invoice-a')]),
 ('constraint','部署时间改到周五，未经我确认不得上线。','',[('update','deploy')]),
 ('ambiguity','报销单里的发票金额改为100元。','',[('clarify',None)]),
 ('ambiguity','暂停那个报销任务。','',[('clarify',None)]),
 ('reply','甲公司，金额是200元。','上一条待澄清：你指甲公司还是乙公司报销？已处理：暂停部署。',[('update','invoice-a')]),
 ('reply','选乙公司，发票金额为50元。','待澄清：更新哪家公司的报销发票金额？已完成：查询部署状态。',[('update','invoice-b')]),
 ('question','什么是增值税发票？','',[('ask',None)]),
 ('question','你好，谢谢！','',[]),
 ('status','所有任务现在进展如何？','',[('status',None)]),
 ('status','乙公司的差旅报销进展怎样？','',[('status','invoice-b')]),
 ('status','部署好了没？','',[('status','deploy')]),
 ('attachment','把 invoice.pdf 用于甲公司的差旅报销。\n随消息上传的附件名：invoice.pdf','',[('update','invoice-a')]),
 ('attachment','用 report.xlsx 补充月度报告；暂停部署。\n随消息上传的附件名：report.xlsx','',[('update','report'),('pause','deploy')]),
 ('new','整理一份独立的客户满意度调查摘要。','',[('new',None)]),
 ('new','新建任务：检查供应商合同的到期日期。','',[('new',None)]),
 ('control','恢复应用部署任务。','',[('resume','deploy')]),
 ('control','暂停月度报告，不要删除任何内容。','',[('pause','report')]),
]

def run(case):
    category, message, quote, expected = case
    started=time.monotonic()
    try:
        actions=decide(message, quote, TARGETS)
        actual=[(a['kind'],a['target']) for a in actions]
        error=None
    except Exception as exc:
        actions=[]; actual=[]; error=type(exc).__name__+': '+str(exc)
    return {'category':category,'message':message,'expected':expected,'actual':actual,'actions':actions,
            'error':error,'seconds':round(time.monotonic()-started,3),'pass':error is None and actual==expected}

if __name__ == '__main__':
    with ThreadPoolExecutor(max_workers=3) as pool:
        results=list(pool.map(run, CASES))
    timings=[r['seconds'] for r in results]
    categories={name:{'pass':sum(r['pass'] for r in results if r['category']==name),
                      'total':sum(r['category']==name for r in results)} for name in sorted({r['category'] for r in results})}
    print(json.dumps({'model':os.environ.get('YONCLAW_TELEGRAM_ROUTER_MODEL') or DEFAULT_MODEL,'effort':'medium','passed':sum(r['pass'] for r in results),
                      'total':len(results),'categories':categories,'p50_seconds':statistics.median(timings),
                      'max_seconds':max(timings),'results':results},ensure_ascii=False,indent=2))
