"""Windows subprocess acceptance of the real opt-in DSH service (isolated only)."""
from contextlib import closing, contextmanager
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

import test_ledger_terminal_ingest_integration as terminal_fixture

ROOT = Path(__file__).resolve().parents[2]

OWNER = r"""
import json, os, pathlib, subprocess, sys, threading
sys.path[:0] = sys.argv[1:3]
import bridge

# Only agent activity is synthetic. Load, lock, resident writer/scanning,
# capacity reconciliation, original claim, task selection and wake are real.
def fixture_turn(store, cfg, item):
    attempt = store.attempt_start(item["id"], item["claim_token"], "yoncode")
    returned = subprocess.check_output([sys.executable,"-c","print('fixture-first-tool')"], text=True)
    witness = pathlib.Path(sys.argv[4])
    staged = witness.with_suffix(".tmp")
    staged.write_text(json.dumps({"item":item["id"], "generation":item["attempt"],
        "request":attempt["id"], "owner_pid":os.getpid(), "tool":returned.strip()}), encoding="utf8")
    os.replace(staged, witness)
    store.abandon(item["id"], item["claim_token"], "Fixture remained unaccepted")
bridge.run_item = fixture_turn

if sys.argv[5] == "normal":
    bridge.call(sys.argv[3], "serve", {})
else:
    cfg, store = bridge.load(sys.argv[3], resident_entry=True)
    def on_start(owner):
        token = sys.argv[6]
        state = owner.request_drain(request_id=token, release="a"*40, expected_owner=owner.identity)
        print("fixture-maintenance:" + json.dumps(state), flush=True)
        def commands():
            cmd = sys.stdin.readline().strip()
            if cmd == "abort":
                state = owner.abort_drain(request_id=token, expected_owner=owner.identity)
                print("fixture-abort:" + json.dumps(state), flush=True)
            elif cmd == "stop":
                owner.request_exit()
        threading.Thread(target=commands, daemon=True).start()
    bridge.serve(cfg, store, on_resident_started=on_start)
"""


@unittest.skipUnless(os.name == "nt" and terminal_fixture.LedgerCommandExecutor,
                     "Windows resident owner + A migration integration required")
