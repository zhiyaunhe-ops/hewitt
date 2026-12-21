"""Exercise legacy cutover and the DSH scanner on real isolated SQLite stores."""
import json
from pathlib import Path
import sys
import tempfile
from threading import Lock
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

DSH = str(Path(__file__).resolve().parents[2] / "dsh")
if DSH not in sys.path:
    sys.path.append(DSH)

from runtime import Store
from supervisor_flow import ACTION, originals
from original_flow import Flow
import bridge
import provider_capacity


class LegacyCutoverSafety(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.store = Store(Path(temp.name) / "store.sqlite3")
        self.task = self.store.create_task("Cutover regression", "Synthetic isolated originals")["id"]

    def test_manual_unknown_is_not_reported_as_prelaunch_or_requeued(self):
        orig = self.store.add_item(self.task, "old-write", "Original")
        claim = self.store.claim(self.task, "manual-worker")
        self.store.checkpoint(orig["id"], claim["claim_token"],
                              {"generation": 1, "request_id": "legacy-write", "side_effect": "unknown"})
        self.store.abandon(orig["id"], claim["claim_token"], "Effect not confirmed")
        dry = self.store.cutover_legacy_states(dry_run=True)
        self.assertNotIn(orig["id"], [f["id"] for f in dry["audit_before"]["findings"]
                                     if f["class"] == "C3_prelaunch_uninvoked_verification"])
        applied = self.store.cutover_legacy_states()
        self.assertNotIn(orig["id"], applied["applied"]["requeued_uninvoked"])
        self.assertIsNone(self.store.claim(self.task, "another-worker"))
        item = self.store.get_task(self.task)["items"][0]
        self.assertEqual(("needs_verification", 1, "legacy-write"),
                         (item["state"], item["attempt"], item["checkpoint"]["request_id"]))

    def test_positive_prelaunch_requeues_once_but_old_unknown_does_not(self):
        proven = self.store.add_item(self.task, "uninvoked", "Proven prelaunch")
        raw = self.store.add_item(self.task, "unbound", "Unbound alone is insufficient")
        for item in (proven, raw):
            claim = self.store.claim(self.task, "DSH / YonCode", item_key=item["key"])
            with self.store.tx() as con:
                if item == proven:
                    provider_capacity.mark_managed_prelaunch(con, claim, "normal")
                # Simulate a timeout before writing the normal attempt record.
                con.execute("UPDATE items SET lease_until=0 WHERE id=?", (item["id"],))
        first = self.store.cutover_legacy_states()
        self.assertEqual([proven["id"]], first["applied"]["requeued_uninvoked"])
        states = {i["key"]: i["state"] for i in self.store.get_task(self.task)["items"]}
        self.assertEqual({"uninvoked": "pending", "unbound": "needs_verification"}, states)
        self.assertEqual([], self.store.cutover_legacy_states()["applied"]["requeued_uninvoked"])

    def test_managed_recovery_does_not_erase_effect_unknown_in_earlier_generation(self):
        orig = self.store.add_item(self.task, "prior-effect", "Earlier side effect")
        claim = self.store.claim(self.task, "legacy-manual")
        self.store.checkpoint(orig["id"], claim["claim_token"],
                              {"generation": 1, "request_id": "older-unknown"})
        self.store.abandon(orig["id"], claim["claim_token"], "Original effect unknown")
        # Model the persisted launch boundary of a later, interrupted recovery.
        with self.store.tx() as con:
            con.execute("UPDATE items SET state='pending' WHERE id=?", (orig["id"],))
        resumed = self.store.claim(self.task, "DSH / YonCode")
        with self.store.tx() as con:
            provider_capacity.mark_managed_prelaunch(con, resumed, "recovery")
            con.execute("UPDATE items SET lease_until=0 WHERE id=?", (orig["id"],))
        result = self.store.cutover_legacy_states()
        self.assertEqual([], result["applied"]["requeued_uninvoked"])
        self.assertIsNone(self.store.claim(self.task, "another-worker"))
        item = self.store.get_task(self.task)["items"][0]
        self.assertEqual(("needs_verification", 2, "older-unknown"),
                         (item["state"], item["attempt"], item["checkpoint"]["request_id"]))


class OriginalFlowRegression(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.store = Store(self.root / "store.sqlite3")
        self.task = self.store.create_task("Original Flow", "Synthetic isolated originals")["id"]
        self.store.task_classify(self.task, project_tag="SAMPLE-Private")
        with self.store.tx() as con:
            limit = con.execute("SELECT max_active FROM provider_limits WHERE provider='yoncode'").fetchone()[0]
            provider_capacity.set_policy(con, "memory", limit)
        binding = self.root / "binding.json"
        workspace = str(self.root)
        binding.write_text(json.dumps(dict(
            yoncode_idle_tool_batch=True, yoncode_screen=True, workspace=workspace, launcher=workspace,
            python=sys.executable, queue=self.task, db=str(self.store.db),
            sample_return_wake=dict(target_id="workspace:" + workspace, cursor=str(self.root / "cursor")),
            resident_terminal_recovery=True, resident_dispatch_lanes=["ordinary"],
            idle_review_queues=[self.task], supervisor_execution=dict(harness="yoncode", model="fixture"),
        )), encoding="utf-8")
        self.cfg, self.store = bridge.load(binding, resident_entry=True)
        bridge.worker_scope(self.store, self.cfg, self.task)
        self.gate = SimpleNamespace(paused=False, retry=0, clock=lambda: 0, blocked=Mock(return_value=False))
        pool = SimpleNamespace(store=self.store, binding=binding, launcher=self.cfg["launcher"],
                               workspace=workspace, gate=self.gate)
        self.background = SimpleNamespace(journal=SimpleNamespace(bound_supervision_coverage=lambda _: {}),
                                          lock=Lock(), jobs={}, busy=Mock(return_value=False))
        self.flow = Flow(pool, self.background)
        self.flow.reconciled = True
        self.flow.idle_batch = Mock()
        self.flow.idle_batch.start.return_value = True
        self.flow.start_probe = Mock(return_value=True)

    def add(self, key, *, needs_review=False, deps=()):
        item = self.store.add_item(self.task, key, key, depends_on=list(deps))
        if needs_review:
            # The graph stores deps at row level. Seed a post-execution snapshot
            # without claiming a consumer while its original producer is pending.
            with self.store.tx() as con:
                con.execute("UPDATE items SET state='needs_verification', attempt=1 WHERE id=?",
                            (item["id"],))
        return item["id"]

    def record_order(self, ident, **order):
        with self.store.tx() as con:
            rows = {row["id"]: row for row in originals(con, self.cfg)}
            self.store.event(con, self.task, ident, ACTION, dict(basis=rows[ident]["basis"], **order))
            return con.execute("SELECT last_insert_rowid()").fetchone()[0]

    def order(self, ident):
        with self.store.read_snapshot() as con:
            return next(row["order"] for row in originals(con, self.cfg) if row["id"] == ident)

    def scan(self):
        with patch("provider_capacity.can_reserve", return_value=True):
            self.flow.scan(self.cfg)

    def test_diamond_is_a_valid_wait(self):
        a, leaf = self.add("consumer", needs_review=True), self.add("leaf", needs_review=True)
        left = self.add("left", needs_review=True, deps=[leaf])
        right = self.add("right", needs_review=True, deps=[leaf])
        producer = self.add("producer", needs_review=True, deps=[left, right])
        dep = dict(kind="product", item_id=producer, generation=1)
        seq = self.record_order(a, phase="wait", route="wait", dependency=dep, next="producer pending")
        self.scan()
        self.assertEqual(seq, self.order(a)["seq"])
        self.assertEqual(dep, self.order(a)["dependency"])

    def test_real_cross_plane_cycle_wakes_the_original_for_verification(self):
        a = self.add("consumer", needs_review=True)
        b = self.add("producer", needs_review=True)
        c = self.add("followup", needs_review=True, deps=[a])
        with self.store.tx() as con:
            con.execute("INSERT INTO item_waits(item_id,wait_for,note) VALUES(?,?,?)",
                        (b, "yoncode-followup:" + c, "fixture wait"))
        dep = dict(kind="product", item_id=b, generation=1)
        seq = self.record_order(a, phase="wait", route="wait", dependency=dep, next="cycle placeholder")
        self.scan()
        self.assertEqual(("queued", "verify", seq),
                         tuple(self.order(a)[f] for f in ("phase", "route", "woke")))
        self.assertTrue(any(call.args[1]["id"] == a for call in self.flow.start_probe.call_args_list))

    def test_legacy_queued_readback_cannot_consume_unattempted_pending(self):
        item = self.add("ordinary")
        self.record_order(item, phase="queued", route="verify", next="old readback")
        self.scan()
        self.flow.start_probe.assert_not_called()
        self.flow.idle_batch.start.assert_called_once()
        self.assertEqual(item, self.store.claim(self.task, "ordinary")["id"])

    def test_pending_retry_does_not_lose_its_same_basis_order(self):
        item = self.add("pending-retry", needs_review=True)
        with self.store.tx() as con:
            con.execute("UPDATE items SET state='pending' WHERE id=?", (item,))
        seq = self.record_order(item, phase="queued", route="verify", next="retry readback")
        self.scan()
        self.assertEqual(seq, self.order(item)["seq"])
        self.flow.start_probe.assert_called_once()
        self.flow.idle_batch.start.assert_not_called()

    def test_denied_ready_order_does_not_starve_independent_idle_batch(self):
        item = self.add("valid-readback", needs_review=True)
        self.record_order(item, phase="queued", route="verify", next="matching same-generation readback")
        self.flow.start_probe.return_value = False
        self.scan()
        self.flow.start_probe.assert_called_once()
        self.flow.idle_batch.start.assert_called_once()
        self.assertEqual("verify", self.order(item)["route"])

    def test_late_external_owner_protects_its_original_but_not_the_whole_batch(self):
        item = self.add("held-readback", needs_review=True)
        self.record_order(item, phase="queued", route="verify", next="late external owner")
        self.background.busy.return_value = True
        self.scan()
        self.flow.start_probe.assert_not_called()
        self.flow.idle_batch.start.assert_called_once()
        self.assertIn(item, self.flow.idle_batch.start.call_args.args[3])

    def test_successful_ready_order_keeps_priority(self):
        item = self.add("valid-readback", needs_review=True)
        self.record_order(item, phase="queued", route="verify", next="matching same-generation readback")
        self.scan()
        self.flow.start_probe.assert_called_once()
        self.flow.idle_batch.start.assert_not_called()


if __name__ == "__main__":
    unittest.main()
