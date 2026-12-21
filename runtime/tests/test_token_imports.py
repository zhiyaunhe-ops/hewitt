"""Exercise native file signatures and replay behavior through the same pipeline as the HUD."""
import csv
from io import BytesIO
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from codex_turns import CodexTurns
from hud_activity import AgentActivity
from hud_costs import normalize_model, rollup, summarize
from token_imports import CURSOR_FIELDS
from token_sources import discover_token_sources, _summarize_discovered, ZSTD_MAGIC


STAMP = "2026-11-01T16:23:12Z"


class ImportTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def lines(self, name, *rows):
        file = self.root / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
        return file

    def summary(self):
        return _summarize_discovered(discover_token_sources([self.root], include_defaults=False))

    def test_claude_streaming_and_yonbuddy_mirrors(self):
        msg = {"id": "c1", "model": "claude-opus-5.5", "usage": {
            "input_tokens": 80, "cache_read_input_tokens": 100,
            "cache_creation_input_tokens": 20, "output_tokens": 3}}
        item = dict(sessionId="cc", type="assistant", message=msg, timestamp=STAMP)
        later = dict(item, message=dict(msg,usage=dict(msg["usage"], output_tokens=20)))
        self.lines("claude.jsonl",item,later,dict(type="result",total_cost_usd=40))
        header = dict(type="session_meta", payload=dict(id="y"))
        record = dict(type="token_usage_record", timestamp=STAMP, payload={
            "response_id":"xyz", "model":"gpt-6-sol", "usage":{"input_tokens":200,
            "cached_input_tokens":100,"output_tokens":20,"reasoning_output_tokens":15}})
        self.lines("yonyou-bridge/session.jsonl",header,record)
        self.lines("archived/rollout.jsonl",header,record)
        result = self.summary()
        self.assertEqual(set(result), {"claude","yonbuddy"})
        self.assertEqual(result["claude"]["tokens"], 220)
        self.assertEqual(result["claude"]["write"], 20)
        self.assertEqual(result["claude"]["calls"], 1)
        self.assertEqual(result["claude"]["estimated_cost"], {"USD":.00084})
        self.assertEqual(result["yonbuddy"]["tokens"], 220)
        self.assertEqual(result["yonbuddy"]["estimated_cost"], {"USD":.00042})

    def test_pi_and_openclaw_cache_excludes_input_and_gemini_includes_cache(self):
        for directory in (".pi/agent/sessions", ".openclaw/agents/main/sessions"):
            header = {"type":"session", "version":3, "id":"s"}
            m = {"role":"assistant", "model":"anthropic/claude-sonnet-5-5",
                 "usage":{"input":80, "cacheRead":100, "cacheWrite":20, "output":20, "totalTokens":220}}
            row = {"type":"message", "message":m, "id":"p", "timestamp":STAMP}
            self.lines(directory+"/one.jsonl", header,row,row)
        header = {"sessionId":"gg", "projectHash":"project"}
        g = dict(type="gemini", id="g", timestamp=STAMP, model="gemini-4-carbon",
                 tokens=dict(input=195,cached=100,tool=5,output=12,thoughts=8,total=220))
        self.lines(".gemini/tmp/hash/chats/session-a.json",dict(header,messages=[g]))
        self.lines(".gemini/tmp/hash/chats/session-b.jsonl",header,g,{"$set":{"messages":[g]}})
        result = self.summary()
        self.assertEqual(set(result), {"pi","openclaw","gemini"})
        for key, counts in result.items():
            with self.subTest(source=key):
                self.assertEqual([counts[k] for k in ("calls","input","cached","output","tokens")],
                                 [1,200,100,20,220])
                self.assertEqual(counts["skipped"], 0)
        self.assertEqual(result["gemini"]["estimated_cost"], {"USD":.00082})

    def test_opencode_step_finish_only(self):
        db = sqlite3.connect(self.root / "opencode.db")
        db.executescript("""CREATE TABLE message(id TEXT,data TEXT);
            CREATE TABLE part(id TEXT,message_id TEXT,time_created INTEGER,data TEXT);""")
        tokens = dict(input=80,output=12,reasoning=8,cache=dict(read=100, write=20))
        parent = dict(role="assistant",modelID="gpt-6.2-sol",tokens=tokens)
        db.execute("INSERT INTO message VALUES ('msg',?)",(json.dumps(parent),))
        for i, typ in enumerate(("step-start","step-finish","text","step-finish")):
            db.execute("INSERT INTO part VALUES (?,'msg',1787000000000,?)",
                       (str(i),json.dumps(dict(type=typ,tokens=tokens))))
        db.commit()
        db.close()
        result = self.summary()["opencode"]
        self.assertEqual((result["calls"],result["tokens"],result["write"]), (2,440,40))
        self.assertEqual(result["skipped"],0)

    def test_csv_overlapping_exports_preserve_distinct_identical_rows(self):
        for path in ("cursor-usage-a.csv", "usage-events-b.csv"):
            with (self.root / path).open("w", encoding="utf-8-sig", newline="") as stream:
                writer = csv.writer(stream)
                writer.writerow(CURSOR_FIELDS)
                for _ in range(2):
                    writer.writerow([STAMP, "gpt-6.2-sol", 80, 20, "1,100", 20, 1220])
        cursor = self.summary()["cursor"]
        self.assertEqual((cursor["calls"],cursor["tokens"],cursor["write"]), (2,2440,40))

    def test_dsh_model_in_response_and_isolated_bad_counter(self):
        self.lines("input.hewitt-usage.jsonl", dict(harness="codex", request_id="a"))
        (self.root/"agent.jsonl.zstd").write_bytes(ZSTD_MAGIC)
        u = dict(inputTokens=90,cacheReadTokens=100,cacheWriteTokens=10,outputTokens=20,totalTokens=220)
        m = dict(id="i",source=dict(model="deepseek-v4.1-flash"))
        events = [dict(type="session",version=4,id="s"),
                  dict(type="assistant/message",time=1787000000000,data=dict(message=m,usage=u)),
                  dict(type="assistant/message",time=1787000000001,
                       data=dict(message=dict(m,id="bad"),usage=dict(u,totalTokens=5)))]
        proc = MagicMock()
        proc.stdout = BytesIO("".join(json.dumps(r)+"\n" for r in events).encode())
        proc.wait.return_value = 0
        # Discover real files before mocking just the Zstd decoder. On Windows
        # discovery may independently spawn the native directory scanner.
        discovered = discover_token_sources([self.root], include_defaults=False)
        with patch("hud_activity.subprocess.Popen") as popen:
            popen.return_value.__enter__.return_value = proc
            result = _summarize_discovered(discovered)
        self.assertEqual(result["dsh"]["models"], {"deepseek-flash":220})
        self.assertIn("CNY",result["dsh"]["estimated_cost"])
        self.assertEqual(result["dsh"]["skipped"],1)
        self.assertEqual(result["custom"]["skipped"],1)

    def test_unpriced_script_rows_invalid_items_and_forced_refresh(self):
        row = dict(harness="dots",request_id="req-1",timestamp=STAMP,model="new model <private>",
                   input=100, cached=20, write=10, output=10)
        self.lines("x.hewitt-usage.jsonl",row,row,dict(row,cached=92),dict(row,output=-1),
                   dict(row,timestamp="2026-02-01"),dict(row,harness="__proto__"),
                   dict(row,harness="bad/path"),dict(row,harness="codex"),dict(row,input=True))
        agents = AgentActivity(None,CodexTurns([]),[],search_roots=[self.root],include_defaults=False)
        first = agents.read()
        self.assertEqual(first["errors"], {"custom":7})
        sample, = first["usage"]
        self.assertEqual(sample["hour"], "2026-11-02T00")
        self.assertEqual(sample["source"],"dots")
        self.assertEqual(sample["calls"],1)
        self.assertEqual(sample["model"],"unknown")
        self.assertNotIn("private", json.dumps(first))
        self.assertNotIn("req-1", json.dumps(first))
        self.lines("other.hewitt-usage.jsonl", row,dict(row,request_id="req-2",model="gpt-6.3-astra"))
        self.assertIs(agents.read(reuse=True), first)
        totals = rollup(agents.read(force=True)["usage"])
        self.assertEqual((totals["calls"],totals["tokens"],totals["unpriced_tokens"]), (2,220,110))
        self.assertEqual(totals["estimated_cost"], {"USD":.001068})

    def test_per_request_long_threshold_and_unsupported_models(self):
        rows = list(summarize("custom", [
            ("2026-01-01T00","gpt-6.1-terra",272000,0,0,0),
            ("2026-01-01T00","gpt-6.1-terra",272001,272000,0,1),
        ]))
        self.assertEqual([r["rates"][-1] for r in rows], [5,7.5])
        self.assertEqual(normalize_model("claude-sonnet-5-9"), "unknown")
        self.assertEqual(normalize_model("claude-sonnet-4-5-20250929"), "claude-sonnet-4-5")
        self.assertEqual(normalize_model("not-gpt-6.2-sol"), "unknown")

    def test_scripts_can_forward_provider_usage_without_prompts_or_double_counting_reasoning(self):
        for fmt, usage in {
            "responses": dict(input_tokens=100, output_tokens=10, total_tokens=110,
                              input_tokens_details=dict(cached_tokens=20, cache_write_tokens=5),
                              output_tokens_details=dict(reasoning_tokens=6)),
            "chat": dict(prompt_tokens=100, completion_tokens=10, prompt_cache_hit_tokens=20,
                         completion_tokens_details=dict(reasoning_tokens=6), total_tokens=110),
            "gemini": dict(promptTokenCount=97, cachedContentTokenCount=20, toolUsePromptTokenCount=3,
                           candidatesTokenCount=4, thoughtsTokenCount=6, totalTokenCount=110),
            "anthropic": dict(input_tokens=75, cache_read_input_tokens=20, cache_creation_input_tokens=5,
                              output_tokens=10),
        }.items():
            self.lines(fmt+".hewitt-usage.jsonl", dict(harness="demo-"+fmt, request_id="r", format=fmt,
                                                      timestamp=STAMP, model="unknown", usage=usage))
        results = self.summary()
        self.assertEqual(len(results),4)
        for key, item in results.items():
            with self.subTest(source=key):
                self.assertEqual([item[k] for k in ("input","cached","output","tokens")], [100,20,10,110])
                self.assertEqual(item["write"], 5 if key in ("demo-responses","demo-anthropic") else 0)


if __name__ == "__main__":
    unittest.main()
