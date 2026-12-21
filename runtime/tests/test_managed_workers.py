import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "runtime"))
import managed_workers as workers


@unittest.skipUnless(sys.platform == "win32", "Windows singleton locks")
class ManagedWorkerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        folder = Path(tmp.name)
        self.db = folder / "ledger.sqlite3"
        self.db.touch()
        self.cursor = folder / "returns.cursor"
        self.binding = folder / "binding.json"
        self.cfg = dict(hewitt_host=dict(root=str(ROOT), port=9341), db=str(self.db),
                        python=sys.executable, resident_terminal_recovery=True,
                        sample_return_wake=dict(cursor=str(self.cursor)))
        self.binding.write_text(json.dumps(self.cfg))
        self.group = workers.ManagedWorkers(self.binding, self.db, 9341)

    def test_reuse_and_only_replace_missing_owner(self):
        from hud_wake import file_lock
        with patch.object(workers, "launch") as start:
            start.return_value.poll.return_value = None
            with file_lock(self.db.with_suffix(".dsh-worker.lock")):
                with file_lock(self.cursor.with_suffix(".watch.lock")):
                    self.assertEqual({"serve":"owned", "sample_return_wake":"owned"}, self.group.check())
                    start.assert_not_called()
                self.assertEqual("starting", self.group.check()["sample_return_wake"])
                self.group.check()
                start.assert_called_once_with(ROOT,self.binding,"sample_return_wake")
                start.return_value.poll.return_value = 1
                self.assertEqual("backoff", self.group.check()["sample_return_wake"])
            self.group.check()
            self.assertEqual("serve", start.call_args.args[-1])

    def test_wrong_ledger_and_maintenance_never_start_workers(self):
        with patch.object(workers,"launch") as start:
            self.cfg["db"] = str(self.cursor)
            self.binding.write_text(json.dumps(self.cfg))
            with self.assertRaises(ValueError):
                self.group.check()
            self.cfg.pop("hewitt_host")
            self.binding.write_text(json.dumps(self.cfg))
            self.assertEqual({},self.group.check())
            start.assert_not_called()
