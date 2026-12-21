from __future__ import annotations

import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import eval_runner  # noqa: E402


class EvaluationLockTests(unittest.TestCase):
    def test_crashed_holder_releases_kernel_lock_and_next_run_recovers(self):
        with tempfile.TemporaryDirectory() as td:
            output = Path(td)
            ready = output / "acquired"
            script = (
                "import sys,time; from pathlib import Path; "
                "sys.path.insert(0, sys.argv[1]); import eval_runner; "
                "out=Path(sys.argv[2]); "
                "ctx=eval_runner.evaluation_lock(out); ctx.__enter__(); "
                "Path(sys.argv[3]).write_text('ready'); time.sleep(60)"
            )
            process = subprocess.Popen(
                [sys.executable, "-c", script, str(Path(eval_runner.__file__).parent), str(output), str(ready)],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            try:
                deadline = time.monotonic() + 15
                while not ready.exists() and process.poll() is None and time.monotonic() < deadline:
                    time.sleep(0.05)
                self.assertTrue(ready.exists(), "subprocess did not acquire the evaluation lock")
                with self.assertRaises(SystemExit):
                    with eval_runner.evaluation_lock(output):
                        self.fail("overlapping evaluation was admitted")
            finally:
                process.terminate()
                process.wait(timeout=10)

            # The kernel releases the guard when its process dies. The next
            # evaluation can take over the marked run.lock left by the crash.
            with eval_runner.evaluation_lock(output):
                self.assertTrue((output / "run.lock" / "yonclaw-evaluation-v2").is_file())

    def test_unowned_legacy_lock_is_preserved_and_blocks_new_runner(self):
        with tempfile.TemporaryDirectory() as td:
            output = Path(td)
            legacy = output / "run.lock"
            contents = b"legacy PID 12345\n"
            legacy.write_bytes(contents)
            with self.assertRaisesRegex(SystemExit, "Existing run lock"):
                with eval_runner.evaluation_lock(output):
                    self.fail("new runner bypassed an unowned legacy lock")
            self.assertEqual(contents, legacy.read_bytes())

    def test_new_lock_publishes_the_existing_path_seen_by_legacy_runners(self):
        with tempfile.TemporaryDirectory() as td:
            output = Path(td)
            with eval_runner.evaluation_lock(output):
                # Older evaluators create run.lock as a directory. The marker
                # makes the path visible to those writers while the kernel
                # guard supplies crash-safe ownership for newer evaluators.
                self.assertTrue((output / "run.lock").is_dir())
                self.assertTrue((output / "run.lock" / "yonclaw-evaluation-v2").is_file())
                with self.assertRaises(SystemExit):
                    with eval_runner.evaluation_lock(output):
                        self.fail("second new runner entered an active run")


if __name__ == "__main__":
    unittest.main()
