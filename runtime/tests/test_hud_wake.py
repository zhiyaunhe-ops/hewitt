"""Unit and integration tests for Hewitt Task HUD, wake journal, and Pass Limit."""

import gzip
import json
from pathlib import Path
import os
import sys
from unittest.mock import patch
import tempfile
import threading
import time
import unittest
import urllib.request
import zlib

ROOT = Path(__file__).resolve().parents[1]
DSH_DIR = ROOT.parent / "dsh"
for p in (str(ROOT), str(DSH_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

from runtime import Store  # noqa: E402
from hud_wake import HARNESS_ABILITIES, WakeJournal, deliver_to_harness, send_journaled_wake  # noqa: E402
from hud_service import HudService  # noqa: E402
import app as runtime_app  # noqa: E402


class HudWakeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.ledger = self.root / "ledger.sqlite3"
        self.store = Store(str(self.ledger))
        self.journal_db = self.root / "wake.sqlite3"
        config = self.root / "binding.json"
        config.write_text("{}", encoding="utf-8")
        env = patch.dict(os.environ, {"YONCLAW_TOOLKIT_CONFIG": str(config)})
        env.start()
        self.addCleanup(env.stop)

    def tearDown(self):
        self.tmp.cleanup()

    def test_yoncode_capabilities_describe_only_implemented_direct_routes(self):
        service = HudService(self.store, journal_db=self.journal_db,
                             probe_processes=False, probe_tailscale=False)
        snapshot = service.snapshot(scope="light")
        yoncode = next(row for row in snapshot["harnesses"] if row["id"] == "yoncode")
        for capability in ("wake_idle", "queue", "steer", "start_session"):
            self.assertFalse(HARNESS_ABILITIES["yoncode"][capability])
            self.assertFalse(yoncode[capability])
        self.assertIn("DSH Toolkit ledger", yoncode["transport"])
        self.assertIn("direct HUD wake is unsupported", yoncode["transport"])

    def test_unsupported_routes_do_not_send_or_dispatch_work(self):
        task = self.store.create_task("Pending", "Require real ledger dispatch")
        item = self.store.add_item(task["id"], "pending", "Still pending")
        before = self.store.get_task(task["id"])
        journal = WakeJournal(self.journal_db)
        with patch("hud_wake.subprocess.run") as run, patch("hud_wake.urllib.request.urlopen") as urlopen:
            with self.assertRaisesRegex(RuntimeError, "DSH Toolkit ledger"):
                send_journaled_wake(journal, target_harness="yoncode", target_id="bridge.py serve",
                                    item_id=item["id"], message="Continue", codex_exe="must-not-run")
            for harness in ("dsh", "unimplemented"):
                with self.subTest(harness=harness), self.assertRaisesRegex(RuntimeError, "does not support direct wake"):
                    deliver_to_harness(harness, "target", "Continue", codex_exe="must-not-run")
            run.assert_not_called()
            urlopen.assert_not_called()
        after = self.store.get_task(task["id"])
        self.assertEqual(before["items"], after["items"])
        self.assertEqual(before["automation"], after["automation"])
        self.assertEqual([], self.store.list_attempts(task["id"]))
        entries = journal.list_recent()
        self.assertEqual(1, len(entries))
        self.assertEqual("failed", entries[0]["status"])
        self.assertIn("DSH Toolkit ledger", entries[0]["detail"])

    def test_journal_dedup_and_pass_limit_circuit_breaker(self):
        journal = WakeJournal(self.journal_db)
        sent_calls = []

        def fake_deliver(harness, target_id, message, **kwargs):
            sent_calls.append((harness, target_id, message))
            return {"ok": True, "harness": harness, "stdout": f"queued:{len(sent_calls)}", "desktop_active": True}

        # 1. Duplicate fingerprint blocked within TTL
        r1 = send_journaled_wake(
            journal,
            target_harness="codex",
            target_id="thread-1",
            message="hello wake",
            seqs=[10],
            deliver_fn=fake_deliver,
        )
        r2 = send_journaled_wake(
            journal,
            target_harness="codex",
            target_id="thread-1",
            message="hello wake",
            seqs=[10],
            deliver_fn=fake_deliver,
        )
        self.assertTrue(r1["delivered"])
        self.assertFalse(r2["delivered"])
        self.assertTrue(r2["duplicate"])
        self.assertEqual(len(sent_calls), 1)

        # 2. Pass Limit: allow 3 consecutive passes, hold on 4th
        for seq in (11, 12, 13):
            ok, count = journal.evaluate_pass_limit("item-a", "sample-key-a", "SAMPLE Key A", seq, limit_cap=3)
            self.assertTrue(ok)
            self.assertEqual(count, seq - 10)
        ok4, count4 = journal.evaluate_pass_limit("item-a", "sample-key-a", "SAMPLE Key A", 14, limit_cap=3)
        self.assertFalse(ok4)
        self.assertEqual(count4, 3)

        # 3. Human reset clears pass counter
        reset = journal.reset_pass_limit("item-a")
        self.assertEqual(reset["consecutive_passes"], 0)
        self.assertIsNone(reset["held_reason"])
        ok5, count5 = journal.evaluate_pass_limit("item-a", "sample-key-a", "SAMPLE Key A", 15, limit_cap=3)
        self.assertTrue(ok5)
        self.assertEqual(count5, 1)

    def test_http_hud_routes_etag_and_sse(self):
        task = self.store.create_task("HTTP HUD Task", "Test HTTP routes")
        item = self.store.add_item(task["id"], "http-demo", "HTTP Demo Item")
        claim = self.store.claim(task["id"], "tester")
        self.store.defer(item["id"], claim["claim_token"], {"user_question": "Which date?"}, "Waiting for input", blocked=True)

        # Start serve() on an ephemeral port in a daemon thread
        import socket
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]

        from hud_worklog import WorkLog
        from test_codex_worklog import header, ask, answer, DAY
        roots = self.root / "rollouts"
        roots.mkdir()
        (roots / "session.jsonl").write_text("".join(
            json.dumps(r, ensure_ascii=False)+"\n" for r in [header(), *ask(), answer(150)]), encoding="utf8")
        journal = patch("evaluation_service.WorkLog", return_value=WorkLog(self.ledger, [roots]))
        journal.start()
        self.addCleanup(journal.stop)
        t = threading.Thread(target=runtime_app.serve, args=(self.store, "127.0.0.1", port), daemon=True)
        t.start()
        base = f"http://127.0.0.1:{port}"
        for _ in range(40):
            try:
                with urllib.request.urlopen(f"{base}/api/health", timeout=1) as r:
                    if r.status == 200:
                        break
            except Exception:
                time.sleep(0.1)

        try:
            # HTML / CSS / JS assets
            with urllib.request.urlopen(f"{base}/api/health", timeout=3) as response:
                ui_build = json.load(response)["ui_build"]
            self.assertRegex(ui_build, r"^[0-9a-f]{16}$")
            with urllib.request.urlopen(f"{base}/evaluation?date=2025-01-01", timeout=3) as response:
                self.assertEqual(response.url.split("#")[0], f"{base}/hud?date=2025-01-01")
                self.assertIn('id="eval-report"', response.read().decode("utf-8"))
            for path, token in (("/", "suite-main"), ("/hud", "Hewitt HUD"), ("/hud.css", "--yoncode"), ("/hud-ui.js", "EventSource"),
                                ("/hud/insights", "数据来源与 PR"), ("/hud-insights.js", "/api/hud/insights"),
                                ("/hud-insights.css", "--yoncode")):
                with urllib.request.urlopen(f"{base}{path}", timeout=3) as r:
                    self.assertEqual(r.status, 200)
                    self.assertEqual(r.headers.get("Cache-Control"), "no-store")
                    self.assertEqual(r.headers.get("X-Toolkit-UI-Build"), ui_build)
                    content = r.read().decode("utf-8")
                    self.assertIn(token, content)
                    if path in ("/", "/hud"):
                        self.assertIn(f'/hud-ui.js?v={ui_build}', content)
                    if path == "/hud/insights":
                        self.assertIn(f'/hud-insights.js?v={ui_build}', content)
                        self.assertIn('id="tool-reviews"', content)
                        self.assertIn('id="pr-list"', content)
            with urllib.request.urlopen(f"{base}/api/hud/insights?source=hewitt&date=2025-01-01", timeout=3) as response:
                projection = json.load(response)["data"]
                self.assertEqual(projection["state"], "ok")
                self.assertEqual(projection["date"], "2025-01-01")
                self.assertNotIn("items", projection["data"])
            for query in ("source=command", "source=usage&date=../", "source=review&date=2999-12-01"):
                with self.assertRaises(urllib.error.HTTPError) as bad:
                    urllib.request.urlopen(f"{base}/api/hud/insights?{query}", timeout=3)
                self.assertEqual(bad.exception.code, 400)
            with urllib.request.urlopen(f"{base}/hud-ui.js?v={ui_build}", timeout=3) as response:
                self.assertEqual(response.headers.get("X-Toolkit-UI-Build"), ui_build)
                self.assertIn("private, max-age=", response.headers["Cache-Control"])
                self.assertIn("EventSource", response.read().decode("utf-8"))
            for asset in ("hud-home.js", "hud-workspace.css", "hud-costs.js", "hud-costs.css",
                          "hud-worklog.js", "hud-worklog.css"):
                req = urllib.request.Request(f"{base}/{asset}?v={ui_build}", headers={"Accept-Encoding":"gzip"})
                with urllib.request.urlopen(req, timeout=3) as response:
                    self.assertEqual(response.headers["Content-Encoding"], "gzip")
                    self.assertEqual(gzip.decompress(response.read()), (ROOT / asset).read_bytes())

            worklog = f"{base}/api/hud/worklog?date={DAY}"
            with urllib.request.urlopen(worklog, timeout=3) as response:
                data = json.load(response)["data"]
                self.assertEqual(data["summary"]["solved"], 1)
                self.assertEqual(data["summary"]["solve"]["mean_ms"], 150000)
                self.assertIsNone(data["summary"]["check"]["mean_ms"])
            with urllib.request.urlopen(worklog+"&format=csv", timeout=3) as response:
                self.assertIn("sample-worklog-"+DAY, response.headers["Content-Disposition"])
                self.assertIn("已解决", response.read().decode("utf-8-sig"))
            with self.assertRaises(urllib.error.HTTPError) as bad_date:
                urllib.request.urlopen(f"{base}/api/hud/worklog?date=2999-01-01",timeout=3)
            self.assertEqual(bad_date.exception.code, 400)
            correction = urllib.request.Request(f"{base}/api/hud", data=json.dumps({
                "action":"worklog_count","arguments":{"id":"main","choice":"exclude","expected":"auto"}
            }).encode(),headers={"Content-Type":"application/json"})
            with patch.object(runtime_app, "writer_fence_present", return_value=True):
                with self.assertRaises(urllib.error.HTTPError) as denied:
                    urllib.request.urlopen(correction, timeout=3)
                self.assertEqual(denied.exception.code,403)
            with urllib.request.urlopen(correction, timeout=3) as response:
                self.assertEqual(json.load(response)["data"]["choice"],"exclude")
            with urllib.request.urlopen(worklog+"&refresh=1", timeout=3) as response:
                self.assertEqual(json.load(response)["data"]["summary"]["solved"],0)

            costs = f"{base}/api/hud/costs?start=2024-01-01&through=2024-01-31"
            with urllib.request.urlopen(costs, timeout=3) as response:
                self.assertEqual(json.load(response)["data"]["billing"]["entries"], [])
            charge = dict(id="bill-1", kind="plan", currency="USD", amount="12.34", label="Shared",
                          harnesses=["codex", "dots"], paid_on="2024-01-10",
                          start="2024-01-10", through="2024-02-09")
            request = urllib.request.Request(f"{base}/api/hud", data=json.dumps({
                "action": "save_charge", "arguments": charge}).encode(),
                headers={"Content-Type": "application/json"})
            with patch.object(runtime_app, "writer_fence_present", return_value=True):
                with self.assertRaises(urllib.error.HTTPError) as forbidden:
                    urllib.request.urlopen(request, timeout=3)
                self.assertEqual(forbidden.exception.code, 403)
            for _ in range(2):
                with urllib.request.urlopen(request, timeout=3) as response:
                    self.assertEqual(json.load(response)["data"]["version"], 1)
            with urllib.request.urlopen(costs, timeout=3) as response:
                view = json.load(response)["data"]
                self.assertEqual(view["billing"]["paid"], {"USD": {"plan": 1234, "total": 1234}})
                self.assertIsNone(view["usage"])

            with urllib.request.urlopen(f"{base}/api/workbench/task?id={task['id']}", timeout=3) as response:
                workbench_body = json.load(response)
                self.assertTrue(workbench_body["ok"])
            with urllib.request.urlopen(f"{base}/api/hud/item?id={item['id']}", timeout=3) as response:
                self.assertEqual(json.load(response)["data"]["id"], item["id"])

            # Snapshot + ETag 304
            with urllib.request.urlopen(f"{base}/api/hud/snapshot?scope=light", timeout=3) as r:
                self.assertEqual(r.status, 200)
                etag = r.headers.get("ETag")
                self.assertTrue(etag)
                body = json.loads(r.read().decode("utf-8"))
                self.assertTrue(body["ok"])
                self.assertEqual(body["data"]["schema"], "yonclaw.hud.v1")

            req_304 = urllib.request.Request(f"{base}/api/hud/snapshot?scope=light", headers={"If-None-Match": etag})
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(req_304, timeout=3)
            self.assertEqual(ctx.exception.code, 304)

            compressed = {"Accept-Encoding": "gzip", "X-HUD-Stream": "1"}
            req = urllib.request.Request(f"{base}/api/hud/snapshot?scope=full", headers=compressed)
            with urllib.request.urlopen(req, timeout=3) as r:
                self.assertEqual(r.headers.get("Content-Encoding"), "gzip")
                self.assertIn("hud;dur=", r.headers["Server-Timing"])
                snap = json.loads(gzip.decompress(r.read()))["data"]
                self.assertEqual(snap["scope"], "full")
            with urllib.request.urlopen(f"{base}/api/hud/events?scope=full&since={snap['revision']}", timeout=3) as r:
                self.assertEqual(r.readline(), b": connected\n")
            req = urllib.request.Request(f"{base}/api/hud/events?scope=light", headers=compressed)
            with urllib.request.urlopen(req, timeout=5) as r:
                stream = zlib.decompressobj(wbits=31)
                frame = b""
                while b"\n\n" not in frame:
                    chunk = r.read1(8192)
                    self.assertTrue(chunk)
                    frame += stream.decompress(chunk)
                event, identifier, data = frame.splitlines()[:3]
                self.assertEqual(event, b"event: snapshot")
                self.assertTrue(identifier.startswith(b"id: "))
                self.assertEqual(json.loads(data[6:])["scope"], "light")

            # SSE first snapshot frame
            with urllib.request.urlopen(f"{base}/api/hud/events?scope=light", timeout=5) as r:
                self.assertIn("text/event-stream", r.headers.get("Content-Type", ""))
                lines = []
                for _ in range(4):
                    line = r.readline().decode("utf-8")
                    lines.append(line)
                    if line.startswith("data: "):
                        break
                joined = "".join(lines)
                self.assertIn("event: snapshot", joined)
                self.assertIn("yonclaw.hud.v1", joined)
            original = next(row for row in body["data"]["attention_inbox"] if row.get("item_id") == item["id"])
            self.assertEqual(original["presentation"]["disposition"], "need_help")
            self.assertFalse(original["presentation"]["requires_human"])
            self.assertNotEqual(original["kind"], "human")
            # The older explicit reply endpoint remains compatible; old
            # checkpoint questions do not become current supervisory actions.
            question = next(row for row in workbench_body["data"]["attention"] if row["status"] == "open")
            args = {"attention_id": question["id"], "task_id": task["id"], "item_id": item["id"], "text": "Friday"}
            request = urllib.request.Request(f"{base}/api/hud", data=json.dumps({"action": "reply_attention", "arguments": args}).encode())
            with urllib.request.urlopen(request, timeout=3) as response:
                self.assertTrue(json.load(response)["ok"])
            with self.store.tx() as con:
                saved = con.execute("SELECT text FROM workbench_submissions WHERE attention_id=?", (args["attention_id"],)).fetchone()
                self.assertEqual(saved[0], "Friday")


            # The shipped HUD sends only handoff_id and text for a current
            # supervisor decision. Exercise the HTTP route, not just the service.
            human_task = self.store.create_task("Human HUD reply", "Test supervisor feedback")
            human_item = self.store.add_item(human_task["id"], "human-reply", "Human reply")
            self.store.scan_supervision([human_task["id"]])
            handoff = self.store.claim_supervision("fixture supervisor", [human_task["id"]])
            self.assertIsNotNone(handoff)
            handoff_id = handoff["handoff_id"]
            self.store.finish_supervision(
                handoff_id, handoff["claim_token"], "need_human_action", "需要本人验证",
                details={
                    "problem": "账户要求本人验证。",
                    "attempted_checks": [{"check": "检查已登录页面", "result": "需要本人验证"}],
                    "evidence": {"source": "fixture account page", "observed": "owner authentication"},
                    "why_agent_cannot_resolve": "只有本人持有验证器。",
                    "human_action": "完成当前已打开的账户验证。",
                    "options": ["完成验证", "保留等待"],
                    "recommendation": "完成验证后核查原结果。",
                    "resume_plan": "重新核查会话，然后验证原记录。",
                    "impact": "其他独立工作可以继续。",
                },
            )
            with self.store.tx() as con:
                before = tuple(con.execute("SELECT state, attempt FROM items WHERE id=?",
                                           (human_item["id"],)).fetchone())
            answer = "已完成账户验证。"
            payload = json.dumps({"action": "reply_attention", "arguments": {
                "handoff_id": handoff_id, "text": answer}}).encode("utf-8")

            def submit_handoff():
                request = urllib.request.Request(f"{base}/api/hud", data=payload)
                return urllib.request.urlopen(request, timeout=3)

            # A human handoff before any execution has no session. Never
            # silently redirect the command to a supervisor or a new session.
            with self.assertRaises(urllib.error.HTTPError) as rejected:
                submit_handoff()
            self.assertEqual(rejected.exception.code, 400)
            self.assertIn("没有可续接", json.load(rejected.exception)["error"])
            with self.store.tx() as con:
                persisted = con.execute("SELECT state, packet FROM supervisor_handoffs WHERE id=?",
                                        (handoff_id,)).fetchone()
                self.assertEqual(persisted["state"], "needs_human")
                self.assertNotIn("human_answer", json.loads(persisted["packet"]))
                self.assertEqual(before, tuple(con.execute("SELECT state, attempt FROM items WHERE id=?",
                                                          (human_item["id"],)).fetchone()))
        finally:
            req_stop = urllib.request.Request(f"{base}/api/service/stop", data=b"{}", method="POST")
            try:
                urllib.request.urlopen(req_stop, timeout=2)
            except Exception:
                pass
            t.join(timeout=3)


if __name__ == "__main__":
    unittest.main()
