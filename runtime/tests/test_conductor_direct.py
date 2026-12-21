"""Isolated Windows process and ledger tests, not model/provider acceptance."""
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest

from conductor_direct import _binding, active_direct, claim_direct
from routing import register_worker_scope
from runtime import Store
from supervisor_dispatch import Coordinator
from work_handoff import claim_work


class ConductorDirectTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="conductor direct ")
        self.addCleanup(self.temp.cleanup)
        self.workspace = Path(self.temp.name).resolve()
        self.store = Store(self.workspace / "ledger.sqlite")
        self.task = self.store.create_task("Authorized fixture", "Save and verify output")["id"]
        self.script = self.workspace / "direct.py"
        self.script.write_text(
            "import json,sys\nfrom pathlib import Path\nctx=json.load(sys.stdin)\n"
            "assert 'claim_token' not in ctx['item']\n"
            "Path(ctx['item']['payload']['fixture']).write_text('{\"ok\":true}')\n"
            "print(json.dumps({'decision':'done','note':'stored','evidence':"
            "{'source':'fixture','summary':'file written','expected':True,'observed':True}}))\n", encoding="utf8")
        self.cfg = {"queue": self.task, "workspace": str(self.workspace), "db": self.store.db,
                    "launcher": "fixture", "python": sys.executable}
        binding = self.workspace / "binding.json"
        binding.write_text(json.dumps(self.cfg), encoding="utf8")
        self.cfg["_binding_file"] = str(binding)
        register_worker_scope(self.store, self.cfg)

    def claim(self, targets, provider, maximum, lease):
        routes = {task: {"workspace":str(self.workspace),"project_tag":None,"item_ids":ids}
                  for task, ids in targets.items()}
        return claim_direct(self.store,targets,provider,maximum,lease,configured_routes=routes,
                            provider_workspace=self.workspace)

    def item(self, key, resource=None):
        artifact = self.workspace / (key + ".json")
        ident = self.store.add_item(self.task,key,key,payload={"browser_required":False, "fixture":str(artifact)})["id"]
        self.store.set_resources(ident,[resource or "field:fixture:" + key])
        self.store.set_validator(ident, {"type":"json_file","path":str(artifact),"json_path":"ok","expected":True})
        return ident

    def test_single_owner_tick_starts_three_originals_after_natural_returns(self):
        ids = [self.item(key) for key in ("first", "second", "third")]
        provider = {"type":"command","name":"test-subprocess","cwd":str(self.workspace),
                    "command":[sys.executable,str(self.script)],"artifact_dir":str(self.workspace / "artifacts")}
        options = {"enabled":True,"task_ids":[self.task],"max_parallel":1, "provider_config":provider,
                   "direct_provider_config":provider,"direct_items":{self.task:ids},
                   "routes":{self.task:{"workspace":str(self.workspace),"project_tag":None,"item_ids":ids}}}
        wake = threading.Event()
        Path(self.cfg["_binding_file"]).write_text(json.dumps({**self.cfg, "supervisor":options}), encoding="utf8")
        coordinator = Coordinator({**self.cfg,"supervisor":options},self.store,on_ready=wake.set)
        self.addCleanup(lambda: coordinator.close(timeout=10,cancel=True))
        for expected in ids:
            wake.clear()
            self.assertTrue(coordinator.tick(),coordinator.status())
            thread, _ = coordinator._direct_turns[expected]
            self.assertTrue(wake.wait(10))
            thread.join(10)
            self.assertFalse(thread.is_alive())
            self.assertEqual("completed",next(i["state"] for i in self.store.get_task(self.task)["items"] if i["id"]==expected))
        coordinator.tick()
        with self.store.tx() as con:
            self.assertFalse(active_direct(self.store,con))
            rows = con.execute("SELECT * FROM conductor_direct_runs ORDER BY rowid").fetchall()
        artifacts = [json.loads((Path(r["artifact_dir"]) / "run.json").read_text()) for r in rows]
        self.assertEqual(ids,[r["item_id"] for r in rows])
        self.assertEqual(3,len({a["request_id"] for a in artifacts}))
        self.assertTrue(all(a["process_id"] > 0 and a["returncode"] == 0 for a in artifacts))
        print("Conductor isolated refill process evidence:", json.dumps([
            {"item": r["item_id"], "generation": r["generation"], "request": a["request_id"],
             "pid": a["process_id"], "sid": a.get("provider_session_id"), "returncode": a["returncode"]}
            for r,a in zip(rows,artifacts)]))

    def test_five_shared_seats_and_unknown_held_without_blocking_ordinary(self):
        ids = [self.item("direct"+str(i)) for i in range(6)]
        ordinary = self.item("ordinary")
        item_map = {self.task:ids}
        first = self.claim(item_map,"fixture",5,60)
        _binding(self.store,first,"unknown-request")
        self.store.abandon(first["id"],first["claim_token"],"fixture effect uncertain")
        rest = [self.claim(item_map,"fixture",5,60) for _ in range(4)]
        self.assertTrue(all(rest))
        self.assertIsNone(self.claim(item_map,"fixture",5,60))
        self.store.scan_supervision([self.task])
        self.assertIsNone(self.store.claim_supervision("no-overlap",[self.task],max_parallel=5))
        self.assertEqual(ordinary,claim_work(self.store,self.cfg,exclude_items=ids)["id"])

    def test_same_object_distinct_original_starts_despite_unknown_exact_run(self):
        a = self.item("a", "field:fixture:same")
        b = self.item("b", "field:fixture:same")
        first = self.claim({self.task:[a,b]},"fixture",5,60)
        self.assertEqual(a,first["id"])
        _binding(self.store,first,"unknown-first")
        self.store.abandon(a,first["claim_token"],"first operation requires review")
        self.assertIsNone(self.claim({self.task:[a]},"fixture",5,60))
        self.assertEqual(b, self.claim({self.task:[b]},"fixture",5,60)["id"])
        self.assertEqual("needs_verification",next(i["state"] for i in self.store.get_task(self.task)["items"] if i["id"]==a))
        with self.store.read_snapshot() as con:
            self.assertEqual((1, 0), tuple(con.execute(
                "SELECT invoked, terminal FROM conductor_direct_runs WHERE item_id=?", (a,)).fetchone()))

    def test_paused_original_and_ordinary_limit_fail_closed(self):
        ident = self.item("paused")
        target = {self.task:[ident]}
        self.store.set_pause(self.task, True)
        self.assertIsNone(self.claim(target,"fixture",5,60))
        self.store.set_pause(self.task, False)
        from provider_capacity import set_limit
        with self.store.tx() as con:
            set_limit(con, 15)
        self.assertIsNone(self.claim(target,"fixture",5,60))
        self.assertEqual("pending",self.store.get_task(self.task)["items"][0]["state"])

    def test_memory_mode_both_pools_follow_live_memory(self):
        from unittest.mock import patch
        from provider_capacity import set_policy
        with self.store.tx() as con:
            set_policy(con, "memory", 10)
        with patch("scheduler_pool.probe_memory", return_value={"available_mb": 3072}):
            for i in range(11):
                task = self.store.create_task("Ordinary", "Different fixture")["id"]
                self.store.add_item(task, "ordinary", "Independent provider")
                self.assertIsNotNone(self.store.claim(task, "DSH / YonCode"))
            ids = [self.item("direct-memory-" + str(i)) for i in range(6)]
            claimed = [self.claim({self.task:ids}, "fixture", 5, 60) for _ in ids]
            self.assertTrue(all(claimed))
            review = self.store.create_task("Review", "Independent review")["id"]
            self.store.scan_supervision([review])
            extra = self.item("low-memory")
            with patch("scheduler_pool.probe_memory", return_value={"available_mb": 3071}):
                self.assertIsNone(self.claim({self.task:[extra]}, "fixture", 5, 60))
                self.assertIsNone(self.store.claim_supervision("reviewer", [review], max_parallel=5))
            self.assertIsNotNone(self.store.claim_supervision("reviewer", [review], max_parallel=5))

    def test_active_reviewer_leaves_only_one_of_two_high_slots_for_direct(self):
        ids = [self.item("direct-a"),self.item("direct-b")]
        review_task = self.store.create_task("Review", "Independent undecomposed review")["id"]
        self.store.scan_supervision([review_task])
        self.assertIsNotNone(self.store.claim_supervision("reviewer",[review_task],max_parallel=2))
        self.assertIsNotNone(self.claim({self.task:ids},"fixture",2,60))
        self.assertIsNone(self.claim({self.task:ids},"fixture",2,60))

    def test_primary_direct_enforces_exact_and_registered_item_scope(self):
        ids = [self.item("excluded-exact"),self.item("excluded-registry"),self.item("allowed")]
        with self.store.tx() as con:
            row = con.execute("SELECT scope FROM dsh_provider_routes WHERE queue_id=?", (self.task,)).fetchone()
            scope = json.loads(row[0])
            scope["supervisor_item_ids"] = [ids[0], ids[2]]
            con.execute("UPDATE dsh_provider_routes SET scope=? WHERE queue_id=?", (json.dumps(scope), self.task))
        register_worker_scope(self.store, self.cfg)
        provider = {"type":"command","name":"test-subprocess","cwd":str(self.workspace),
                    "command":[sys.executable,str(self.script)],"artifact_dir":str(self.workspace / "artifacts")}
        options = {"enabled":True,"task_ids":[self.task],"max_parallel":1,"provider_config":provider,
                   "direct_provider_config":provider,"direct_items":{self.task:ids},
                   "routes":{self.task:{"workspace":str(self.workspace),"project_tag":None,"item_ids":ids[1:]}}}
        Path(self.cfg["_binding_file"]).write_text(json.dumps({**self.cfg, "supervisor":options}), encoding="utf8")
        coordinator = Coordinator({**self.cfg,"supervisor":options},self.store)
        self.addCleanup(lambda: coordinator.close(timeout=10,cancel=True))
        self.assertTrue(coordinator.tick(),coordinator.status())
        self.assertEqual([ids[2]], list(coordinator._direct_turns))

    def test_missing_exact_route_item_ids_does_not_admit_original(self):
        ident = self.item("unscoped")
        self.assertIsNone(claim_direct(self.store,{self.task:[ident]},"fixture",5,60,
            configured_routes={self.task:{"workspace":str(self.workspace),"project_tag":None}},
            provider_workspace=self.workspace))
        self.assertEqual("pending",self.store.get_task(self.task)["items"][0]["state"])

    def recorded_scope(self):
        with self.store.tx() as con:
            return json.loads(con.execute(
                "SELECT scope FROM dsh_provider_routes WHERE queue_id=?", (self.task,)).fetchone()[0])

    def replace_recorded_scope(self, **change):
        scope = {**self.recorded_scope(), **change}
        with self.store.tx() as con:
            con.execute("UPDATE dsh_provider_routes SET scope=? WHERE queue_id=?",
                        (json.dumps(scope), self.task))

    @unittest.skipUnless(os.name == "nt", "Windows path comparison")
    def test_windows_equivalent_path_refresh_preserves_restriction(self):
        blocked, allowed = self.item("excluded"), self.item("allowed")
        alternate = str(self.workspace).swapcase().replace(chr(92), "/")
        self.replace_recorded_scope(workspace=alternate, supervisor_item_ids=[allowed])
        register_worker_scope(self.store, self.cfg)
        self.assertEqual([allowed],self.recorded_scope().get("supervisor_item_ids"))
        self.assertEqual(allowed,self.claim({self.task:[blocked,allowed]},"fixture",5,60)["id"])

    def test_mismatched_scope_refresh_does_not_promote_original_to_unrestricted(self):
        ident = self.item("excluded")
        elsewhere = self.workspace / "different-root"
        elsewhere.mkdir()
        self.replace_recorded_scope(workspace=str(elsewhere),supervisor_item_ids=[ident])
        self.assertIsNone(self.claim({self.task:[ident]},"fixture",5,60))
        register_worker_scope(self.store,self.cfg)
        self.assertEqual([],self.recorded_scope().get("supervisor_item_ids"))
        self.assertIsNone(self.claim({self.task:[ident]},"fixture",5,60))

    def test_explicit_empty_allowlist_has_no_ordinary_fallback(self):
        from bridge import conductor_direct_item_ids
        high = self.item("high")
        ordinary = self.item("ordinary")
        routes = {self.task:{"workspace":str(self.workspace),"project_tag":None,"item_ids":[]}}
        cfg = {**self.cfg,"supervisor":{"enabled":True,"direct_provider_config":"not-used",
                "direct_items":{self.task:[high]},"routes":routes}}
        self.assertEqual({self.task:"direct_route_allowlist_empty"},
                         Coordinator(cfg,self.store).status()["direct_route_blocks"])
        self.assertIsNone(claim_direct(self.store,{self.task:[high]},"fixture",5,60,
            configured_routes=routes,provider_workspace=self.workspace))
        with self.store.tx() as con:
            con.execute("DELETE FROM dsh_provider_routes WHERE queue_id=?", (self.task,))
        self.assertIsNone(self.claim({self.task:[high]},"fixture",5,60))
        self.assertEqual(ordinary,claim_work(self.store,self.cfg,
                                            exclude_items=conductor_direct_item_ids(cfg))["id"])
        self.assertEqual("pending",next(i["state"] for i in
            self.store.get_task(self.task)["items"] if i["id"] == high))

    def test_reuse_only_original_cannot_execute_again(self):
        ident = self.item("reuse-accepted-evidence")
        claim = self.store.claim(self.task,"fixture owner")
        self.store.defer(ident,claim["claim_token"],{"reuse_only":True},"Existing result only")
        self.assertIsNone(self.claim({self.task:[ident]},"fixture",5,60))
        current = self.store.get_task(self.task)["items"][0]
        self.assertEqual(("pending",1),(current["state"],current["attempt"]))