class NativeResidentRecoveryTests(unittest.TestCase):
    project_tag = terminal_fixture.TerminalFixture.project_tag
    exit_code = terminal_fixture.TerminalFixture.exit_code
    # Seeds exact terminal provider evidence in an isolated native ledger. No
    # test submits a ledger command or manually scans/re-ingests the archive.
    setUp = terminal_fixture.IntegratedTerminalTests.setUp
    _readback = terminal_fixture.IntegratedTerminalTests._readback

    def hold_writer(self, mode="IMMEDIATE"):
        code = ("import sqlite3,sys; c=sqlite3.connect(sys.argv[1]); c.execute('BEGIN '+sys.argv[2]); "
                "print('locked',flush=True); sys.stdin.readline(); c.commit(); c.close()")
        proc = subprocess.Popen([sys.executable, "-B", "-c", code, str(self.db), mode],
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        self.assertEqual("locked", proc.stdout.readline().strip())
        return proc

    def prepare(self, *, publish=True, typed=False):
        from provider_capacity import set_limit
        from routing import register_worker_scope
        self.executor.close()  # Fixture helper only; no second ledger writer.
        root = self.db.parent
        cfg = {"db": str(self.db), "queue": self.task, "workspace": str(root),
               "launcher": str(root), "python": sys.executable, "resident_terminal_recovery": True}
        if typed:
            cfg["resident_typed_ordinary"] = True
        register_worker_scope(self.store, cfg)
        self.config = root / "existing-binding.json"
        self.config.write_text(json.dumps(cfg), encoding="utf8")
        self.next_file = root / "next-tool.json"
        run_dir = root / "dsh-attempts" / self.request
        run_dir.mkdir(parents=True)
        detail = {**self.detail, "artifact_dir": str(run_dir), "status": "running"}
        self.store.attempt_event(self.request, detail)
        (run_dir / "run.json").write_text(json.dumps(detail), encoding="utf8")
        self.next_item = self.store.add_item(self.task, "independent", "Independent fixture",
                                            resources=["fixture:unrelated"])["id"]
        self.paused = self.store.create_task("Unrelated paused business", "Must stay paused")["id"]
        self.store.set_pause(self.paused, True)
        with self.store.tx() as con:
            set_limit(con, 1)  # The next item must wait for exact original release.
        if publish:
            self.pending = self.recon.spool.write(self.record)

    @contextmanager
    def hold_without_delete_share(self, path):
        # A genuine independent Win32 handle allows reads/writes but denies
        # rename/delete. No permission mock and no ACL modification.
        code = r"""
import ctypes as c, sys
from ctypes import wintypes as w
kernel = c.WinDLL("kernel32", use_last_error=True)
open_file = kernel.CreateFileW
open_file.argtypes = [w.LPCWSTR,w.DWORD,w.DWORD,c.c_void_p,w.DWORD,w.DWORD,w.HANDLE]
open_file.restype = w.HANDLE
close = kernel.CloseHandle
close.argtypes, close.restype = [w.HANDLE], w.BOOL
handle = open_file(sys.argv[1], 0x80000000, 0x3, None, 3, 0x80, None)
if handle in (None, c.c_void_p(-1).value):
    raise c.WinError(c.get_last_error())
print("held",flush=True); sys.stdin.readline()
if not close(handle):
    raise c.WinError(c.get_last_error())
"""
        with subprocess.Popen([sys.executable,"-B","-c",code,str(path)],stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE,text=True) as locker:
            self.assertEqual("held", locker.stdout.readline().strip())
            try:
                yield locker
            finally:
                locker.stdin.write("\n")
                locker.stdin.flush()
                self.assertEqual(0, locker.wait(timeout=5))

    @contextmanager
    def start(self, label, kind="normal"):
        log = self.db.parent / (label + ".log")
        with log.open("wb") as out:
            proc = subprocess.Popen([sys.executable, "-B", "-c", OWNER, str(ROOT / "dsh"),
                                     str(ROOT / "runtime"), str(self.config), str(self.next_file),
                                     kind, str(uuid4())], stdin=subprocess.PIPE, stdout=out, stderr=out)
            try:
                yield proc, log
            finally:
                if proc.poll() is None:
                    proc.kill()  # Only our isolated test process; models an abrupt host exit.
                proc.wait(timeout=10)
                proc.stdin.close()

    def await_true(self, predicate, log, *, limit=20):
        until = time.monotonic() + limit
        while time.monotonic() < until:
            if predicate():
                return
            time.sleep(.05)
        self.fail(f"Timed out waiting for fixture evidence: {log.read_text(encoding='utf8', errors='replace')}")

    def after_return(self):
        row, ops, events = self._readback()
        self.assertEqual("needs_verification", row[0])
        self.assertEqual(self.record["receipt"], json.loads(row[1])["receipt"])
        self.assertEqual((1, 1), (len(ops), len(events)))
        with closing(sqlite3.connect(self.db, timeout=.3)) as con:
            self.assertEqual({(self.task, 0), (self.paused, 1)},
                             set(con.execute("SELECT id,paused FROM tasks")))
            self.assertEqual(("released",),
                             con.execute("SELECT state FROM provider_slots WHERE request_id=?",
                                         (self.request,)).fetchone())
            self.assertEqual((1,), con.execute("SELECT COUNT(*) FROM attempts WHERE item_id=?",
                                               (self.item,)).fetchone())

    def test_long_writer_owner_death_and_restart_auto_ingests_then_claims(self):
        self.prepare()
        with self.hold_writer() as lock:
            try:
                begin = time.monotonic()
                with self.start("old-owner") as (old, old_log):
                    self.await_true(lambda: "terminal_ingest_busy" in old_log.read_text(
                        encoding="utf8", errors="replace"), old_log)
                    with self.start("competing-owner") as (other, _):
                        self.assertEqual(0, other.wait(timeout=5))  # Same Windows lock; no second owner.
                    self.assertIsNone(old.poll())
                with self.start("restarted") as (owner, log):
                    self.await_true(lambda: "terminal_ingest_busy" in log.read_text(
                        encoding="utf8", errors="replace"), log)
                    time.sleep(max(0, 17 - (time.monotonic() - begin)))
                    self.assertTrue(self.pending.exists())
                    self.assertFalse(self.next_file.exists())
                    self.assertEqual(("running", 0, 0), (self._readback()[0][0],
                                                        *map(len, self._readback()[1:])))
                    lock.stdin.write("\n")
                    lock.stdin.flush()
                    self.assertEqual(0, lock.wait(timeout=5))
                    resumed = time.monotonic()
                    self.await_true(lambda: not self.pending.exists() and self.next_file.exists(), log)
                    elapsed = time.monotonic() - resumed
                    print(f"fixture lock release → exact native receipt + next fixture tool: {elapsed:.3f}s", flush=True)
                    self.assertLess(elapsed, 10)
                    witness = json.loads(self.next_file.read_text(encoding="utf8"))
                    self.assertEqual((self.next_item, 1, owner.pid, "fixture-first-tool"),
                                     tuple(witness[key] for key in ("item", "generation", "owner_pid", "tool")))
                    self.after_return()
            finally:
                if lock.poll() is None:
                    lock.stdin.write("\n")
                    lock.stdin.flush()
                    lock.wait(timeout=5)

    def test_resident_drain_readback_and_abort_do_not_touch_business_pause(self):
        self.prepare()
        with self.hold_writer() as lock:
            try:
                with self.start("drained", "drain") as (owner, log):
                    self.await_true(lambda: "fixture-maintenance:" in log.read_text(
                            encoding="utf8", errors="replace"), log)
                    self.assertTrue(self.pending.exists())
                    lock.stdin.write("\n")
                    lock.stdin.flush()
                    self.assertEqual(0, lock.wait(timeout=5))
                    self.await_true(lambda: not self.pending.exists(), log)
                    self.assertFalse(self.next_file.exists())  # Receipt work is not fenced.
                    owner.stdin.write(b"abort\n")
                    owner.stdin.flush()
                    self.await_true(lambda: "fixture-abort:" in log.read_text(
                        encoding="utf8", errors="replace") and self.next_file.exists(), log)
                    self.after_return()
            finally:
                if lock.poll() is None:
                    lock.stdin.write("\n")
                    lock.stdin.flush()
                    lock.wait(timeout=5)

    def test_exclusive_startup_keeps_single_owner_until_snapshot_recovers(self):
        self.prepare()
        with self.hold_writer("EXCLUSIVE") as lock:
            try:
                with self.start("exclusive-start") as (owner, log):
                    self.await_true(lambda: "ledger snapshot contended" in log.read_text(
                            encoding="utf8", errors="replace"), log)
                    self.assertTrue(self.pending.exists())
                    self.assertFalse(self.next_file.exists())
                    with self.start("exclusive-competing") as (other, _):
                        self.assertEqual(0, other.wait(timeout=5))
                    self.assertIsNone(owner.poll())
                    lock.stdin.write("\n")
                    lock.stdin.flush()
                    self.assertEqual(0, lock.wait(timeout=5))
                    self.await_true(lambda: "ledger snapshot available" in log.read_text(
                        encoding="utf8", errors="replace") and self.next_file.exists(), log)
                    self.assertEqual(owner.pid, json.loads(self.next_file.read_text(
                        encoding="utf8"))["owner_pid"])
                    self.after_return()
            finally:
                if lock.poll() is None:
                    lock.stdin.write("\n")
                    lock.stdin.flush()
                    lock.wait(timeout=5)

    def test_cloud_projection_existing_routes_and_prompt_inspect_while_writer_held(self):
        import bridge
        import member_sync
        from types import SimpleNamespace
        from routing import register_worker_scope, resolve_scope
        from work_handoff import instructions

        cfg = {"queue":self.task,"db":str(self.db),"workspace":str(self.db.parent),
               "launcher":str(self.db.parent),"python":sys.executable,"_resident_owner":SimpleNamespace(one_shot=None, normal=None),
               "resident_terminal_recovery":True}
        self.store.task_classify(self.task, project_tag="SAMPLE")
        register_worker_scope(self.store, cfg)
        cfg.update(board_project_tag="SAMPLE", publisher={"path":"fixture-legacy-not-written"},
                   member_board={"cloud":{"source":"fixture-technical-not-written"}})
        spare = self.db.parent/"spare"
        spare.mkdir()
        route = resolve_scope(self.store, cfg, {"workspace":str(spare), "project_tag":"SAMPLE"}, create=True)
        self.store.add_item(route["queue"], "ready", "Existing routed original")
        with self.hold_writer() as lock:
            try:
                with patch.object(self.store, "tx", side_effect=AssertionError("unexpected writer reservation")), \
                     patch.object(bridge, "dispatch_next", return_value=False) as next_ordinary, \
                     patch.object(member_sync,"publish") as transport:
                    self.assertFalse(bridge.dispatch_one_shot(cfg, self.store))
                    self.assertFalse(bridge.dispatch_workspaces(cfg, self.store))
                    self.assertEqual(route["queue"], next_ordinary.call_args.args[1]["queue"])
                    self.assertFalse(bridge.resident_scheduler_tick(self.store))
                    board = member_sync.publish_once(self.store, cfg)
                    self.assertTrue(any(row["id"] == self.item for row in board["rows"]))
                    transport.assert_called_once()
                    prompt, keys = instructions(self.store, cfg, self.claim)
                    self.assertTrue(prompt)
                    self.assertEqual([self.claim["key"]], keys)
            finally:
                lock.stdin.write("\n")
                lock.stdin.flush()
                lock.wait(timeout=5)

    def test_committed_receipt_wakes_exact_refill_before_windows_archive_is_available(self):
        try:
            from ledger_capacity_release import build_bound_capacity_release_handler  # noqa: F401
        except ImportError:
            self.skipTest("Matching typed physical capacity migration required")
        self.prepare(publish=False, typed=True)
        with self.start("archive-share") as (owner, log):
            self.await_true(lambda: "resident_bound_capacity_scan" in log.read_text(
                encoding="utf8", errors="replace"), log)
            self.assertFalse(self.next_file.exists())
            # Prevent any SQLite commit until the independent no-delete-share
            # handle owns the just-published file, removing the archive race.
            with self.hold_writer() as sql:
                try:
                    pending = self.recon.spool.write(self.record)
                    with self.hold_without_delete_share(pending):
                        sql.stdin.write("\n")
                        sql.stdin.flush()
                        self.assertEqual(0, sql.wait(timeout=5))
                        start = time.monotonic()
                        self.await_true(self.next_file.exists, log, limit=5)
                        self.assertTrue(pending.exists(), "readable receipt still denied archive")
                        self.assertIn("terminal_receipt_unavailable", log.read_text(
                            encoding="utf8", errors="replace"))
                        witness = json.loads(self.next_file.read_text(encoding="utf8"))
                        self.assertEqual((self.next_item, owner.pid, "fixture-first-tool"),
                                         tuple(witness[k] for k in ("item", "owner_pid", "tool")))
                        with closing(sqlite3.connect(self.db)) as con:
                            original, = con.execute("SELECT state FROM items WHERE id=?", (self.item,))
                            release, = con.execute("SELECT state FROM provider_slots WHERE request_id=?",
                                                   (self.request,))
                            once, = con.execute("SELECT COUNT(*) FROM ledger_command_receipts "
                                                "WHERE kind='yoncode-terminal-review-v1'")
                        self.assertEqual((("needs_verification",), ("released",), (1,)),
                                         (original, release, once))
                        print(f"committed receipt → refill despite native archive denial: "
                              f"{time.monotonic()-start:.3f}s", flush=True)
                    self.await_true(lambda: not pending.exists(), log)
                    self.assertTrue(pending.with_suffix(".recorded").is_file())
                finally:
                    if sql.poll() is None:
                        sql.stdin.write("\n")
                        sql.stdin.flush()
                        sql.wait(timeout=5)
