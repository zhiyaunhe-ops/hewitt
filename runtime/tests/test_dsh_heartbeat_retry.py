"""Heartbeat contention tests: exact claim ownership remains the gate."""
from contextlib import closing, redirect_stderr
import io
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "dsh"))
import bridge
from runtime import Store, TaskError


def sqlite_error(code):
    error = sqlite3.OperationalError("fixture only")
    error.sqlite_errorcode = code
    return error


class HeartbeatRetryTests(unittest.TestCase):
    def test_live_retry_requires_exact_local_process_and_attempt(self):
        import os
        import json
        from process_identity import observe_process
        from resident_dispatch import LeaseRenewal
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "ledger.sqlite3")
            task = store.create_task("Heartbeat", "Exact live process")["id"]
            store.add_item(task, "one", "Original")
            item = store.claim(task, "test")
            request = store.attempt_start(item["id"], item["claim_token"], "yoncode")["id"]
            renewal = LeaseRenewal(Mock(store=store), item)
            pid = os.getpid()
            for identity, expected in ((observe_process(pid)["identity"], True), ("old", False)):
                with store.tx() as con:
                    con.execute("UPDATE attempts SET detail=? WHERE id=?",
                                (json.dumps(dict(process_id=pid, process_identity=identity)), request))
                self.assertEqual(expected, renewal._live_attempt(request))
                self.assertFalse(renewal._live_attempt("wrong"))

    def test_busy_keeps_same_token_and_restores_normal_interval(self):
        store, stop = Mock(), Mock()
        stop.wait.side_effect = [False, False, False, True]
        store.heartbeat.side_effect = [sqlite_error(sqlite3.SQLITE_BUSY), sqlite_error(sqlite3.SQLITE_BUSY), None]
        log = io.StringIO()
        with redirect_stderr(log):
            bridge.renew_claim(store, "original", "claim", stop)
        self.assertEqual([45, 2, 2, 45], [call.args[0] for call in stop.wait.call_args_list])
        self.assertEqual([("original", "claim", 300)] * 3, [call.args for call in store.heartbeat.call_args_list])
        self.assertEqual(1, log.getvalue().count("delayed"))
        self.assertEqual(1, log.getvalue().count("recovered"))

    def test_busy_followed_by_loss_of_ownership_does_not_retry(self):
        store, stop = Mock(), Mock()
        stop.wait.return_value = False
        store.heartbeat.side_effect = [sqlite_error(sqlite3.SQLITE_BUSY), TaskError("Claim is stale")]
        with redirect_stderr(io.StringIO()):
            bridge.renew_claim(store, "original", "claim", stop)
        self.assertEqual(2, store.heartbeat.call_count)

    def test_stop_during_contention_does_not_retry_after_stop(self):
        store, stop = Mock(), Mock()
        stop.wait.side_effect = [False, True]
        store.heartbeat.side_effect = sqlite_error(sqlite3.SQLITE_BUSY)
        with redirect_stderr(io.StringIO()):
            bridge.renew_claim(store, "original", "claim", stop)
        self.assertEqual([45, 2], [call.args[0] for call in stop.wait.call_args_list])
        self.assertEqual(1, store.heartbeat.call_count)

    def test_repeated_busy_then_expired_exact_claim_is_not_revived(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "expired.sqlite3"
            store = Store(db)
            goal = store.create_task("Fixture", "No resurrection")
            item = store.add_item(goal["id"], "original", "Original")
            claim = store.claim(goal["id"], "fixture", lease_seconds=90)
            expires = claim["lease_until"]
            token = claim["claim_token"]
            stop = Mock()
            stop.wait.return_value = False
            heartbeat = store.heartbeat
            failures = iter([sqlite3.SQLITE_BUSY, sqlite3.SQLITE_BUSY, None])
            def busy_until_expiry(*args):
                code = next(failures)
                if code is not None:
                    raise sqlite_error(code)
                with patch("runtime.time.time", return_value=expires + 1):
                    return heartbeat(*args)
            with patch.object(store, "heartbeat", side_effect=busy_until_expiry) as called, redirect_stderr(io.StringIO()):
                bridge.renew_claim(store, item["id"], token, stop)
            self.assertEqual([45, 2, 2], [call.args[0] for call in stop.wait.call_args_list])
            self.assertEqual([token] * 3, [call.args[1] for call in called.call_args_list])
            with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as con:
                self.assertEqual((expires,), con.execute(
                    "SELECT lease_until FROM items WHERE id=?", (item["id"],)).fetchone())

    def test_nonbusy_failure_is_not_swallowed(self):
        store, stop = Mock(), Mock()
        stop.wait.return_value = False
        store.heartbeat.side_effect = sqlite_error(sqlite3.SQLITE_IOERR)
        with self.assertRaises(sqlite3.OperationalError):
            bridge.renew_claim(store, "original", "claim", stop)
        self.assertEqual(1, store.heartbeat.call_count)

    @unittest.skipUnless(sys.platform == "win32", "uses the real Windows launcher and SQLite lock")
    def test_real_windows_writer_unlock_renewal(self):
        writer_code = (
            "import sqlite3,sys; c=sqlite3.connect(sys.argv[1]); c.execute('BEGIN IMMEDIATE'); "
            "print('ready',flush=True); sys.stdin.readline(); c.rollback(); c.close()"
        )
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "lease.sqlite3"
            store = Store(db)
            goal = store.create_task("Fixture", "Keep original lease")
            item = store.add_item(goal["id"], "original", "Original")
            claim = store.claim(goal["id"], "fixture", lease_seconds=90)
            old_expiry = claim["lease_until"]
            with subprocess.Popen([sys.executable, "-B", "-c", writer_code, str(db)],
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as child:
                try:
                    self.assertEqual("ready", child.stdout.readline().strip())
                    stop, busy, renewed = threading.Event(), threading.Event(), threading.Event()
                    original = store.heartbeat
                    def watcher(*args):
                        result = original(*args)
                        renewed.set()
                        return result
                    original_busy = bridge._sqlite_busy
                    def observe_busy(error):
                        yes = original_busy(error)
                        if yes:
                            busy.set()
                        return yes
                    with patch.object(store, "heartbeat", side_effect=watcher), patch.object(bridge, "_sqlite_busy", side_effect=observe_busy):
                        thread = threading.Thread(target=bridge.renew_claim,
                            args=(store, item["id"], claim["claim_token"], stop),
                            kwargs={"interval": .02, "busy_delay": .10}, daemon=True)
                        thread.start()
                        try:
                            self.assertTrue(busy.wait(22), "real SQLite timeout was not observed")
                            child.stdin.write("\n")
                            child.stdin.flush()
                            self.assertEqual(0, child.wait(5))
                            self.assertTrue(renewed.wait(6), "heartbeat did not recover after the writer released")
                        finally:
                            stop.set()
                            if child.poll() is None:
                                child.terminate()
                                child.wait(5)
                            thread.join(6)
                        self.assertFalse(thread.is_alive())
                    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as con:
                        row = con.execute("SELECT state,attempt,claim_token,lease_until FROM items WHERE id=?",
                                          (item["id"],)).fetchone()
                        self.assertEqual(("running", 1, claim["claim_token"]), row[:3])
                        self.assertGreater(row[3], old_expiry)
                finally:
                    if child.poll() is None:
                        child.terminate()
                        child.wait(5)
