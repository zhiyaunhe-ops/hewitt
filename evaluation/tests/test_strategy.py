import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import strategy


class StrategyTest(unittest.TestCase):
    day = datetime(2026, 12, 15, tzinfo=strategy.HKT)
    since = dict.fromkeys(strategy.LANES, day.isoformat())

    def session(self, calls, denied=False, prompt=None):
        prompt = prompt or 'SAMPLE UAT 隐藏模板字段\nPrior work for X: python tools/config-sync/lane.py apply x'
        events = [{"type":"session_started","timestamp": self.day.isoformat()},
                  {"type":"message","message":{"role":"USER","content":[{"type":"text","text":prompt}]}}]
        for n, (tool, args) in enumerate(calls):
            block = dict(type="tool_use",toolUseId=str(n),toolName=tool,input=json.dumps(args))
            events.append(dict(type="message", timestamp=(self.day+timedelta(seconds=2*n+1)).isoformat(), message=dict(role="ASSISTANT",content=[block])))
            events.append(dict(type="tool_ended", timestamp=(self.day+timedelta(seconds=2*n+2)).isoformat(), metadata=dict(toolUseId=str(n),isError=denied)))
            if denied:
                result = dict(type="tool_result", toolUseId=str(n), isError=True,
                              output=denied if isinstance(denied,str) else "Blocked by hook: YONBIP_MCP_REQUIRED")
                events.append(dict(type="message", message=dict(role="USER", content=[result])))
        events.append(dict(type="session_ended",metadata=dict(outcome="PARTIAL")))
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "test.jsonl"
            path.write_text("\n".join(map(json.dumps,events)), encoding="utf8")
            return strategy.analyze(path,self.day,self.day+timedelta(days=1),self.since)

    def test_lane(self):
        prep = self.session([("PowerShell",dict(command="python tools/config-sync/lane.py refresh x"))])
        self.assertEqual(prep["stages"], {"refresh":1})
        self.assertEqual(strategy.summarize([prep])["ui"]["missed"],1)
        plan = self.session([("PowerShell",dict(command="python -X utf8 tools/config-sync/lane.py plan x"))])
        metric = strategy.summarize([prep,plan])["ui"]
        self.assertEqual((metric["used"],metric["missed"],metric["with_route"]["success"]),(1,0,0))

    def test_kit_requires_execution(self):
        write = ("Write",dict(file_path="test.mjs",content="import {a} from 'yonbip-ego-kit.mjs'"))
        run = ("mcp",dict(server_name="browser-ai",tool_name="browser_run",
                          arguments=json.dumps(dict(codeFile="test.mjs"))))
        self.assertNotIn("kit",self.session([write])["hits"])
        self.assertEqual(strategy.summarize([self.session([run])])["kit"]["unknown"],1)
        self.assertIn("kit",self.session([write,run])["hits"])

    def test_mdf_is_a_known_bip_operation(self):
        row = self.session([("mcp__browser-ai__browser_run", {"mdf": {}})])
        summary = strategy.browser_summary([row])
        self.assertEqual((summary["mdf"], summary["wrapped"], summary["visible"]), (1,1,1))

    def test_browser_actions_and_unknowns(self):
        run = "mcp__browser-ai__browser_run"
        row = self.session([(run, dict(code="await ui.click('#a'); await sleep(60); // sleep(1)")),
                            (run, dict(code="return bip.runSteps(input.steps)")),
                            (run, dict(codeFile="unseen.mjs"))])
        b = strategy.browser_summary([row])
        self.assertEqual((b["wrapped"], b["visible"], b["scripts"], b["waits"]), (2,2,3,1))
        self.assertEqual(b["first_known"], 0)
        self.assertEqual(list(b["mcp_by_key"].values()), [3])
        denied = self.session([(run, dict(code="return 1"))], denied=True)
        self.assertIs(denied["browser"][0]["ok"], False)
        invalid = self.session([(run, dict(code="return 1"))], denied="Input validation error")
        self.assertIs(invalid["browser"][0]["ok"], False)
        nested = self.session([(run, dict(args={"runId":"nested"}, code="return bip.inspectPageCompact()"))],
                              denied="Missing required field: runId")
        self.assertIs(nested["browser"][0]["ok"], False)

    def test_pending_receipt_needs_terminal_execution(self):
        ids, outcomes = {}, {}
        def receipt(cid, data):
            strategy.browser_receipt(dict(toolUseId=cid, output=json.dumps(dict(data=data))), ids, outcomes)
        receipt("first", dict(executionId="A", state="running"))
        self.assertNotIn(ids["first"], outcomes)
        receipt("poll", dict(executions=[dict(executionId="A", state="succeeded", result=dict(ok=False)),
                                          dict(executionId="B", state="succeeded")]))
        self.assertIs(outcomes[ids["first"]], False)
        self.assertIs(outcomes["B"], True)

    def test_scope(self):
        for text in ("只读隐藏模板字段","审批步骤英文并改条件","诊断前端脚本同步"):
            self.assertFalse(strategy.eligible(text,self.day,self.since))
        self.assertFalse(strategy.eligible("审批步骤英文",self.day-timedelta(days=1),self.since))
        self.assertEqual(strategy.eligible("审批步骤英文",self.day,self.since),{"workflow"})

    def test_search_repeat(self):
        call = ("Grep",dict(pattern="fields"))
        self.assertEqual(self.session([call,call])["repeated"],[5])

    def test_hook_denial_is_not_a_miss(self):
        blocked = self.session([("PowerShell",dict(command="python tools/config-sync/lane.py refresh x"))], True)
        metric = strategy.summarize([blocked])["ui"]
        self.assertEqual((metric["used"],metric["blocked"],metric["missed"]),(0,1,0))
        self.assertEqual(blocked["lane_calls"][0]["denial"]["line"],5)

    def test_product_routes(self):
        name = "mcp__browser-ai__product_tools"
        row = self.session([(name, dict(action="config_sync")),
                            (name, dict(action="config_sync", args={"action":"search"})),
                            (name, dict(action="config_sync", operation="snapshot", args={"select":{"fields":["a"]}})),
                            (name, dict(action="cli", operation="yonbuilder_cli", args={"argv":["yonbuilder","ui","fields"]}))])
        self.assertEqual([c["route"] for c in row["product_calls"]], ["catalog","invalid","snapshot.select","cli.fields"])
        self.assertNotIn("ui",row["hits"])

    def test_first_scoped_read_timing(self):
        name = "mcp__browser-ai__run_begin"
        row = self.session([(name, {"goal":"catalog"}), (name, {"configSnapshot":{"template":"t"}})])
        call, = row["product_calls"]
        self.assertEqual(call["route"], "run_begin.configSnapshot")
        self.assertEqual((call["prior_calls"], call["before_ms"], call["elapsed_ms"]), (1, 3000, 1000))

    def test_edition_evidence(self):
        for term in ("会计科目", "模板设置", "自定义档案", "期初应收"):
            row = self.session([], prompt=f"SAMPLE 旗舰版{term}\nPrior work for X: 高级版 ncc_config")
            self.assertEqual(row["edition"], "旗舰版/其他")
            self.assertIsNone(self.session([], prompt=term))
        for call in [
            ("PowerShell", dict(command="node scripts/ncc-local-lane.mjs lookup")),
            ("mcp__browser-ai__run_begin", dict(domain_tag="高级版")),
            ("mcp__browser-ai__product_tools", dict(operation="ncc_open")),
        ]:
            self.assertEqual(self.session([call], prompt="核对余额")["edition"], "高级版")

    def test_same_key_does_not_mix_editions(self):
        base = self.session([])
        ncc = self.session([
            ("mcp__browser-ai__browser_run", dict(code="return 1")),
            ("mcp__browser-ai__product_tools", dict(action="config_sync", operation="snapshot")),
            ("PowerShell", dict(command="python tools/config-sync/lane.py plan x")),
            ("Grep", dict(pattern="x")), ("Grep", dict(pattern="x")),
        ], prompt="NC Cloud 隐藏模板字段")
        rows = [base, ncc]
        metrics = strategy.summarize(rows)
        self.assertEqual(strategy.browser_summary(rows), strategy.browser_summary([base]))
        self.assertEqual(metrics, strategy.summarize([base]))
        md = strategy.markdown(dict(start="a", end="b", files=2, errors=[], metrics=metrics, rows=rows))
        for expected in ("SAMPLE / YonBIP 样本 1", "高级版样本会话 1", "裸 `browser_run` 1",
                         "| snapshot | 0 |", "plan 0", "查询：— 个完结检索会话"):
            self.assertIn(expected, md)

    def test_secondary_root_only_adds_advanced_sessions(self):
        with tempfile.TemporaryDirectory() as folder:
            primary, extra = Path(folder) / "primary", Path(folder) / "extra"
            primary.mkdir()
            extra.mkdir()
            for root, name, prompt in [(primary, "shared", "SAMPLE 旗舰版"), (extra, "shared", "高级版"),
                                       (extra, "other", "SAMPLE UAT"), (extra, "advanced", "NC Cloud")]:
                events = [dict(type="session_started", timestamp=self.day.isoformat()),
                          dict(type="message", message=dict(role="USER", content=[dict(type="text", text=prompt)]))]
                (root / (name + ".jsonl")).write_text("\n".join(map(json.dumps, events)), encoding="utf8")
            config = dict(transcripts=primary, transcript_roots=[extra, primary], since=self.since)
            data = strategy.collect(config, self.day, self.day + timedelta(days=1))
        self.assertEqual([(r["session"], r["edition"]) for r in data["rows"]],
                         [("shared", "旗舰版/其他"), ("advanced", "高级版")])

    def test_ncc_routes_and_markdown(self):
        prompt = "HKC 4317 高级版科目辅助核算核对"
        events = [{"type": "session_started", "timestamp": self.day.isoformat()},
                  {"type": "message", "message": {"role": "USER", "content": [{"type": "text", "text": prompt}]}}]
        calls = [
            ("mcp__browser-ai__product_tools", dict(action="ncc_config", operation="ncc_baseline_read", args={"kind": "account_aux"})),
            ("mcp__browser-ai__product_tools", dict(action="ncc_config", operation="ncc_config_snapshot", args={"kind": "account_aux", "select": {"accountCodes": ["6001010403"]}})),
            ("mcp__browser-ai__product_tools", dict(action="ncc_config", operation="ncc_config_preview", args={"changes": []})),
            ("mcp__browser-ai__product_tools", dict(action="ncc_core", operation="ncc_open", args={"appcode": "10140ACCO"})),
            ("PowerShell", dict(command="node browser-ai-mcp/scripts/ncc-local-lane.mjs lookup --host erp.test --kind workbench")),
            ("mcp__browser-ai__browser_run", dict(purpose="observe", code="return 1;")),
        ]
        for n, (tool, args) in enumerate(calls):
            block = dict(type="tool_use", toolUseId=str(n), toolName=tool, input=json.dumps(args))
            events.append(dict(type="message", message=dict(role="ASSISTANT", content=[block])))
            events.append(dict(type="tool_ended", metadata=dict(toolUseId=str(n), isError=False)))
        events.append(dict(type="session_ended", metadata=dict(outcome="SUCCESS")))
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "ncc.jsonl"
            path.write_text("\n".join(map(json.dumps, events)), encoding="utf8")
            row = strategy.analyze(path, self.day, self.day + timedelta(days=1), self.since)
        self.assertEqual(row["edition"], "高级版")
        self.assertEqual(
            [c["route"] for c in row["ncc_calls"]],
            ["ncc_config.baseline_read", "ncc_config.snapshot.select", "ncc_config.preview", "ncc_core.open", "ncc_local_lane"],
        )
        self.assertEqual(row["raw_browser_runs"], 1)
        md = strategy.markdown(dict(start="2026-12-15", end="2026-12-15", files=1, errors=[], metrics=strategy.summarize([row]), rows=[row]))
        self.assertIn("### 高级版 MCP 快车道与本地基线调用", md)
        self.assertIn("ncc_config.snapshot.select", md)
        self.assertIn("5/6 (83.3%)", md)
