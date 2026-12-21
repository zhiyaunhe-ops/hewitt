"""HTTP download route for the task-efficiency evidence snapshot."""
import json
from pathlib import Path
import socket
import sys
import tempfile
import threading
import time
import unittest
from urllib.request import Request, urlopen
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import app  # noqa: E402
from runtime import Store  # noqa: E402


class FakeWorkbench:
    def __init__(self, *args, **kwargs): pass
    def start(self): pass
    def close(self): pass


class FakeEvaluation:
    def __init__(self, store): pass
    def start_catchup(self): pass
    def efficiency_export(self, date):
        return {"date": date, "unit": "work_item", "summary": {"accepted_items": 1,
                "first_claim_acceptance_rate": None}, "tokens": {"input_tokens": None}}
    def close(self): pass


class TaskEfficiencyApiTests(unittest.TestCase):
    def test_export_download_returns_selected_date_json_without_provider_execution(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        store = Store(str(Path(folder) / "ledger.sqlite3"))
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        with patch("workbench.Workbench", FakeWorkbench), \
             patch("evaluation_service.EvaluationService", FakeEvaluation):
            thread = threading.Thread(target=app.serve,
                args=(store, "127.0.0.1", port), daemon=True)
            thread.start()
            base = f"http://127.0.0.1:{port}"
            try:
                for _ in range(50):
                    try:
                        with urlopen(base + "/api/evaluation/efficiency?date=2026-11-16", timeout=1) as response:
                            body = json.loads(response.read())
                            content_type = response.headers.get("Content-Type")
                            disposition = response.headers.get("Content-Disposition")
                        break
                    except OSError:
                        time.sleep(.05)
                else:
                    self.fail("task-efficiency export route did not become available")
                self.assertEqual("application/json; charset=utf-8", content_type)
                self.assertIn('filename="task-efficiency-2026-11-16.json"', disposition)
                self.assertEqual("2026-11-16", body["date"])
                self.assertEqual("work_item", body["unit"])
                self.assertIsNone(body["summary"]["first_claim_acceptance_rate"])
                self.assertIsNone(body["tokens"]["input_tokens"])
            finally:
                try:
                    stop = Request(base + "/api/service/stop", data=b"{}", method="POST")
                    with urlopen(stop, timeout=3): pass
                except OSError:
                    pass
                thread.join(4)
                self.assertFalse(thread.is_alive())


if __name__ == "__main__":
    unittest.main()
