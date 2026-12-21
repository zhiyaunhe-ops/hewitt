"""No network, no live database and no actual provider workload."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

DSH = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(DSH),str(DSH.parent/"runtime")]
from native_supervisor import NativeSupervisor
from providers import ProviderError
from supervisor_dispatch import Coordinator
from supervisor_execution import ReviewExecution, native_provider_config, review_execution, watcher_mode
from supervisor_providers import ProviderSelector

MODEL = "yongpt/fixture"
FIXTURE = r"""import contextlib, json, subprocess, sys
from types import SimpleNamespace
import provider_capacity
MODEL = "yongpt/fixture"
NATIVE_LAUNCH_PROTOCOL = 1
provider_capacity.memory_admission = lambda: (24000,None)
@contextlib.contextmanager
def open_workspace(workspace, **options):
    assert options["permission"]=="PLAN" and options["ask_user"]({}) is None
    options["before_spawn"]()
    child = subprocess.Popen([sys.executable, "-I", "-B", "-c", "pass"])
    options["after_spawn"](child)
    def turn(prompt,on_update):
        assert "only" in prompt.lower()
        on_update({"sessionUpdate":"agent_message_chunk","content":{"text":json.dumps(
            {"version":1,"handoff_id":"handoff","action":"need_help",
             "note":"Fixture independent review","details":{"cause":"No verified external effect",
             "next_action":"Read the original request","evidence":"fixture witness"}})}})
        return {"stopReason":"end_turn"}
    try:
        yield SimpleNamespace(id="native-supervisor-fixture",agent=SimpleNamespace(process=child),turn=turn)
    finally:
        child.wait(timeout=5)
