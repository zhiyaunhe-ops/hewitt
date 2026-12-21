"""Read models distinguish real blockers from ordinary plan sequencing."""
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from hud_service import HudService
from runtime import Store


class HudProgressTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        p = Path(folder.name)
        binding = p / "binding.json"
        binding.write_text("{}", encoding="utf-8")
        self.store = Store(p / "ledger.sqlite3")
        self.hud = HudService(self.store, binding_path=binding, journal_db=p / "hud.sqlite3",
                              probe_processes=False, probe_tailscale=False)
        self.plan = self.store.create_task("10-step plan", "Isolated fixture")["id"]
        self.steps = []
        for i in range(1, 11):
            prev = self.steps[-1:]
            item = self.store.add_item(self.plan, f"P{i:02}", f"Step {i}", depends_on=prev)
            self.steps.append(item["id"])
        claim = self.store.claim(self.plan, "fixture")
        self.store.complete(claim["id"], claim["claim_token"],
                            {"summary": "Checked", "source": "fixture", "expected": 1, "observed": 1})

    def defer(self, task, checkpoint, *, blocked=True):
        c = self.store.claim(task, "fixture")
        self.store.defer(c["id"], c["claim_token"], checkpoint, "fixture", blocked=blocked, wait_for="signal")
        return c["id"]

    def plan_view(self, snap):
        return next(lane for lane in snap["task_lanes"] if lane["id"] == self.plan)

    def digest(self, task):
        return next(entry for entry in self.store.state()["tasks"] if entry["id"] == task)

    def parent(self, checkpoint):
        task = self.store.create_task("Delivery queue", "Aggregate")["id"]
        self.store.add_item(task, "aggregate", "Delivery")
        parent = self.defer(task, checkpoint)
        with self.store.tx() as con:
            con.execute("INSERT INTO dsh_item_plans VALUES (?,?)", (parent, self.plan))
        return parent

    def test_chain_ordinary_wait_is_not_a_blocker(self):
        snap = self.hud.snapshot()
        s, lane = snap["summary"], self.plan_view(snap)
        self.assertEqual((1, 10), (lane["done"], lane["total"]))
        self.assertEqual((1, 8, 0, 0), tuple(s[k] for k in
                         ("queued", "dependency_wait", "blocked_visible", "blocked_dependencies")))
        digest = self.digest(self.plan)
        self.assertEqual(["P02"], digest["ready"])
        self.assertEqual([f"P{i:02}" for i in range(3, 11)], digest["dependency_wait"])
        self.assertEqual([], digest["blocked"])
        # A missing dispatch route still needs attention on the ready step.
        self.assertEqual(["P02"], [r["key"] for r in snap["attention_inbox"]])
        self.assertIn("dispatch_route_missing", snap["attention_inbox"][0]["presentation"]["reason_codes"])

    def test_one_blocker_and_eight_impacted(self):
        self.defer(self.plan, {"error": "Await signed policy"})
        snap = self.hud.snapshot()
        s, lane = snap["summary"], self.plan_view(snap)
        self.assertEqual((1, 10), (lane["done"], lane["total"]))
        self.assertEqual((0, 0, 1, 8), tuple(s[k] for k in
                         ("queued", "dependency_wait", "blocked_visible", "blocked_dependencies")))
        digest = self.digest(self.plan)
        self.assertEqual(["P02"], digest["blocked"])
        self.assertEqual([f"P{i:02}" for i in range(3, 11)], digest["blocked_dependencies"])
        self.assertEqual(1, len(snap["attention_inbox"]))
        self.assertEqual(8, snap["attention_inbox"][0]["affected_pending"])

    def test_external_wait_does_not_create_a_blocker(self):
        self.defer(self.plan, {}, blocked=False)
        s = self.hud.snapshot()["summary"]
        self.assertEqual((1, 8, 0), (s["waiting"], s["dependency_wait"], s["blocked_visible"]))
        digest = self.digest(self.plan)
        self.assertEqual(["P02"], digest["waiting"])
        self.assertEqual([], digest["blocked"])

    def test_parent_only_remains_visible(self):
        parent = self.parent({"linked_execution": "same-task", "source_event": 10})
        snap = self.hud.snapshot()
        self.assertEqual(1, snap["summary"]["blocked_visible"])
        self.assertEqual(parent, snap["attention_inbox"][0]["item_id"])

    def test_explicit_mirror_collapses_inbox_not_raw_ledger(self):
        pointer = {"linked_execution": "same-task", "source_event": 10}
        child = self.defer(self.plan, pointer)
        parent = self.parent(pointer)
        snap = self.hud.snapshot()
        s = snap["summary"]
        self.assertEqual((2, 1, 1), (s["blocked"], s["blocked_visible"], s["blocked_mirrors"]))
        self.assertEqual((child, [parent]), (snap["attention_inbox"][0]["item_id"],
                                           snap["attention_inbox"][0]["mirrored_items"]))
        self.assertEqual((1, 10), (self.plan_view(snap)["done"], self.plan_view(snap)["total"]))

    def test_independent_linked_blockers_remain_visible(self):
        child = self.defer(self.plan, {"linked_execution": "same-task", "source_event": 10})
        parent = self.parent({"linked_execution": "same-task", "source_event": 11})
        snap = self.hud.snapshot()
        self.assertEqual(2, snap["summary"]["blocked_visible"])
        self.assertEqual({parent, child}, {e["item_id"] for e in snap["attention_inbox"]})

    def test_malformed_dependencies_and_checkpoint_do_not_break_snapshot(self):
        child = self.defer(self.plan, {})
        self.parent({"linked_execution": "task", "source_event": 11})
        with self.store.tx() as con:
            con.execute("UPDATE items SET checkpoint='{{' WHERE id=?", (child,))
            con.execute("UPDATE items SET deps='{{' WHERE id=?", (self.steps[-1],))
        snap = self.hud.snapshot()
        self.assertEqual(2, snap["summary"]["blocked_visible"])
        self.assertEqual(1, snap["summary"]["dependency_wait"])
        self.assertEqual(7, snap["summary"]["blocked_dependencies"])
