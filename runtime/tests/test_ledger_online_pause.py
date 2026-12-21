"""Native Windows owner + official CLI/MCP across process boundaries; fixtures only."""
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
import uuid
import tarfile
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from ledger_pause_route import existing_route, PauseRouteError
from process_identity import observe_process
from ledger_writer_fence import WriterFenceError
from runtime import Store


_OWNER = """
import pathlib,sys,msvcrt,os
from runtime import Store
from ledger_commands import LedgerCommandExecutor
from ledger_online_pause import prepare_pause_owner
from ledger_pause_route import existing_route
from ledger_writer_fence import WriterFence,snapshot_manifest
db,task,full,intake=sys.argv[1:]
with pathlib.Path(db).with_suffix('.dsh-worker.lock').open('a+b') as lock:
    lock.seek(0)
    try:
        msvcrt.locking(lock.fileno(),msvcrt.LK_NBLCK,1)
    except PermissionError:
        print('singleton_held',flush=True)
        raise SystemExit(2)
    with_lock=True
    try:
        store=Store.open_existing(db)
        guard=lambda: with_lock
        owner=prepare_pause_owner(store, owner_guard=guard, allowed_task_ids=(task,),
                                  intake_task_ids=(intake,) if intake else ())
        fence=WriterFence(store,guard) if full=='1' else None
        try:
            hooks=(owner.setup,fence.setup) if fence else owner.setup
            with LedgerCommandExecutor(store, owner.handlers, owner_guard=guard,
                                       connection_setup=hooks) as writer:
                restart=existing_route(db) is not None
                if fence and restart:
                    fence.activate(writer, expected_manifest=snapshot_manifest(db))
                before_serve=(lambda: fence.activate(writer, expected_manifest=snapshot_manifest(db),
                                                      permit_first_fence=True)) if fence and not restart else None
                owner.start(writer, permit_first_fence=not restart,before_serve=before_serve)
                try:
                    print(f'ready {os.getpid()}',flush=True)
                    sys.stdin.readline()
                finally:
                    owner.close()
        finally:
            owner.close()
    finally:
        with_lock=False
"""

_OLD = """
import sqlite3,sys,json
db,task=sys.argv[1:]
with sqlite3.connect(db) as con:
    con.execute("UPDATE tasks SET paused=0 WHERE id=?", (task,))
    con.execute("INSERT INTO events(task_id,action,data,at) VALUES(?,'resumed','{}',0)", (task,))
"""