"""


class SupervisorExecutionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.launcher = self.root/"sdk"
        self.launcher.mkdir()
        (self.launcher/"yoncode.py").write_text(FIXTURE,encoding="utf-8")
        self.binding = self.root/"binding.json"
        self.cfg = {"db":str(self.root/"test.sqlite3"),"python":sys.executable,"launcher":str(self.launcher),
                    "workspace":str(self.root),"_binding_file":str(self.binding),
                    "supervisor":{"enabled":True,"task_ids":["task"],"provider_config":"old-missing-codex.json",
                                  "fallback_provider_configs":[{"type":"codex","name":"astra"}],
                                  "direct_provider_config":{"type":"command","name":"existing-executor"}}}
        self.context = {"task":{"id":"task"},"item":{"id":"handoff","checkpoint":{}},
                        "supervision":{"handoff_id":"handoff","instructions":"Read only.",
                                       "handoff":{"source":"isolated fixture"}}}

    def save(self):
        self.binding.write_text(json.dumps(self.cfg),encoding="utf-8")

    def test_default_is_native_and_leaves_business_execution_binding_untouched(self):
        self.assertEqual(ReviewExecution(),review_execution(self.cfg))
        c = Coordinator(self.cfg,object())
        with patch.object(c,"_current_scope",return_value=self.cfg):
            options = c._options()
        self.assertEqual("yoncode-supervisor",options["provider_config"]["type"])
        self.assertEqual("yoncode",options["provider_config"]["name"])
        self.assertEqual([],options["fallback_provider_configs"])
        self.assertIs(self.cfg["supervisor"]["direct_provider_config"],options["direct_provider_config"])
        self.assertIsInstance(ProviderSelector().select(options),NativeSupervisor)

    def test_native_fixture_turn_and_terminal_receipts_without_fallback(self):
        self.cfg["supervisor_execution"] = {"harness":"yoncode","model":MODEL}
        self.save()
        provider = NativeSupervisor(native_provider_config(self.cfg,review_execution(self.cfg)))
        observations = []
        result = provider.run(self.context,"native-fixture-request",timeout=15,on_event=observations.append)
        self.assertEqual("need_help",result["checkpoint"]["supervision"]["action"])
        self.assertEqual("native-supervisor-fixture",result["provider_session_id"])
        self.assertEqual(MODEL,next(e["model"] for e in observations if e["type"]=="provider.session"))
        metadata = json.loads(next(Path(provider.artifact_dir).glob("*/run.json")).read_text(encoding="utf-8"))
        self.assertTrue(metadata["native_review_terminal"])
        self.assertEqual(0,metadata["native_returncode"])
        self.assertGreater(metadata["native_process_id"],0)
        self.assertNotEqual(metadata["native_process_id"],metadata["process_id"])

    def test_model_mismatch_does_not_start_a_turn_or_fall_back(self):
        self.cfg["supervisor_execution"] = {"harness":"yoncode","model":"not-this-native-model"}
        self.save()
        provider = NativeSupervisor(native_provider_config(self.cfg,review_execution(self.cfg)))
        observations = []
        with self.assertRaisesRegex(ProviderError,"Registered YonCode SDK supports yongpt/fixture"):
            provider.run(self.context,"rejected-model",timeout=15,on_event=observations.append)
        self.assertFalse(any(e["type"]=="provider.session" for e in observations))
        metadata = json.loads(next(Path(provider.artifact_dir).glob("*/run.json")).read_text(encoding="utf-8"))
        self.assertNotIn("native_process_id", metadata)
        self.assertTrue(metadata["native_review_terminal"])

    def test_changed_policy_or_original_scope_stops_native_before_start(self):
        self.save()
        provider = NativeSupervisor(native_provider_config(self.cfg,review_execution(self.cfg)))
        self.cfg["supervisor"]["task_ids"] = ["other"]
        self.save()
        with self.assertRaisesRegex(ProviderError,"binding or login changed"):
            provider.run(self.context,"withdrawn",timeout=15)
        self.assertNotIn("native_process_id",json.loads(
            next(Path(provider.artifact_dir).glob("*/run.json")).read_text(encoding="utf-8")))

    def test_watcher_ignores_stale_model_and_uses_only_explicit_codex_override(self):
        target = "workspace:"+str(self.root)
        self.cfg["sample_return_wake"] = {"target_id": target, "review_thread_id":"old-review",
            "review_policy":{"transport":"ephemeral","model":"stale-low","reasoning_effort":"low",
                             "executable":str(self.root/"registered-codex")}}
        selected, route = watcher_mode(self.cfg,target_id=target,target_harness="codex")
        self.assertEqual("yoncode",selected.harness)
        self.assertIsNone(route)
        self.cfg["supervisor_execution"] = {"harness":"codex","model":"explicit-model","reasoning_effort":"low"}
        selected, route = watcher_mode(self.cfg,target_id=target,target_harness="codex")
        self.assertEqual("explicit-model",route["review_policy"]["model"])
        self.assertEqual("low",route["review_policy"]["reasoning_effort"])
        self.assertEqual("stale-low",self.cfg["sample_return_wake"]["review_policy"]["model"])
        with self.assertRaisesRegex(ValueError,"exact bound target"):
            watcher_mode(self.cfg,target_id="workspace:unbound",target_harness="codex")

    def test_native_watcher_never_uses_stale_codex_sender_or_advances_unknown(self):
        from sample_return_wake import NativeReviewOwnership, deliver
        from hud_wake import WakeJournal
        from runtime import Store
        Store.bootstrap(self.cfg["db"])
        target = "workspace:"+str(self.root)
        self.cfg["sample_return_wake"] = {"target_id":target,"review_thread_id":"stale-thread",
            "review_policy":{"transport":"ephemeral","model":"old-model","reasoning_effort":"low"}}
        self.save()
        cursor = self.root/"wake.seq"
        cursor.write_text("6",encoding="ascii")
        journal = self.root/"isolated-wakes.sqlite3"
        owner = NativeReviewOwnership(WakeJournal(journal),cursor,target)
        unknown = {"item_id":"same-original","seq":8,"item_key":"fixture","item_title":"Unknown write",
                   "generation":2,"request_id":"old-request","state":"needs_verification","paused":False}
        with patch("sample_return_wake.read_batch_details",return_value=(8,[unknown])), \
                patch("codex_workspace.start_supervisor") as stale_sender:
            result = deliver(Path(self.cfg["db"]),cursor,None,target,target_harness="yoncode",
                journal_db=journal,binding=self.binding,background=owner,supervisor_policy=ReviewExecution())
        self.assertEqual("awaiting_native_scope",result["supervisor_hold"])
        self.assertEqual("6",cursor.read_text(encoding="ascii"))
        self.assertFalse(result["delivered"])
        stale_sender.assert_not_called()

    def test_missing_or_invalid_settings_are_not_an_alias(self):
        for policy in [{"harness":"astra"}, {"harness":"codex","model":"m"},
                       {"harness":"yoncode","reasoning_effort":"low"}, {"model":"m p"},
                       {"harness":[]},{"fallback":"codex"}]:
            with self.subTest(policy=policy), self.assertRaises(ValueError):
                review_execution({"supervisor_execution":policy})
        self.cfg["supervisor_execution"] = {"harness":"codex","model":"explicit","reasoning_effort":"low"}
        self.cfg["supervisor"]["provider_config"] = {"type":"command","name":"codex","command":[sys.executable]}
        c=Coordinator(self.cfg,object())
        with patch.object(c,"_current_scope",return_value=self.cfg):
            options=c._options()
        self.assertIsNone(options["provider_config"])
        self.assertEqual([],options["fallback_provider_configs"])
