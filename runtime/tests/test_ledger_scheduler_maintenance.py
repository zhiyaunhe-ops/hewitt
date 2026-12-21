"""Native scoped scheduler maintenance; no provider or production timers."""
from contextlib import closing
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
import uuid

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from ledger_commands import CommandAuthority, LedgerCommand, LedgerCommandExecutor
from ledger_scheduler_maintenance import build_scheduler_maintenance_handler,due_scheduler_tasks
import provider_capacity
from runtime import Store


class ScopedTimerTests(unittest.TestCase):
    def test_real_peer_contention_exact_resume_and_other_task_never_touched(self):
        with tempfile.TemporaryDirectory() as root:
            store=Store.bootstrap(Path(root)/'isolated.db')
            a=store.create_task('approved timer','scope A')['id']
            b=store.create_task('unapproved timer','scope B')['id']
            one=store.add_item(a,'old attempt','old effects need verification')
            second=store.add_item(b,'other attempt','keep other task unchanged')
            for task,item in ((a,one),(b,second)):
                claim=store.claim(task,'DSH / YonCode',item_key=item['key'])
                store.attempt_start(item['id'],claim['claim_token'],'yoncode')
                store.set_schedule(task,'existing timer',time.time()-30)
            with store.tx() as con:
                con.execute('UPDATE items SET lease_until=? WHERE id IN (?,?)',
                            (time.time()-5,one['id'],second['id']))
            # No new dispatch or unpause from processing an existing timer.
            store.pause_task(a)
            with closing(sqlite3.connect(store.db)) as con:
                self.assertEqual('wal',con.execute('PRAGMA journal_mode=WAL').fetchone()[0])
            hold=subprocess.Popen([sys.executable,'-c','import sqlite3,sys;'
                'c=sqlite3.connect(sys.argv[1]);c.execute("BEGIN IMMEDIATE");'
                'print("locked",flush=True);sys.stdin.readline()',store.db],
                stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True)
            try:
                self.assertEqual('locked',hold.stdout.readline().strip())
                self.assertEqual((a,),due_scheduler_tasks(store,(a,)))
                scoped=CommandAuthority('fixture resident','task timers',frozenset((a,)))
                handler=build_scheduler_maintenance_handler(store,authorize=lambda _c,auth,_cmd:auth==scoped)
                with LedgerCommandExecutor(store,{'task_scheduler_maintenance':handler},
                                           owner_guard=lambda:True,busy_timeout=0.06) as writer:
                    other=LedgerCommand('task_scheduler_maintenance',str(uuid.uuid4()),b,params={'limit':1})
                    self.assertEqual('command_not_authorized',writer.submit(other,scoped,wait=1).code)
                    tick=LedgerCommand('task_scheduler_maintenance',str(uuid.uuid4()),a,params={'limit':1})
                    self.assertEqual('contended',writer.submit(tick,scoped,wait=1).status)
                    self.assertEqual('running',store.get_task(a)['items'][0]['state'])
                    hold.communicate('\n',timeout=5)
                    result=writer.submit(tick,scoped,wait=1)
                    self.assertEqual('committed',result.status)
                    self.assertEqual({'task_id':a,'recovered':1,'schedule_events':1,'more_due':False},result.value)
                    self.assertEqual(result.value,writer.submit(tick,scoped,wait=1).value)
                self.assertTrue(store.pause_status(a)['paused'])
                self.assertEqual('needs_verification',store.get_task(a)['items'][0]['state'])
                self.assertEqual('running',store.get_task(b)['items'][0]['state'])
                self.assertEqual((b,),due_scheduler_tasks(store,(a,b)))
                with store.read_snapshot() as con:
                    self.assertEqual(2,provider_capacity.status(con)['occupied'])
                    self.assertEqual(1,con.execute('SELECT COUNT(*) FROM inbox WHERE task_id=?',(a,)).fetchone()[0])
                    self.assertEqual(0,con.execute('SELECT COUNT(*) FROM inbox WHERE task_id=?',(b,)).fetchone()[0])
            finally:
                if hold.poll() is None:
                    hold.communicate('\n',timeout=5)
