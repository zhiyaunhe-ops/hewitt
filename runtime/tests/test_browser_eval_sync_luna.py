"""Subprocess and MCP inventory contracts for the Browser Eval bridge."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

RUNTIME = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(RUNTIME))
from app import tools_list
from browser_eval_local import ACTIONS, PROVIDER_NAMES, call_browser_review


class BrowserEvalSyncTests(unittest.TestCase):
    def test_all_native_actions_route_to_provider_in_a_real_subprocess(self):
        with tempfile.TemporaryDirectory() as folder:
            provider = Path(folder) / "fixture_provider.py"
            provider.write_text(
                "import json,sys\n"
                "request=json.load(sys.stdin)\n"
                "print(json.dumps({'ok':True,'data':request}))\n",
                encoding="utf-8")
            old = os.environ.copy()
            try:
                os.environ["YONCLAW_BROWSER_REVIEW_PROVIDER"] = str(provider)
                os.environ["YONCLAW_BROWSER_NODE"] = sys.executable
                for action in ACTIONS:
                    with self.subTest(action=action):
                        args = {key: "fixture" for key in ACTIONS[action][2]}
                        result = call_browser_review(action, args)
                        self.assertEqual(PROVIDER_NAMES.get(action, action), result["action"])
                        self.assertEqual(args, result["arguments"])
            finally:
                os.environ.clear()
                os.environ.update(old)

    def test_stdio_inventory_exposes_eval_actions_and_keeps_legacy_routes(self):
        names = {tool["name"] for tool in tools_list()}
        expected = {"task_eval_pending", "task_eval_packet", "task_evidence_query",
                    "task_eval_submit", "task_run_summary", "task_eval_session_context",
                    "task_eval_improve", "task_eval_apply", "task_eval_improvements",
                    "task_eval_history", "task_eval_observe"}
        self.assertTrue(expected <= names, expected - names)
        if ("task_review_history" in names):
            self.assertTrue({"task_review_history", "task_review_improve", "task_review_observe"} <= names)

    @unittest.skipUnless(os.environ.get("YONCLAW_BROWSER_REVIEW_PROVIDER"),
                         "cross-repository provider is configured by GitHub Actions")
    def test_actual_public_provider_reads_an_independent_empty_browser_store(self):
        with tempfile.TemporaryDirectory() as folder:
            env = os.environ.copy()
            env["BROWSER_AI_DATA_DIR"] = str(Path(folder) / "browser")
            env["YONCLAW_TASK_DB"] = str(Path(folder) / "tasks.sqlite")
            env["REVIEW_DB"] = str(Path(folder) / "review.sqlite3")
            provider_root = Path(env["YONCLAW_BROWSER_REVIEW_PROVIDER"]).resolve().parents[1]
            seed_script = Path(folder) / "seed_browser.js"
            seed_script.write_text(
                "const {Store}=require(process.argv[2]);\n"
                "const s=new Store(process.argv[3]);\n"
                "const runId='browser-sync-fixture';\n"
                "s.put('run',runId,{runId,goal:'sync contract',url:'https://example.test/',criteria:[],"
                "outcome:'unknown',sequence:1,feedback:{requestId:'fixture-finish-1',sequence:1,"
                "outcome:'unknown',note:'fixture handoff',verification:[]}});\n"
                "s.append({runId,kind:'incident',payload:{type:'run-feedback',requestId:'fixture-finish-1'}});\n"
                "s.close();\n", encoding="utf-8")
            seeded = subprocess.run(["node", str(seed_script), str(provider_root / "src" / "storage.js"),
                                     env["BROWSER_AI_DATA_DIR"]], env=env, text=True,
                                    capture_output=True, timeout=30)
            self.assertEqual(0, seeded.returncode, seeded.stderr)

            def toolkit_call(action, payload=None):
                return subprocess.run(
                    [sys.executable, "-X", "utf8", str(RUNTIME / "app.py"), "--db", env["YONCLAW_TASK_DB"],
                     "call", action], cwd=RUNTIME, env=env,
                    input=json.dumps(payload or {}), text=True, capture_output=True, timeout=40)

            result = toolkit_call("eval_pending")
            self.assertEqual(0, result.returncode, result.stderr)
            data = json.loads(result.stdout)["data"]
            self.assertEqual("browser-sync-fixture", data["runs"][0]["runId"])
            self.assertFalse(data["hasMore"])
            packet = toolkit_call("eval_packet", {"runId": "browser-sync-fixture"})
            self.assertEqual(0, packet.returncode, packet.stderr)
            review_key = json.loads(packet.stdout)["data"]["reviewKey"]
            submitted = toolkit_call("eval_submit", {
                "runId": "browser-sync-fixture", "requestId": "submit-fixture-1", "reviewKey": review_key,
                "reviewerModel": "CI fixture", "verdict": "insufficient_evidence", "criterionResults": [],
                "evidenceIds": [], "summary": {"result": "CI persistence fixture"}})
            self.assertEqual(0, submitted.returncode, submitted.stderr)
            review_id = json.loads(submitted.stdout)["data"]["reviewId"]

            # Create through one client and read through another against the same
            # independent stores; this exercises the real Browser receiver.
            proposal = {"reviewId": review_id, "requestId": "plan-fixture-1",
                        "kind": "script", "problemId": "sync-smoke", "change": "Persist a smoke-test plan.",
                        "criterion": {"id": "smoke", "path": "result", "equals": "ok"}}
            planned = toolkit_call("eval_improve", proposal)
            self.assertEqual(0, planned.returncode, planned.stderr)
            improvement_id = json.loads(planned.stdout)["data"]["improvementId"]
            listed = toolkit_call("eval_improvements", {"reviewId": review_id})
            self.assertEqual(0, listed.returncode, listed.stderr)
            self.assertIn(improvement_id, json.dumps(json.loads(listed.stdout)["data"]))
            receiver_readback = subprocess.run(
                ["node", env["YONCLAW_BROWSER_REVIEW_PROVIDER"]], cwd=provider_root, env=env,
                input=json.dumps({"action": "review_improvements", "arguments": {"reviewId": review_id}}),
                text=True, capture_output=True, timeout=40)
            self.assertEqual(0, receiver_readback.returncode, receiver_readback.stderr)
            self.assertIn(improvement_id, json.dumps(json.loads(receiver_readback.stdout)["data"]))

    @unittest.skipUnless(os.environ.get("YONCLAW_BROWSER_REVIEW_PROVIDER"),
                         "cross-repository provider is configured by GitHub Actions")
    def test_toolkit_reads_old_blocked_run_without_finish_from_actual_provider(self):
        with tempfile.TemporaryDirectory() as folder:
            env = os.environ.copy()
            browser_dir = Path(folder) / "browser"
            env["BROWSER_AI_DATA_DIR"] = str(browser_dir)
            env["YONCLAW_TASK_DB"] = str(Path(folder) / "tasks.sqlite")
            env["REVIEW_DB"] = str(Path(folder) / "review.sqlite3")
            provider_root = Path(env["YONCLAW_BROWSER_REVIEW_PROVIDER"]).resolve().parents[1]
            seed_script = Path(folder) / "seed_blocked_run.js"
            seed_script.write_text(
                "const path=require('node:path');\n"
                "const {Store}=require(process.argv[2]);\n"
                "const dataDir=process.argv[3], s=new Store(dataDir), runId='old-blocked-no-finish';\n"
                "const old=Date.now()-31*60*1000;\n"
                "s.put('run',runId,{runId,goal:'Recover an old blocked execution',url:'https://example.test/blocked',"
                "criteria:[],state:'needs_verification',outcome:'unknown',sequence:1,createdAt:old,updatedAt:old,"
                "spaceId:null,pageLabel:'p1',name:'browser-ai:old-blocked-no-finish',lastWriteSequence:0,"
                "cleanup:{state:'not_requested'}});\n"
                "s.put('execution','blocked-execution',{executionId:'blocked-execution',runId,requestId:'blocked-action',"
                "sequence:1,purpose:'execute',code:'return { uncertain: true };',args:null,state:'outcome_unknown',"
                "executionStopped:true,requestedAt:old,completedAt:old,directory:path.join(dataDir,'executions','blocked-execution'),"
                "result:{uncertain:true},error:{code:'OUTCOME_UNKNOWN',message:'Legacy blocked run.'}});\n"
                "s.append({runId,executionId:'blocked-execution',kind:'execution',payload:{phase:'result',"
                "state:'outcome_unknown',sequence:1,error:{code:'OUTCOME_UNKNOWN'}}});\n"
                "s.close();\n", encoding="utf-8")
            seeded = subprocess.run(["node", str(seed_script), str(provider_root / "src" / "storage.js"),
                                     str(browser_dir)], env=env, text=True, capture_output=True, timeout=30)
            self.assertEqual(0, seeded.returncode, seeded.stderr)

            def toolkit_call(action, payload=None):
                return subprocess.run(
                    [sys.executable, "-X", "utf8", str(RUNTIME / "app.py"), "--db", env["YONCLAW_TASK_DB"],
                     "call", action], cwd=RUNTIME, env=env,
                    input=json.dumps(payload or {}), text=True, capture_output=True, timeout=40)

            pending = toolkit_call("eval_pending")
            self.assertEqual(0, pending.returncode, pending.stderr)
            rows = json.loads(pending.stdout)["data"]["runs"]
            old_run = next(row for row in rows if row["runId"] == "old-blocked-no-finish")
            packet = toolkit_call("eval_packet", {"runId": old_run["runId"]})
            self.assertEqual(0, packet.returncode, packet.stderr)
            data = json.loads(packet.stdout)["data"]
            self.assertEqual(old_run["reviewKey"], data["reviewKey"])
            self.assertEqual("unknown", data["executionOutcome"])
            self.assertEqual("pending", data["reviewState"])
            self.assertTrue(any(round_['executionId'] == "blocked-execution" for round_ in data["rounds"]))


if __name__ == "__main__":
    unittest.main()
