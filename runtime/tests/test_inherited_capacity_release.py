import json
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from provider_capacity import release_completed_inherited, reconcile_inherited
from contextlib import contextmanager

PARENT={'id':'req','item_id':'parent','generation':1,'provider_session_id':'sid','provider':'yoncode','claim_token':'p','detail':'{"process_id":99}'}
RUN={'request_id':'req','item_id':'parent','generation':1,'provider_session_id':'sid','provider':'yoncode','process_id':99,'returncode':1,'status':'failed','started_at':100.0,'finished_at':200.0}

def setup(c):
    c.row_factory=sqlite3.Row
    c.executescript("""create table attempts(id,item_id,generation,provider_session_id,provider,claim_token,detail);
    create table dsh_item_plans(item_id,plan_id);
    create table plan_members(task_id,revision integer,logical_key,item_id);
    create table items(id,state,attempt,session_id,key,task_id);
    create table item_resources(item_id,resource);
    create table provider_slots(provider,item_id,generation,request_id,state,claim_token,released_at,terminal_detail);
    create table events(seq integer primary key,task_id,item_id,action,data,at);""")
    def event(task,item,action,payload,t):
        c.execute('insert into events(task_id,item_id,action,data,at) values (?,?,?,?,?)',(task,item,action,json.dumps(payload),t))
    c.execute('insert into attempts values(?,?,?,?,?,?,?)',tuple(PARENT.values()))
    c.execute("insert into items values('parent','needs_verification',1,null,'manual','parent-task')")
    c.execute("insert into item_resources values('parent','canonical:parent')")
    c.execute("insert into provider_slots values('yoncode','parent',1,'req','released','p',201,?)",(json.dumps(RUN),))
    event('parent-task','parent','provider_started',{'request_id':'req'},101)
    # A logical outcome-unknown bookkeeping event is not an executor exit boundary.
    event('parent-task','parent','provider_finished',{'request_id':'req','status':'unknown'},110)
    c.execute("insert into dsh_item_plans values('parent','child-task')")
    children=[]
    for n in range(4):
        i=f'child{n}-test'; step=f's{n}'; r=f'logical-step:child-task:{step}'
        c.execute('insert into items values(?,?,?,?,?,?)',(i,'completed',1,'sid',f'plan:1:{step}:child{n}','child-task'))
        c.execute('insert into item_resources values(?,?)',(i,r))
        c.execute("insert into provider_slots values('yoncode',?,1,null,'reserved',?,null,null)",(i,f't{n}'))
        c.execute("insert into plan_members values('child-task',1,?,?)",(step,i))
        event('child-task',i,'resources_configured',{'resources':[r]},111+n*10)
        event('child-task',i,'claimed',{'item_id':i,'task_id':'child-task','session_id':'sid','attempt':1,'worker':'yoncode'},112+n*10)
        event('child-task',i,'session_bound',{'session_id':'sid'},113+n*10)
        event('child-task',i,'completed',{'source':'fixture','expected':1,'observed':1},114+n*10)
        children.append({'id':i,'generation':1,'logical_resource':r})
    c.commit()
    return children

def apply(c,children,parent=None,run=None):
    def emit(con,t,i,a,d):
        con.execute('insert into events(task_id,item_id,action,data,at) values (?,?,?,?,?)',(t,i,a,json.dumps(d),202))
    return release_completed_inherited(c,PARENT if parent is None else parent,RUN if run is None else run,children,'test','completed internal steps',emit)

