"""HTTP route coverage with the executor and evaluation subprocess mocked."""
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
    def __init__(self, *args, **kwargs): self.started = False
    def start(self): self.started = True
    def close(self): self.started = False


class FakeEvaluation:
    def __init__(self, store): self.refresh_calls = 0
    def start_catchup(self): pass
    def view(self, date=None):
        return {'available': False, 'date': date or '2026-11-16', 'job': {'state': 'idle'},
                'message': '评估组件尚未安装，任务工作台仍可照常使用。'}
    def refresh(self, date=None):
        self.refresh_calls += 1
        return {'state': 'running', 'date': date}
    def triage(self, **kwargs): return {'execution_requested': False}
    def report_path(self, *args, **kwargs): raise ValueError('no report')
    def close(self): pass


class EvaluationApiTests(unittest.TestCase):
    def test_get_and_manual_refresh_routes_keep_optional_component_available(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        store = Store(str(Path(folder) / "ledger.sqlite3"))
        with socket.socket() as probe:
            probe.bind(('127.0.0.1', 0))
            port = probe.getsockname()[1]
        instances = []
        def service_factory(store):
            service = FakeEvaluation(store)
            instances.append(service)
            return service
        with patch('workbench.Workbench', FakeWorkbench), patch('evaluation_service.EvaluationService', side_effect=service_factory):
            thread = threading.Thread(target=app.serve, args=(store, '127.0.0.1', port), daemon=True)
            thread.start()
            base = f'http://127.0.0.1:{port}'
            try:
                for _ in range(50):
                    try:
                        with urlopen(base + '/api/evaluation', timeout=1) as response:
                            view = json.loads(response.read())
                        break
                    except OSError:
                        time.sleep(.05)
                else:
                    self.fail('evaluation API did not become available')
                self.assertTrue(view['ok'])
                self.assertFalse(view['data']['available'])
                self.assertIn('尚未安装', view['data']['message'])
                self.assertEqual(0, instances[0].refresh_calls)
                payload = json.dumps({'action': 'refresh', 'arguments': {'date': '2026-11-16'}}).encode()
                req = Request(base + '/api/evaluation', data=payload, headers={'Content-Type': 'application/json'}, method='POST')
                with urlopen(req, timeout=2) as response:
                    result = json.loads(response.read())
                self.assertTrue(result['ok'])
                self.assertEqual(1, instances[0].refresh_calls)
            finally:
                try:
                    req = Request(base + '/api/service/stop', data=b'{}', method='POST')
                    with urlopen(req, timeout=3): pass
                except OSError:
                    pass
                thread.join(4)
                self.assertFalse(thread.is_alive())


if __name__ == '__main__':
    unittest.main()
