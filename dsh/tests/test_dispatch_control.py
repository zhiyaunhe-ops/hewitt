import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "dsh"), str(ROOT / "runtime")]

from dispatch_health import Monitor, Result, State, WakeLatch
from maintenance_barrier import DrainRefused, MaintenanceBarrier


class DispatchControlTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.db = Path(temp.name).resolve() / "fixture.sqlite3"
        con = sqlite3.connect(self.db)
        try:
            con.execute("CREATE TABLE items(count INT)")
            con.execute("INSERT INTO items VALUES(0)")
            con.commit()
        finally:
            con.close()
        self.owner = {"instance": str(uuid4()), "pid": os.getpid(), "creation": "synthetic-owner-epoch"}
        self.request = str(uuid4())
        self.release = "a" * 40

    def writer_process(self):
        code = ("import sqlite3,sys; c=sqlite3.connect(sys.argv[1]); "
                "c.execute('BEGIN IMMEDIATE'); c.execute('UPDATE items SET count=count'); "
                "print('locked',flush=True); sys.stdin.readline(); c.commit(); c.close()")
        proc = subprocess.Popen([sys.executable, "-B", "-c", code, str(self.db)],
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        self.assertEqual("locked", proc.stdout.readline().strip())
        return proc

    def test_busy_lane_does_not_report_empty_or_block_later_independent_lane(self):
        expected = [0.0]
        monitor = Monitor(clock=lambda: expected[0], jitter=lambda low, high: high)
        def write_lane():
            con = sqlite3.connect(self.db, timeout=.05)
            try:
                con.execute("BEGIN IMMEDIATE")
                con.execute("UPDATE items SET count=count+1")
                con.commit()
                return Result(State.DISPATCHED, "isolated_claim_fixture")
            finally:
                con.close()

        with self.writer_process() as proc:
            failed = monitor.invoke("primary", write_lane)
            self.assertEqual(State.CONTENDED, failed.state)
            self.assertEqual("SQLITE_BUSY", failed.reason)
            self.assertEqual(State.IDLE, monitor.invoke("separate healthy lane",
                                                        lambda: Result(State.IDLE)).state)
            self.assertEqual(State.CONTENDED, monitor.invoke("primary", write_lane).state)
            self.assertEqual(1, monitor.snapshot()["primary"]["calls"])
            self.assertEqual(State.UNAVAILABLE, monitor.invoke("legacy", lambda: False).state)
            proc.stdin.write("\n")
            proc.stdin.flush()
            self.assertEqual(0, proc.wait(timeout=5))
        expected[0] += .3
        self.assertEqual(State.DISPATCHED, monitor.invoke("primary", write_lane).state)
        self.assertEqual(1, monitor.snapshot()["primary"]["busy"])

    def test_wake_is_coalesced_and_cannot_disappear_between_scan_and_sleep(self):
        wake = WakeLatch()
        previous = wake.cursor()
        wake.signal()
        wake.signal()
        self.assertTrue(wake.wait(previous, 0))
        current = wake.cursor()
        self.assertFalse(wake.wait(current, 0))

    def test_drain_acknowledges_while_real_sqlite_writer_is_held_and_checks_live_boundary(self):
        with self.writer_process() as proc:
            barrier = MaintenanceBarrier(self.db, self.owner)
            with barrier.admission():
                result = barrier.request(request_id=self.request, release=self.release, expected_owner=self.owner)
                self.assertTrue(result["fenced"])
                self.assertEqual(1, result["admission_boundaries"])
                with self.assertRaises(DrainRefused):
                    with barrier.admission():
                        pass
                with self.assertRaises(DrainRefused):
                    barrier.mark_cutover(request_id=self.request, expected_owner=self.owner,
                                         verify_safe=lambda: True)
            self.assertEqual(0, barrier.status()["admission_boundaries"])
            with self.assertRaises(DrainRefused):
                barrier.mark_cutover(request_id=self.request, expected_owner=self.owner, verify_safe=lambda: False)
            result = barrier.abort(request_id=self.request, expected_owner=self.owner)
            self.assertFalse(result["fenced"])
            proc.stdin.write("\n")
            proc.stdin.flush()
            self.assertEqual(0, proc.wait(timeout=5))
        with barrier.admission():
            self.assertEqual(1, barrier.status()["admission_boundaries"])

    def test_owner_crash_keeps_drain_closed_and_wrong_owner_cannot_abort(self):
        cmd = ("import os,sys,json; sys.path[:0]=sys.argv[1:3]; "
               "from maintenance_barrier import MaintenanceBarrier; owner=json.loads(sys.argv[4]); "
               "MaintenanceBarrier(sys.argv[3],owner).request(request_id=sys.argv[5],release=sys.argv[6],expected_owner=owner); "
               "os._exit(91)")
        result = subprocess.run([sys.executable, "-B", "-c", cmd, str(ROOT / "dsh"), str(ROOT / "runtime"),
                                 str(self.db), json.dumps(self.owner), self.request, self.release],
                                capture_output=True, text=True, timeout=10)
        self.assertEqual(91, result.returncode, result.stderr)
        different = {**self.owner, "instance": str(uuid4())}
        barrier = MaintenanceBarrier(self.db, different)
        self.assertTrue(barrier.status()["fenced"])
        self.assertFalse(barrier.status()["owner_current"])
        with self.assertRaises(DrainRefused):
            barrier.abort(request_id=self.request, expected_owner=different)
        with self.assertRaises(DrainRefused):
            with barrier.admission():
                pass