class InheritedReleaseTests(unittest.TestCase):
    def with_fixture(self):
        c=sqlite3.connect(':memory:')
        self.addCleanup(c.close)
        return c,setup(c)
    def test_exact_four_preserve_business_and_dedup(self):
        c,x=self.with_fixture()
        before=[tuple(r) for r in c.execute('select * from items')]
        self.assertEqual(apply(c,x)['released'],[a['id'] for a in x])
        self.assertEqual(apply(c,x)['released'],[])
        self.assertEqual([tuple(r) for r in c.execute('select * from items')],before)
        self.assertEqual(c.execute("select count(*) from events where action='inherited_internal_capacity_released'").fetchone()[0],4)
    def test_rejects_ambiguous_busy_or_mismatched_atomically(self):
        for sql,why in [
          ("update items set state='running' where id='child3-test'", 'child_state_session_or_resource_unproven'),
          ("update provider_slots set state='unknown' where item_id='child3-test'",'child_slot_ambiguous_or_already_released'),
          ("update events set at=210 where item_id='child3-test' and action='completed'",'child_events_outside_parent_executor_lifetime'),
          ("insert into attempts select 'independent','child3-test',generation,'other',provider,claim_token,detail from attempts", 'child_independent_attempt'),
          ("insert into attempts select 'second',item_id,generation+1,provider_session_id,provider,claim_token,detail from attempts", 'ambiguous_executor_session'),
          ("update provider_slots set terminal_detail='{}' where item_id='parent'",'parent_terminal_slot_mismatch')]:
            with self.subTest(why=why):
                c,x=self.with_fixture(); c.execute(sql)
                self.assertEqual(apply(c,x),{'released':[],'reason':why})
                self.assertEqual(c.execute("select count(*) from provider_slots where item_id<>'parent' and state<>'released'").fetchone()[0],4)
    def test_historical_object_metadata_is_not_executor_capacity_proof(self):
        c,x=self.with_fixture()
        c.execute("delete from item_resources")
        c.execute("delete from events where action='resources_configured'")
        self.assertEqual(apply(c,x)['released'], [a['id'] for a in x])

    def test_same_sid_is_not_proof_of_authoritative_plan_membership(self):
        for sql,reason in (
            ("update dsh_item_plans set item_id='unrelated-parent'","child_plan_provenance_mismatch"),
            ("update plan_members set revision=2 where item_id='child3-test'","child_plan_provenance_mismatch"),
            ("update plan_members set item_id='other-step' where item_id='child3-test'","child_plan_provenance_mismatch"),
            ("drop table dsh_item_plans","child_plan_provenance_unavailable"),
            ("drop table plan_members","child_plan_provenance_unavailable"),
        ):
            with self.subTest(sql=sql):
                c,x=self.with_fixture()
                c.execute(sql)
                self.assertEqual(apply(c,x),{'released':[],'reason':reason})
                self.assertEqual(c.execute("select count(*) from provider_slots where state='reserved'").fetchone()[0],4)
    def test_reconciler_discovers_exact_children_without_manual_batch(self):
        c,x=self.with_fixture()
        class StoreFixture:
            @contextmanager
            def read_snapshot(self):
                c.execute('PRAGMA query_only=ON')
                try:
                    yield c
                finally:
                    c.execute('PRAGMA query_only=OFF')
            def release_completed_inherited_capacity(self, *, parent_request_id, children, actor, reason):
                assert parent_request_id=="req"
                return apply(c,children)
        # An ambiguous child does not block three independent proven children.
        c.execute("UPDATE items SET session_id='wrong' WHERE id='child3-test'")
        results=reconcile_inherited(StoreFixture(),100)
        self.assertEqual(3,sum(result["released"] for result in results))
        self.assertEqual(1,c.execute("SELECT count(*) FROM provider_slots WHERE state='reserved'").fetchone()[0])
        self.assertEqual([],reconcile_inherited(StoreFixture(),100))

    def test_rejects_duplicate_and_parent_mismatch(self):
        c,x=self.with_fixture()
        self.assertEqual(apply(c,x+x)['reason'],'duplicate_child')
        self.assertEqual(apply(c,x,run={**RUN,'provider_session_id':'other'})['reason'],'parent_terminal_identity_unproven')

    def test_closed_plan_requires_unambiguous_retired_or_request_alias(self):
        for alias in ('req', 'prior-sid', 'unrelated'):
            with self.subTest(alias=alias):
                c, children = self.with_fixture()
                c.execute('alter table attempts add column started real')
                c.execute('alter table attempts add column finished real')
                c.execute("update attempts set generation=2, started=100, finished=200")
                c.execute("update items set attempt=2 where id='parent'")
                run = {**RUN, 'generation':2}
                c.execute("update provider_slots set generation=2,terminal_detail=? where item_id='parent'",
                          (json.dumps(run),))
                c.execute("insert into attempts values('old','parent',1,'prior-sid','yoncode','prev','{}',10,90)")
                retired = {**RUN,'request_id':'old','provider_session_id':'prior-sid',
                           'started_at':10,'finished_at':90}
                c.execute("insert into provider_slots values('yoncode','parent',1,'old','released','prev',91,?)",
                          (json.dumps(retired),))
                c.execute("update items set session_id=? where task_id='child-task'", (alias,))
                c.execute("update events set data=json_set(data,'$.session_id',?) where action in ('claimed','session_bound')",
                          (alias,))
                parent = dict(c.execute("select * from attempts where id='req'").fetchone())
                def release():
                    return release_completed_inherited(c,parent,run,children,'test','historical plan',
                                                       lambda *args: None,reconcile_closed_plan=True)
                self.assertEqual('closed_plan_required',release()['reason'])
                c.execute("update items set state='completed' where id='parent'")
                self.assertFalse(apply(c,children,parent,run)['released'])
                c.execute("update attempts set finished=110 where id='old'")
                self.assertFalse(release()['released'])
                c.execute("update attempts set finished=90 where id='old'")
                self.assertEqual(0 if alias=='unrelated' else 4,len(release()['released']))
    def test_two_concurrent_callers_settle_only_once(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/'fixture.sqlite'
            with sqlite3.connect(p) as c:
                children=setup(c)
            c.close()
            barrier=threading.Barrier(2)
            out=[]
            def write():
                c=sqlite3.connect(p); c.row_factory=sqlite3.Row
                try:
                    barrier.wait()
                    c.execute('begin immediate')
                    out.append(apply(c,children))
                    c.commit()
                finally:
                    c.close()
            t=[threading.Thread(target=write) for _ in range(2)]
            for a in t:a.start()
            for a in t:a.join()
            self.assertEqual(sorted(len(r['released']) for r in out),[0,4])
