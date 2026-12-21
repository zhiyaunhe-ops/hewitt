import json
import sys
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "runtime"))
sys.path.insert(0, str(ROOT / "dsh"))

import bridge
import planning
import workspace_tool
from runtime import Store, TaskError
from work_handoff import read_receipt


class EvalHardeningTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = str(Path(self.tmp.name) / "ledger.sqlite3")
        self.store = Store(self.db)

    def tearDown(self):
        self.tmp.cleanup()

    def test_read_receipt_repairs_trailing_comma_and_diagnoses_malformed_json(self):
        trailing = (
            '📦 [ACP] Compressed m00001–m00069 → 1 block(s)\n'
            '{"format": "toolkit.return.v1", "assignment_id": "a1", '
            '"results": [{"key": "k1", "outcome": "observed", '
            '"evidence": {"source": "log#1", "summary": "ok", "expected": 1, "observed": 1, }, }], }'
        )
        parsed = read_receipt(trailing, "a1", ["k1"])
        self.assertEqual(parsed["assignment_id"], "a1")
        self.assertEqual(parsed["results"][0]["key"], "k1")

        malformed = (
            'I will summarize first.\n'
            '{"format": "toolkit.return.v1", "assignment_id": "a1", "results": [{"key": "k1" "outcome": "observed"}]}'
        )
        with self.assertRaises(ValueError) as ctx:
            read_receipt(malformed, "a1", ["k1"])
        self.assertIn("Malformed receipt JSON", str(ctx.exception))
        self.assertNotIn("line 1 column 1", str(ctx.exception))

        dsml = '📦 [ACP] Compressed...\n<｜DSML｜ invoke name="Ask</｜DSML｜ invoke> </｜DSML｜ calls>'
        with self.assertRaisesRegex(ValueError, "DSML"):
            read_receipt(dsml, "a1", ["k1"])

    def test_read_receipt_evidence_mismatch_explains_types(self):
        bad = json.dumps({
            "format": "toolkit.return.v1",
            "assignment_id": "a1",
            "results": [{
                "key": "k1",
                "outcome": "observed",
                "evidence": {"source": "s1", "summary": "sum", "expected": "ok", "observed": {"ok": False}},
            }],
        })
        receipt = read_receipt(bad, "a1", ["k1"])
        entry = receipt["results"][0]
        self.assertEqual("partial", entry["outcome"])
        self.assertEqual({"ok": False}, entry["reported_evidence"]["observed"])
        self.assertNotIn("evidence", entry)
        self.assertIn("expected[str] != observed[dict]", receipt["receipt_issues"][0]["error"])

    def test_planning_inherits_project_tag_and_reports_missing_fields(self):
        task = self.store.create_task("Queue", "Goal", project_tag="SAMPLE-Private")
        item = self.store.add_item(task["id"], "deliv-1", "Delivery 1", payload={"criteria": "Done"})
        scope = {"queue": task["id"]}

        with self.assertRaises(ValueError) as ctx:
            planning.action(self.store, scope, "plan", {
                "item_id": item["id"],
                "operation": "set",
                "expected_revision": 0,
                "steps": [{"key": "s1", "title": "Step 1"}],
            })
        self.assertIn("Missing required field 'change_id'", str(ctx.exception))

        res = planning.action(self.store, scope, "plan", {
            "item_id": item["id"],
            "operation": "set",
            "change_id": "c1",
            "expected_revision": 0,
            "steps": [{"key": "s1", "title": "Step 1"}],
        })
        plan_task = self.store.get_task(res["task_id"])
        self.assertIsNone(plan_task["project_tag"])

        with self.assertRaises(ValueError) as ctx2:
            planning.action(self.store, scope, "step", {
                "item_id": item["id"],
                "operation": "claim",
                "key": "s1",
            })
        self.assertIn("Missing required field 'worker'", str(ctx2.exception))

    def test_workspace_tool_unpack_includes_actionable_hints(self):
        with self.assertRaises(ValueError) as ctx:
            workspace_tool.unpack({})
        self.assertIn("workspace", str(ctx.exception))
        with self.assertRaises(ValueError) as ctx2:
            workspace_tool.unpack({"workspace": "D:\\work", "operation": "status"})
        self.assertIn("allowed_operations=", str(ctx2.exception))
        self.assertIn("got=['operation']", str(ctx2.exception))
        with self.assertRaises(ValueError) as ctx3:
            workspace_tool.unpack({"workspace": "D:\\work", "plan": {"item_id": "x", "operation": "show", "workspace": "D:\\work"}})
        self.assertIn("unexpected=['workspace']", str(ctx3.exception))
        self.assertIn("allowed=", str(ctx3.exception))

    def test_row_task_lookup_hints_when_given_item_id(self):
        task = self.store.create_task("T", "G", project_tag="SAMPLE")
        item = self.store.add_item(task["id"], "p1", "Parent")
        with self.assertRaises(TaskError) as ctx:
            self.store.get_task(item["id"])
        self.assertIn("item_id", str(ctx.exception))
        self.assertIn(task["id"], str(ctx.exception))

    def test_stale_connection_emits_recovery_diagnostic_without_killing_unknown_work(self):
        task = self.store.create_task("Q", "G", project_tag="SAMPLE-Private")
        self.store.add_item(task["id"], "k-stall", "Stall test", payload={
            "brief": "Run check", "criteria": "Done", "stale_connection_limit": 3,
        })
        claimed = self.store.claim(task["id"], "DSH / YonCode", 300, item_key="k-stall")

        killed = []

        class FakeProc:
            def poll(self):
                return 1 if killed else None

            def kill(self):
                killed.append(True)

        class FakeSession:
            id = "sess-stall-1"
            agent = SimpleNamespace(timeout=900, process=FakeProc())

            def turn(self, prompt, on_update=None):
                for _ in range(3):
                    on_update({"sessionUpdate": "error", "message": "stale_connection retry"})
                raise RuntimeError("YonCode exited awaiting session/prompt: 1")

        @contextmanager
        def fake_open(*args, **kwargs):
            yield FakeSession()

        cfg = {"db": self.db, "queue": task["id"], "workspace": self.tmp.name}
        fake_mod = SimpleNamespace(open_workspace=fake_open)
        with patch.dict(sys.modules, {"yoncode": fake_mod}):
            bridge.run_item(self.store, cfg, claimed)

        self.assertFalse(killed, "A diagnostic is not proof that a business tool has stopped")
        updated = self.store.get_task(task["id"])["items"][0]
        self.assertEqual(updated["state"], "needs_verification")
        self.assertIn("runtime_stalled", updated["checkpoint"])
        self.assertIn("stale_connection_loop", updated["checkpoint"]["runtime_stalled"]["reason"])

    def test_validate_evidence_reports_differing_keys_and_types(self):
        with self.assertRaises(TaskError) as ctx1:
            Store.validate_evidence({
                "source": "log", "summary": "diff dict",
                "expected": {"a": 1, "b": True},
                "observed": {"a": 1, "b": False},
            })
        self.assertIn("Evidence must contain matching typed expected and observed values", str(ctx1.exception))
        self.assertIn("differing keys=['b']", str(ctx1.exception))

        with self.assertRaises(TaskError) as ctx2:
            Store.validate_evidence({
                "source": "log", "summary": "diff type",
                "expected": True,
                "observed": "true",
            })
        self.assertIn("expected[bool] != observed[str]", str(ctx2.exception))

        with self.assertRaises(TaskError) as ctx3:
            Store.validate_evidence({"source": "log", "summary": "missing", "expected": 1})
        self.assertIn("missing ['observed']", str(ctx3.exception))

    def test_planning_linked_identifies_plan_step_parent_and_project_hint(self):
        t_priv = self.store.create_task("Priv", "G", project_tag="SAMPLE-Private")
        t_pub = self.store.create_task("Pub", "G", project_tag="SAMPLE")
        parent = self.store.add_item(t_priv["id"], "k-parent", "Parent delivery")
        scope_priv = {"queue": t_priv["id"], "project_tag": "SAMPLE-Private"}
        scope_pub = {"queue": t_pub["id"], "project_tag": "SAMPLE"}

        with self.assertRaises(ValueError) as ctx_proj:
            planning.linked(self.store, scope_pub, parent["id"])
        self.assertIn("pass project_tag='SAMPLE-Private'", str(ctx_proj.exception))

        planning.action(self.store, scope_priv, "plan", {
            "item_id": parent["id"],
            "operation": "set",
            "change_id": "chg-1",
            "expected_revision": 0,
            "steps": [{"key": "step-1", "title": "Check form"}],
        })
        plan_id = planning.linked(self.store, scope_priv, parent["id"])
        step_item = self.store.get_task(plan_id)["items"][0]
        with self.assertRaises(ValueError) as ctx_step:
            planning.linked(self.store, scope_priv, step_item["id"])
        msg = str(ctx_step.exception)
        self.assertIn("plan step key=", msg)
        self.assertIn("step-1", msg)
        self.assertIn(parent["id"], msg)
        self.assertIn("k-parent", msg)
        self.assertIn("SAMPLE-Private", msg)

    def test_empty_or_prose_reply_and_missing_result_key_give_actionable_errors(self):
        with self.assertRaises(ValueError) as ctx_empty:
            read_receipt("   \n  ", "assign-1", ["k1"])
        self.assertIn("empty reply", str(ctx_empty.exception).lower())

        with self.assertRaises(ValueError) as ctx_prose:
            read_receipt("Done checking the form.", "assign-1", ["k1"])
        self.assertIn("no toolkit.return.v1", str(ctx_prose.exception).lower())

        bad_key_receipt = json.dumps({
            "format": "toolkit.return.v1",
            "assignment_id": "assign-1",
            "results": [{"key": "", "outcome": "observed", "evidence": {"source": "s", "summary": "m", "expected": 1, "observed": 1}}],
        })
        with self.assertRaises(ValueError) as ctx_key:
            read_receipt(bad_key_receipt, "assign-1", ["k1"])
        self.assertIn("expected one of ['k1']", str(ctx_key.exception))

    def test_unknown_assignment_key_hints_item_id_and_cross_project(self):
        t_pub = self.store.create_task("Pub", "G", project_tag="SAMPLE")
        t_priv = self.store.create_task("Priv", "G", project_tag="SAMPLE-Private")
        pub_item = self.store.add_item(t_pub["id"], "k-pub", "Pub item")
        self.store.add_item(t_priv["id"], "k-priv", "Priv item")
        cfg_path = Path(self.tmp.name) / "cfg.json"
        cfg_path.write_text(json.dumps({
            "db": self.db,
            "workspace": self.tmp.name,
            "project_tag": "SAMPLE",
            "queue": t_pub["id"],
            "workspaces": {
                self.tmp.name: {
                    "projects": {
                        "SAMPLE": {"queue": t_pub["id"]},
                        "SAMPLE-Private": {"queue": t_priv["id"]},
                    }
                }
            },
        }), encoding="utf-8")
        with self.assertRaises(ValueError) as ctx_uuid:
            bridge.call(str(cfg_path), "status", {"key": pub_item["id"], "workspace": self.tmp.name, "project_tag": "SAMPLE"})
        self.assertIn("this is an item_id; pass key='k-pub'", str(ctx_uuid.exception))

        with self.assertRaises(ValueError) as ctx_cross:
            bridge.call(str(cfg_path), "status", {"key": "k-priv", "workspace": self.tmp.name, "project_tag": "SAMPLE"})
        self.assertIn("found in project_tag='SAMPLE-Private'; pass project_tag='SAMPLE-Private'", str(ctx_cross.exception))


if __name__ == "__main__":
    unittest.main()