@unittest.skipUnless(sys.platform == 'win32', 'Windows named pipes required')
class PauseOnlineTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db = Path(self.temp.name) / "ledger.db"
        self.store = Store.bootstrap(self.db)
        self.task = self.store.create_task("Enabled queue", "fixture")["id"]
        self.other = self.store.create_task("Excluded queue", "fixture")["id"]

    def cli(self, action, **args):
        return subprocess.run([sys.executable, str(ROOT / "app.py"), "--db", str(self.db), "call", action],
                              input=json.dumps(args), capture_output=True, text=True,
                              encoding="utf-8", timeout=5)

    def rpc(self, profile, *calls):
        requests=[{'jsonrpc':'2.0','id':idx,'method':method,'params':params}
                  for idx,(method,params) in enumerate(calls,1)]
        p=subprocess.run([sys.executable,str(ROOT/'app.py'),'--db',str(self.db),'mcp','--profile',profile],
                         input=''.join(json.dumps(req)+'\n' for req in requests),capture_output=True,
                         text=True,encoding='utf-8',timeout=8)
        self.assertEqual(0,p.returncode,p.stderr)
        docs=[json.loads(line) for line in p.stdout.splitlines() if line.strip()]
        self.assertEqual(list(range(1,len(requests)+1)),[doc['id'] for doc in docs],p.stdout)
        return [doc['result'] for doc in docs]

    @staticmethod
    def tool(name, **arguments):
        return ('tools/call',{'name':name,'arguments':arguments})

    @staticmethod
    def mcp_data(result):
        return json.loads(result['content'][0]['text'])

    def owner(self, *, expected="ready", full=False, intake=""):
        proc = subprocess.Popen([sys.executable, "-c", _OWNER, str(self.db), self.task, str(int(full)), intake],
                                cwd=ROOT, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True)
        self.addCleanup(self.stop, proc)
        first = proc.stdout.readline().strip()
        if not first and proc.poll() is not None:
            self.fail(proc.stderr.read())
        self.assertEqual(expected, first.split()[0] if first else first)
        return proc

    @staticmethod
    def stop(proc):
        if proc.poll() is None:
            proc.communicate("\n", timeout=9)
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            if stream and not stream.closed:
                stream.close()

    def op(self, task=None, seq=0):
        return {"task_id": task or self.task, "expected_pause_seq": seq,
                "transition_id": str(uuid.uuid4()), "receipt_only": True}

    def count(self):
        with self.store.read_snapshot() as con:
            return tuple(con.execute("""SELECT
               (SELECT COUNT(*) FROM events WHERE action IN ('paused','resumed')),
               (SELECT COUNT(*) FROM ledger_command_receipts)""").fetchone())

    def test_cli_owner_commit_exact_dedup_cas_scope_and_mixed_old_write(self):
        owner = self.owner()
        self.assertEqual(existing_route(self.db).pid, owner.pid)
        self.owner(expected="singleton_held")
        request = self.op()
        first = self.cli("pause_task", **request)
        self.assertEqual(0, first.returncode, first.stderr)
        receipt = json.loads(first.stdout)["data"]
        self.assertEqual(request["transition_id"], receipt["pause_transition_id"])
        self.assertEqual((1, 1), self.count())
        again = self.cli("pause_task", **request)
        self.assertEqual(0, again.returncode, again.stderr)
        self.assertEqual(receipt, json.loads(again.stdout)["data"])
        conflict = self.cli("resume_task", **request)
        self.assertEqual("operation_identity_conflict", json.loads(conflict.stderr)["code"])
        stale = self.cli("resume_task", **self.op())
        self.assertNotEqual(0, stale.returncode)
        self.assertEqual("domain_validation_failed", json.loads(stale.stderr)["code"])
        scope = self.cli("pause_task", **self.op(self.other))
        self.assertEqual("command_not_authorized", json.loads(scope.stderr)["code"])
        with self.assertRaisesRegex(PauseRouteError, "owner_client_adapter_not_authorized"):
            self.store.resume_task(**request)
        old = subprocess.run([sys.executable, "-c", _OLD, str(self.db), self.task],
                             capture_output=True, text=True, timeout=5)
        self.assertNotEqual(0, old.returncode)
        self.assertIn("hewitt_online_pause_authority", old.stderr)
        self.assertEqual((1, 1), self.count())
        resume = self.cli("resume_task", **self.op(seq=receipt["pause_event_seq"]))
        self.assertEqual(0, resume.returncode, resume.stderr)
        self.assertEqual(0, self.store.pause_status(self.task)["paused"])
        self.assertEqual(0, self.store.pause_status(self.other)["paused"])
        self.assertEqual((2, 2), self.count())

    def standalone_inputs(self):
        self.store.configure_task(self.task, max_turns=4, max_seconds=60, context_chars=4000)
        self.store.add_item(self.task, 'local-fixture', 'Verify local-only fixture')
        marker = Path(self.temp.name) / 'harness-called'
        script = ("import json,sys; from pathlib import Path; "
                  "json.load(sys.stdin); Path(sys.argv[1]).write_text('called',encoding='utf-8'); "
                  "print(json.dumps({'decision':'done','checkpoint':{'local':True},"
                  "'evidence':{'expected':{'n':1},'observed':{'n':1},"
                  "'summary':'local fixture','source':'temp fixture'}}))")
        argv = [sys.executable, '-c', script, str(marker)]
        command = Path(self.temp.name) / 'argv.json'
        command.write_text(json.dumps(argv), encoding='utf-8')
        provider = Path(self.temp.name) / 'provider.json'
        provider.write_text(json.dumps({'type': 'command', 'command': argv,
                                        'artifact_dir': str(Path(self.temp.name) / 'attempts')}),
                            encoding='utf-8')
        return marker, command, provider

    def standalone(self, entry, config, *, root=ROOT):
        flags = (['--task', self.task, '--command-file', str(config)] if entry == 'worker'
                 else ['--provider', str(config)])
        return subprocess.run([sys.executable, str(root / f'{entry}.py'), '--db', str(self.db),
                               '--once', *flags], capture_output=True, text=True, encoding='utf-8',
                              timeout=6)

    def assert_unclaimed(self, marker):
        self.assertFalse(marker.is_file(), 'excluded entry ran its local harness')
        snapshot = self.store.get_task(self.task)
        self.assertEqual('pending', snapshot['items'][0]['state'])
        with self.store.read_snapshot() as con:
            self.assertEqual(0, con.execute('SELECT COUNT(*) FROM attempts').fetchone()[0])
            self.assertEqual(0, con.execute(
                "SELECT COUNT(*) FROM events WHERE action IN ('claimed','provider_started')").fetchone()[0])

    def test_unported_standalone_entries_stop_before_config_when_owner_active_or_dead(self):
        marker, command, provider = self.standalone_inputs()
        owner = self.owner(full=True)
        # The fixture owner is idle. This unrelated real SQLite connection holds
        # the write lock: refusal must not attempt BEGIN IMMEDIATE or wait 15s.
        with closing(sqlite3.connect(self.db, isolation_level=None)) as lock:
            lock.execute('BEGIN IMMEDIATE')
            for entry, config in (('worker',command), ('daemon',provider)):
                p = self.standalone(entry, config.with_suffix('.nonexistent'))
                self.assertEqual(1, p.returncode, p.stderr)
                self.assertEqual('single_owner_required_for_legacy_mutation',p.stderr.strip())
                self.assertEqual('', p.stdout)
            lock.rollback()
        self.assert_unclaimed(marker)

        # Authorized typed controls still work, and the global crash fence
        # remains prohibitive even when its original server no longer answers.
        pause = self.cli('pause_task', **self.op())
        self.assertEqual(0, pause.returncode, pause.stderr)
        seq = json.loads(pause.stdout)['data']['pause_event_seq']
        resumed = self.cli('resume_task', **self.op(seq=seq))
        self.assertEqual(0, resumed.returncode, resumed.stderr)
        owner.terminate()
        owner.wait(timeout=5)
        for entry, config in (('worker',command), ('daemon',provider)):
            p = self.standalone(entry, config)
            self.assertEqual(1, p.returncode, p.stderr)
            self.assertEqual('single_owner_required_for_legacy_mutation', p.stderr.strip())
            self.assertEqual('', p.stdout)
        self.assert_unclaimed(marker)
        self.assertEqual((2, 2), self.count())

    @unittest.skipUnless(os.environ.get('HEWITT_TEST_LEGACY_SHA'), 'set exact predecessor SHA for fixture archive')
    def test_genuine_predecessor_standalone_worker_and_daemon_cannot_invoke(self):
        marker, command, provider = self.standalone_inputs()
        legacy = self.legacy_archive() / 'runtime'
        self.owner(full=True)
        for entry, config in (('worker',command), ('daemon',provider)):
            p = self.standalone(entry, config, root=legacy)
            self.assertNotEqual(0, p.returncode, p.stdout)
            self.assertIn('hewitt_writer_epoch', p.stderr)
        self.assert_unclaimed(marker)

    def local_http(self):
        from urllib.parse import urlparse
        server = subprocess.Popen(
            [sys.executable, str(ROOT / 'app.py'), '--db', str(self.db), 'serve',
             '--host', '127.0.0.1', '--port', '0'],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding='utf-8')
        self.addCleanup(self._stop_test_http, server)
        line = server.stdout.readline().strip()
        self.assertIn('http://127.0.0.1:', line, line)
        base = line.split(' | ', 1)[0].split('http:', 1)[1].strip()
        origin = 'http:' + base
        self.assertGreater(urlparse(origin).port, 0)
        opener = build_opener(ProxyHandler({}))

        def http(path, body=None):
            payload = json.dumps(body).encode('utf-8') if body is not None else None
            request = Request(origin + path, data=payload,
                              headers={'Content-Type': 'application/json'})
            try:
                response = opener.open(request, timeout=4)
            except HTTPError as response:
                with response:
                    return response.code, json.load(response)
            with response:
                return response.status, json.load(response)

        return http

    def test_unfenced_http_standard_mutations_still_work(self):
        http = self.local_http()
        status, response = http('/api/call', {'action': 'create_task',
                                              'arguments': {'title': 'Manual fixture', 'goal': 'Local verification'}})
        self.assertEqual(200, status, response)
        task = response['data']['id']
        status, response = http('/api/call', {'action': 'pause_task', 'arguments': {'task_id': task}})
        self.assertEqual(200, status, response)
        self.assertEqual(1, self.store.pause_status(task)['paused'])

    def test_owner_only_http_is_read_only_and_keeps_authorized_local_control(self):
        owner = self.owner(full=True)
        http = self.local_http()
        self.assertEqual(200, http('/api/task?id=' + self.task)[0])
        for route, action, arguments in (
            ('/api/call', 'pause_task', self.op()),
            ('/api/workbench', 'continue', {'task_id': self.task}),
            ('/api/evaluation', 'refresh', {}),
            ('/api/hud', 'send_wake', {'message': 'Local inert fixture'}),
            ('/api/service/stop', 'stop', {}),
        ):
            status, body = http(route, {'action': action, 'arguments': arguments})
            self.assertEqual(403, status, body)
            self.assertEqual('http_owner_authority_unavailable', body['code'])
        self.assertEqual(404, http('/never-an-api', {})[0])
        self.assertEqual((0, 0), self.count())
        self.assertEqual(0, self.store.pause_status(self.task)['paused'])

        with closing(sqlite3.connect(self.db, isolation_level=None)) as lock:
            lock.execute('BEGIN EXCLUSIVE')
            status, body = http('/api/call', {'action': 'pause_task', 'arguments': self.op()})
            self.assertEqual(503, status, body)
            self.assertEqual('ledger_contended', body['code'])
            lock.rollback()
        self.assertEqual((0, 0), self.count())

        paused = self.cli('pause_task', **self.op())
        self.assertEqual(0, paused.returncode, paused.stderr)
        status, snapshot = http('/api/task?id=' + self.task)
        self.assertEqual(200, status)
        self.assertEqual(1, snapshot['data']['paused'])
        self.assertEqual((1, 1), self.count())

        owner.terminate()
        owner.wait(timeout=5)
        resumed = self.op(seq=json.loads(paused.stdout)['data']['pause_event_seq'])
        self.assertEqual(403, http('/api/call', {'action': 'resume_task', 'arguments': resumed})[0])
        self.assertEqual(200, http('/api/health')[0])
        self.assertEqual((1, 1), self.count())

    @staticmethod
    def _stop_test_http(server):
        if server.poll() is None:
            server.terminate()
        server.communicate(timeout=5)

    def test_narrow_pause_only_route_preserves_standalone_worker_and_daemon(self):
        marker, command, provider = self.standalone_inputs()
        first_item = self.store.get_task(self.task)['items'][0]['id']
        self.store.add_item(self.task, 'daemon-work', 'Second local fixture',
                            depends_on=[first_item])
        self.owner()  # no global fence
        p = self.standalone('worker', command)
        self.assertEqual(0, p.returncode, p.stderr)
        self.assertTrue(marker.is_file())
        self.assertEqual('completed', self.store.get_task(self.task)['items'][0]['state'])
        marker.unlink()
        p = self.standalone('daemon', provider)
        self.assertEqual(0, p.returncode, p.stderr)
        self.assertTrue(marker.is_file())
        self.assertEqual(['completed', 'completed'],
                         [item['state'] for item in self.store.get_task(self.task)['items']])

    def test_crash_keeps_fence_and_replacement_reads_same_durable_receipt(self):
        owner = self.owner()
        first_op = self.op()
        problem = self.cli("pause_task", **first_op)
        self.assertEqual(0, problem.returncode, problem.stderr)
        first = json.loads(problem.stdout)["data"]
        # Kill only the disposable owner fixture whose PID we opened.
        owner.terminate()
        owner.wait(timeout=5)
        missing = self.cli("resume_task", **self.op(seq=first["pause_event_seq"]))
        self.assertEqual("owner_transport_unavailable", json.loads(missing.stderr)["code"])
        self.assertEqual(1, self.store.pause_status(self.task)["paused"])
        self.assertEqual((1, 1), self.count())
        restarted = self.owner()
        self.assertEqual(restarted.pid, existing_route(self.db).pid)
        resumed_ack = self.cli("pause_task", **first_op)
        self.assertEqual(0, resumed_ack.returncode, resumed_ack.stderr)
        self.assertEqual(first, json.loads(resumed_ack.stdout)["data"])
        self.assertEqual((1, 1), self.count())

    def test_incompatible_route_and_held_sqlite_fail_closed(self):
        owner = self.owner()
        with closing(sqlite3.connect(self.db, isolation_level=None)) as lock:
            lock.execute("BEGIN IMMEDIATE")
            busy = self.cli("pause_task", **self.op())
            self.assertEqual("sqlite_busy", json.loads(busy.stderr)["code"], busy.stderr)
            self.assertEqual((0, 0), self.count())
            lock.rollback()
        with self.store.tx() as con:
            con.execute("UPDATE hewitt_online_pause SET protocol=112")
        incompatible = self.cli("pause_task", **self.op())
        self.assertEqual("owner_protocol_incompatible", json.loads(incompatible.stderr)["code"])
        self.assertEqual(0, self.store.pause_status(self.task)["paused"])
        self.assertEqual((0, 0), self.count())

    def test_owner_cannot_self_activate_and_client_refuses_wrong_server(self):
        from ledger_commands import LedgerCommandExecutor
        from ledger_online_pause import prepare_pause_owner
        guard=lambda: True  # fixture-only; actual child tests hold the DSH lock
        owner = prepare_pause_owner(self.store, owner_guard=guard, allowed_task_ids=(self.task,))
        self.addCleanup(owner.close)
        with LedgerCommandExecutor(self.store, {'task_pause': owner.handler}, owner_guard=guard,
                                   connection_setup=owner.setup) as writer:
            with self.assertRaisesRegex(PauseRouteError, 'owner_activation_not_authorized'):
                owner.start(writer)
            self.assertIsNone(existing_route(self.db))
        owner.close()
        self.owner()
        # Proxying to a matching-looking endpoint running under another PID
        # cannot impersonate the expected owner, even with the same OS user SID.
        pid = os.getpid()
        creation = observe_process(pid)['identity']
        with self.store.tx() as con:
            con.execute('UPDATE hewitt_online_pause SET pid=?,process_identity=?', (pid, creation))
        refusal = self.cli('pause_task', **self.op())
        self.assertEqual('owner_identity_mismatch', json.loads(refusal.stderr)['code'], refusal.stderr)
        self.assertEqual((0, 0), self.count())

    @unittest.skipUnless(os.environ.get('HEWITT_TEST_LEGACY_SHA'), 'set exact predecessor SHA for fixture archive')
    def test_actual_predecessor_cli_cannot_write_online_pause(self):
        legacy = self.legacy_archive()
        self.owner()
        old = self.legacy_call(legacy,'pause_task',self.op())
        self.assertNotEqual(0, old.returncode)
        self.assertIn('hewitt_online_pause_authority', old.stderr)
        self.assertEqual(0, self.store.pause_status(self.task)['paused'])
        self.assertEqual((0, 0), self.count())

    def legacy_archive(self):
        legacy = Path(self.temp.name) / 'old-tree'
        legacy.mkdir()
        archive = legacy / 'old.tar'
        subprocess.run(['git','archive','--format=tar','--output',str(archive),
                        os.environ['HEWITT_TEST_LEGACY_SHA'],'runtime'], cwd=ROOT.parent,
                        check=True, timeout=10)
        with tarfile.open(archive) as bundle:
            bundle.extractall(legacy, filter='data')
        return legacy

    def legacy_call(self, legacy, action, args):
        return subprocess.run([sys.executable, str(legacy/'runtime'/'app.py'), '--db', str(self.db),
                               'call', action], input=json.dumps(args), capture_output=True,
                              text=True, timeout=8)

    @unittest.skipUnless(os.environ.get('HEWITT_TEST_LEGACY_SHA'), 'set exact predecessor SHA for fixture archive')
    def test_full_dml_fence_rejects_real_legacy_intake_and_claim_across_restart(self):
        legacy = self.legacy_archive()
        self.store.add_item(self.task, 'unclaimed', 'Do not bypass the owner')
        owner = self.owner(full=True)
        with self.store.read_snapshot() as con:
            initial = tuple(con.execute('SELECT (SELECT COUNT(*) FROM tasks),'
                                        '(SELECT COUNT(*) FROM items),'
                                        '(SELECT COUNT(*) FROM attempts)').fetchone())
        for action, args in (
            ('create_task', {'title':'must not open a second chain','goal':'fixture'}),
            ('add_item', {'task_id':self.task,'key':'forbidden-old-item','title':'fixture'}),
            ('claim', {'task_id':self.task,'worker':'old-worker'}),
        ):
            old = self.legacy_call(legacy, action, args)
            self.assertNotEqual(0, old.returncode, old.stderr)
            self.assertIn('hewitt_writer_epoch', old.stderr, msg=old.stderr)
        legacy_read = self.legacy_call(legacy, 'pause_status', {'task_id': self.task})
        self.assertEqual(0, legacy_read.returncode, legacy_read.stderr)
        with self.assertRaisesRegex(WriterFenceError,'single_owner_required_for_legacy_mutation'):
            self.store.create_task('modern unported intake','must fail closed too')
        request = self.op()
        made = self.cli('pause_task', **request)
        self.assertEqual(0, made.returncode, made.stderr)
        first = json.loads(made.stdout)['data']
        owner.terminate()
        owner.wait(timeout=5)
        blocked = self.legacy_call(legacy, 'create_task', {'title':'crash is not bypass','goal':'fixture'})
        self.assertIn('hewitt_writer_epoch', blocked.stderr, blocked.stderr)
        self.owner(full=True)
        reused = self.cli('pause_task', **request)
        self.assertEqual(0, reused.returncode, reused.stderr)
        self.assertEqual(first, json.loads(reused.stdout)['data'])
        with self.store.read_snapshot() as con:
            after = tuple(con.execute('SELECT (SELECT COUNT(*) FROM tasks),'
                                      '(SELECT COUNT(*) FROM items),'
                                      '(SELECT COUNT(*) FROM attempts)').fetchone())
        self.assertEqual(initial,after)
        self.assertEqual((1,1),self.count())

    def test_online_intake_same_owner_requires_sibling_scope_version_and_stable_operation(self):
        dep = self.store.add_item(self.other, 'prerequisite', 'Business must finish first')
        self.owner(full=True,intake=self.other)
        args = {'task_id': self.other, 'key': 'append', 'title': 'Independent business work',
                'depends_on': [dep['id']], 'resources': ['uat:object:readback'],
                'operation_id': str(uuid.uuid4()), 'expected_goal_revision': 1, 'expected_plan_revision': 0}
        accepted = self.cli('add_item', **args)
        self.assertEqual(0, accepted.returncode, accepted.stderr)
        item = json.loads(accepted.stdout)['data']
        self.assertEqual(self.other,item['task_id'])
        self.assertEqual('pending',item['state'])
        self.assertEqual([dep['id']],item['deps'])
        repeat = self.cli('add_item', **args)
        self.assertEqual(0,repeat.returncode,repeat.stderr)
        self.assertEqual(item['intake_receipt'],json.loads(repeat.stdout)['data']['intake_receipt'])
        expired = self.cli('add_item', **{**args, 'key':'never', 'operation_id':str(uuid.uuid4()),
                                        'expected_plan_revision': 2})
        self.assertEqual('stale_command_fence',json.loads(expired.stderr)['code'],expired.stderr)
        forbidden = self.cli('add_item', **{**args, 'task_id':self.task, 'operation_id':str(uuid.uuid4())})
        self.assertEqual('command_not_authorized',json.loads(forbidden.stderr)['code'],forbidden.stderr)
        # The intake role is intentionally not the pause role.
        nopause = self.cli('pause_task', **self.op(self.other))
        self.assertEqual('command_not_authorized',json.loads(nopause.stderr)['code'],nopause.stderr)
        with self.store.read_snapshot() as con:
            self.assertEqual('uat:object:readback',con.execute('SELECT resource FROM item_resources WHERE item_id=?',
                                                             (item['id'],)).fetchone()[0])
            self.assertEqual(1,con.execute('SELECT COUNT(*) FROM events WHERE action=? AND item_id=?',
                                          ('item_added',item['id'])).fetchone()[0])
            self.assertEqual(0,con.execute('SELECT COUNT(*) FROM attempts').fetchone()[0])

    def test_owner_ipc_stdio_and_existing_cli_share_receipts_under_single_windows_owner(self):
        owner=self.owner(full=True,intake=self.other)
        request=self.op(); request.pop('receipt_only')
        intake={'task_id':self.other,'key':'from-mcp','title':'Isolated maintenance item',
                'operation_id':str(uuid.uuid4()),'expected_goal_revision':1,'expected_plan_revision':0,
                'resources':['fixture:original-object']}
        init,tools,revs,paused,appended,scope,unauth,forbidden=self.rpc('owner-ipc',
            ('initialize',{'protocolVersion':'2025-06-18'}),('tools/list',{}),
            self.tool('task_owner_revisions',task_id=self.other),self.tool('task_pause_task',**request),
            self.tool('task_add_item',**intake),
            self.tool('task_add_item',**{**intake,'task_id':self.task,'operation_id':str(uuid.uuid4())}),
            self.tool('task_pause_task',**{**request,'authority':'user-supplied'}),
            self.tool('task_call',action='claim',arguments={'task_id':self.task,'worker':'not authorized'}))
        self.assertEqual('hewitt-owner-ipc',init['serverInfo']['name'])
        self.assertEqual({'task_owner_revisions','task_pause_status','task_pause_task','task_resume_task','task_add_item'},
                         {spec['name'] for spec in tools['tools']})
        self.assertEqual({'task_id':self.other,'goal_revision':1,'plan_revision':0},self.mcp_data(revs))
        self.assertFalse(paused['isError'])
        self.assertFalse(appended['isError'])
        self.assertEqual('command_not_authorized',self.mcp_data(scope)['code'])
        self.assertEqual('owner_client_arguments_invalid',self.mcp_data(unauth)['code'])
        self.assertEqual('owner_client_action_not_authorized',self.mcp_data(forbidden)['code'])
        legacy_pause=self.cli('pause_task',**request,receipt_only=True)
        legacy_intake=self.cli('add_item',**intake)
        self.assertEqual(0,legacy_pause.returncode,legacy_pause.stderr)
        self.assertEqual(0,legacy_intake.returncode,legacy_intake.stderr)
        self.assertEqual(self.mcp_data(paused),json.loads(legacy_pause.stdout)['data'])
        self.assertEqual(self.mcp_data(appended),json.loads(legacy_intake.stdout)['data']['intake_receipt'])
        default,=self.rpc('full',self.tool('task_resume_task',task_id=self.task,
             expected_pause_seq=self.mcp_data(paused)['pause_event_seq'],transition_id=str(uuid.uuid4())))
        self.assertEqual('owner_client_adapter_not_authorized',self.mcp_data(default)['code'])
        self.assertEqual(owner.pid,existing_route(self.db).pid)
        self.assertEqual((1,2),self.count())
        self.assertNotIn('claim_token',self.mcp_data(appended))
        with self.store.read_snapshot() as con:
            self.assertEqual(1,con.execute("SELECT COUNT(*) FROM events WHERE action='item_added'").fetchone()[0])
            self.assertEqual(0,con.execute('SELECT COUNT(*) FROM attempts').fetchone()[0])

    def test_owner_ipc_stdio_never_drops_to_direct_write_when_route_or_owner_gone(self):
        request=self.op();request.pop('receipt_only')
        absent,=self.rpc('owner-ipc',self.tool('task_pause_task',**request))
        self.assertEqual('owner_pause_route_not_activated',self.mcp_data(absent)['code'])
        self.assertEqual((0,0),self.count())
        owner=self.owner(full=True)
        owner.terminate()
        owner.wait(timeout=5)
        unavailable,=self.rpc('owner-ipc',self.tool('task_pause_task',**request))
        self.assertEqual('owner_transport_unavailable',self.mcp_data(unavailable)['code'])
        self.assertEqual((0,0),self.count())
