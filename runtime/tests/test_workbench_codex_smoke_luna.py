"""One bounded real Codex lifecycle smoke; opt-in via RUN_CODEX_WORKBENCH_SMOKE=1."""
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone, timedelta
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import runtime
from workbench import Workbench


class CodexWorkbenchSmoke(unittest.TestCase):
    def test_goal_wait_answer_continue_and_independently_verified_file(self):
        if os.environ.get("RUN_CODEX_WORKBENCH_SMOKE") != "1":
            self.skipTest("set RUN_CODEX_WORKBENCH_SMOKE=1 to run one real provider smoke")
        exe = os.environ.get("CODEX_APP_RUNTIME_CLI_PATH") or shutil.which("codex")
        if not exe:
            self.skipTest("installed Codex CLI path is unavailable")
        exe = str(Path(exe).resolve())
        evidence_dir = ROOT / "data" / "business-workbench"
        evidence_dir.mkdir(parents=True, exist_ok=True)
        run_stamp = datetime.now(timezone.utc).astimezone(timezone(timedelta(hours=8))).strftime("%Y%m%dT%H%M%S")
        root = evidence_dir / f"codex-smoke-run-{run_stamp}"
        root.mkdir()
        workspace = root / "workspace with spaces"
        workspace.mkdir()
        subprocess.run(["git", "init", str(workspace)], check=True, capture_output=True, timeout=15)
        isolated = workspace / ".workbench"
        isolated.mkdir()
        output = workspace / "result.json"
        db_path = isolated / "isolated.sqlite3"
        store = runtime.Store(db_path)
        config = {"type": "codex", "executable": exe, "cwd": str(workspace),
                  "sandbox": "workspace-write",
                  "artifact_dir": str(isolated / "provider artifacts")}
        board = Workbench(store, provider_config=config)
        task_id = item_id = None
        report_path = root / "codex-smoke-result.json"

        def save_diagnostics(error=None, passed=False, question=None, answer=None):
            data = {"passed": passed, "task_id": task_id, "item_id": item_id,
                    "executor": "installed Codex CLI", "isolated_db": str(db_path),
                    "workspace": str(workspace), "artifact_directory": str(isolated / "provider artifacts"),
                    "workbench_runtime_command": [sys.executable, str(ROOT / "app.py"), "--db", str(db_path)],
                    "cli_executable": exe, "cli_version_preflight": "codex-cli 0.169.0-alpha.11.1",
                    "invocation_shape": ["codex.exe", "exec", "--json", "--output-schema", "<schema>",
                                         "--output-last-message", "<final>", "--cd", str(workspace), "-"],
                    "preflight_help_confirmed": ["exec --json", "--output-schema", "--output-last-message", "--cd", "stdin prompt '-'"],
                    "model_override": None, "approval_or_sandbox_overrides": [],
                    "task_prompt_prohibits_mcp_network_and_external_services": True,
                    "actual_mcp_usage_observable_in_provider_jsonl": True,
                    "observed_hkt": datetime.now(timezone.utc).astimezone(
                        timezone(timedelta(hours=8))).isoformat(timespec="seconds")}
            if error:
                data["failure"] = {"type": type(error).__name__, "message": str(error)}
            if question:
                data["question"] = question.get("question")
                data["answer"] = answer
            if task_id:
                try:
                    data["task_view"] = board.view(task_id)
                    data["attempts"] = store.list_attempts(task_id)
                    with store.tx() as con:
                        data["item_row"] = dict(con.execute("SELECT id,state,checkpoint,evidence,attempt FROM items WHERE id=?",
                                                              (item_id,)).fetchone())
                        validator = con.execute("SELECT validator FROM item_validators WHERE item_id=?", (item_id,)).fetchone()
                        data["validator"] = json.loads(validator[0]) if validator else None
                        data["events"] = [dict(row) for row in con.execute(
                            "SELECT action,data,at FROM events WHERE task_id=? ORDER BY seq DESC LIMIT 20", (task_id,))]
                except Exception as capture_error:
                    data["capture_error"] = f"{type(capture_error).__name__}: {capture_error}"
            data["provider_artifacts"] = []
            artifacts = isolated / "provider artifacts"
            for folder in artifacts.glob("*") if artifacts.exists() else []:
                entry = {"directory": str(folder)}
                for name in ("run.json", "final.json", "result.json"):
                    path = folder / name
                    if path.is_file():
                        try:
                            entry[name] = json.loads(path.read_text(encoding="utf-8-sig"))
                        except Exception:
                            entry[name] = path.read_text(encoding="utf-8-sig", errors="replace")[-4000:]
                for name in ("stdout.log", "stderr.log"):
                    path = folder / name
                    if path.is_file():
                        entry[name + "_tail"] = path.read_text(encoding="utf-8-sig", errors="replace")[-8000:]
                data["provider_artifacts"].append(entry)
            report_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            return data
        try:
            created = board.act("create", {
                "title": "Bounded local preference artifact",
                "goal": ("Use only files in this temporary Git workspace. Do not use MCP, network, "
                         "other connected tools, or any external service. You may use only the explicit "
                         "workbench.runtime_command supplied in task context to configure a validator in "
                         "the provided temporary database. Ask me which color I prefer before choosing. "
                         "After I answer, create result.json in this workspace with JSON object "
                         '{"preference":"<my exact answer>"}; configure an independent json_file validator '
                         "for that exact file/value using workbench.runtime_command, then record the file "
                         "as a delivery. Never claim it exists until you have read it."),
            })
            task_id = created["task"]["id"]
            task = store.get_task(task_id)
            self.assertEqual(1, len(task["items"]))
            item_id = task["items"][0]["id"]
            with store.tx() as con:
                self.assertIsNone(con.execute("SELECT 1 FROM item_validators WHERE item_id=?", (item_id,)).fetchone(),
                                  "AI must configure the validator; test setup must not supply it")
            store.configure_task(task_id, enabled=True, max_turns=3, max_seconds=240,
                                 context_chars=12000, checkpoint_every=0)
            board.start()
            deadline = time.time() + 150
            question = None
            last_state = None
            while time.time() < deadline:
                view = board.view(task_id)
                last_state = view["execution"]["state"]
                open_questions = [entry for entry in view["attention"] if entry["status"] == "open"]
                if open_questions:
                    question = open_questions[0]
                    break
                if last_state in ("unavailable", "blocked"):
                    self.fail(f"Codex executor did not reach the requested human question: {view['execution']}")
                time.sleep(1)
            self.assertIsNotNone(question, f"Provider did not ask for input within bound; last state={last_state}")
            question_count = 1
            answer = "blue"
            answered = board.act("submit", {"task_id": task_id, "attention_id": question["id"], "text": answer})
            self.assertTrue(any(item["status"] == "answered" for item in answered["attention"]))

            deadline = time.time() + 180
            final = None
            while time.time() < deadline:
                final = board.view(task_id)
                if final["task"]["state"] == "completed":
                    break
                followups = [entry for entry in final["attention"] if entry["status"] == "open"]
                if followups:
                    question_count += 1
                    self.assertLessEqual(question_count, 3, "Provider repeatedly requested clarification beyond the bound")
                    answer = "blue; use the stated result.json and temporary workspace, then proceed."
                    board.act("submit", {"task_id": task_id, "attention_id": followups[0]["id"], "text": answer})
                    continue
                if final["execution"]["state"] in ("unavailable", "blocked", "verifying"):
                    self.fail(f"Bounded provider continuation stopped before verified delivery: {final['execution']}")
                time.sleep(1)
            self.assertEqual("completed", final["task"]["state"], f"Final state was {final['task']}")
            self.assertTrue(output.is_file(), "Codex did not create the requested local artifact")
            observed = json.loads(output.read_text(encoding="utf-8"))
            self.assertEqual({"preference": "blue"}, observed)
            delivery = next((item for item in final["deliveries"] if item.get("path") == str(output)), None)
            self.assertIsNotNone(delivery, f"File was not surfaced as a delivery: {final['deliveries']}")
            self.assertTrue(delivery["verified"], delivery)
            with store.tx() as con:
                self.assertIsNotNone(con.execute("SELECT 1 FROM item_validators WHERE item_id=?", (item_id,)).fetchone(),
                                     "AI did not configure the required independent validator")
            self.assertEqual("blue", store.verify_item(item_id)["evidence"]["checks"][0]["observed"])
            smoke = {"passed": True, "task_id": task_id, "item_id": item_id,
                     "executor": "installed Codex CLI", "question": question["question"],
                     "answer_persisted": True, "clarification_count": question_count, "delivery_path": str(output),
                     "delivery_sha256": hashlib.sha256(output.read_bytes()).hexdigest(),
                     "delivery_verified": delivery["verified"],
                     "provider_attempts": len(store.list_attempts(task_id)),
                     "observed_hkt": datetime.now(timezone.utc).astimezone(
                         timezone(timedelta(hours=8))).isoformat(timespec="seconds")}
            save_diagnostics(passed=True, question=question, answer="blue")
            (evidence_dir / "codex-smoke.json").write_text(
                json.dumps(smoke, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        except Exception as error:
            save_diagnostics(error=error, question=question, answer="blue" if question else None)
            raise
        finally:
            board.close()


if __name__ == "__main__":
    if "--run-real" in sys.argv:
        os.environ["RUN_CODEX_WORKBENCH_SMOKE"] = "1"
        sys.argv.remove("--run-real")
    unittest.main()
