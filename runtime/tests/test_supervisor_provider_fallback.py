"""Transport failover with actual subprocess receipts; these are not AI smokes."""
import copy
import json
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "runtime"))
sys.path.insert(0, str(ROOT / "dsh"))

from providers import ProviderError
from supervisor_providers import ProviderSelector, ProviderSelectionUnavailable, provider_identity


class ProviderFallbackTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="supervisor fallback ")
        self.workspace = Path(self.temporary.name)
        self.now = 1000.0
        self.selector = ProviderSelector(clock=lambda: self.now)
        self.script = self.workspace / "transport.py"
        self.script.write_text(
            "import json,sys\n"
            "context=json.load(sys.stdin)\n"
            "if sys.argv[1]=='fail':\n"
            " print('test service unavailable',file=sys.stderr)\n"
            " sys.exit(7)\n"
            "print(json.dumps({'decision':'continue','checkpoint':{'transport':'actual subprocess'},"
            "'note':'fixture transport returned'}))\n", encoding="utf-8")

    def tearDown(self):
        self.temporary.cleanup()

    def config(self, name, mode="ok"):
        return {"type": "command", "name": name,
                "command": [sys.executable, str(self.script), mode],
                "cwd": str(self.workspace), "artifact_dir": str(self.workspace / name)}

    def options(self):
        return {"provider_config": self.config("primary", "fail"),
                "fallback_provider_configs": [self.config("secondary")]}

    def terminal_receipt(self, provider, request_id="request-a", **changes):
        return {"provider": provider.name, "binding_id": provider_identity(provider),
                "request_id": request_id, "status": "failed", "process_exited": True,
                "process_id": 1234, "returncode": 1, **changes}

    def test_legacy_binding_is_used_without_policy_or_workspace_changes(self):
        config = self.config("primary")
        config["env"] = {"SUPERVISOR_TEST_FLAG": "preserved"}
        options = {"provider_config": config}
        before = copy.deepcopy(options)
        provider = self.selector.select(options)
        self.assertEqual(before, options)
        self.assertEqual(config, provider.config)
        self.assertEqual(self.workspace.resolve(), provider.cwd)
        self.assertEqual(provider_identity(provider), self.selector.assert_allowed(provider, "original-a"))
        self.assertEqual(0, self.selector.last_selection["configured_index"])

    def test_missing_executable_selects_only_registered_fallback(self):
        options = self.options()
        options["provider_config"]["command"][0] = str(self.workspace / "absent-binary")
        provider = self.selector.select(options, handoff_id="original-a")
        self.assertEqual("secondary", provider.name)
        self.assertEqual(1, self.selector.last_selection["configured_index"])
        self.assertEqual("unavailable", self.selector.last_selection["skipped"][0]["state"])
        self.assertFalse((self.workspace / "primary").exists(), "preflight must not start a child")

    def test_real_failed_process_then_fallback_with_exact_terminal_proof(self):
        options = self.options()
        provider = self.selector.select(options, handoff_id="original-a")
        context = {"task": {"id": "task-a"}, "item": {"id": "original-a", "checkpoint": {}}}
        self.selector.assert_allowed(provider, "original-a")
        with self.assertRaises(ProviderError) as caught:
            provider.run(context, "failed-original-a", timeout=5)
        run = json.loads((Path(caught.exception.artifact_dir) / "run.json").read_text())
        self.assertEqual("failed-original-a", run["request_id"])
        self.assertEqual(7, run["returncode"])
        self.assertGreater(run["process_id"], 0)
        outcome = self.selector.record_failure(provider, caught.exception, terminal_confirmed=True,
                                               handoff_id="original-a", failure_kind="transport")
        self.assertTrue(outcome["switch_allowed"])
        fallback = self.selector.select(options, handoff_id="original-a")
        self.assertEqual("secondary", fallback.name)
        self.selector.assert_allowed(fallback, "original-a")
        observed = []
        result = fallback.run(context, "recovered-original-a", timeout=5, on_event=observed.append)
        self.assertEqual("continue", result["decision"])
        self.assertEqual("actual subprocess", result["checkpoint"]["transport"])
        started = next(event for event in observed if event["type"] == "provider.started")
        terminal = json.loads((Path(started["artifact_dir"]) / "run.json").read_text())
        self.assertEqual("recovered-original-a", terminal["request_id"])
        self.assertEqual(0, terminal["returncode"])
        self.assertNotEqual(run["process_id"], terminal["process_id"])

    def test_unknown_execution_cannot_switch_but_independent_subject_can_be_selected(self):
        options = self.options()
        provider = self.selector.select(options, handoff_id="original-a")
        result = self.selector.record_failure(provider, "Connection lost without terminal artifact",
                                              handoff_id="original-a", request_id="request-a")
        self.assertFalse(result["switch_allowed"])
        with self.assertRaisesRegex(ProviderSelectionUnavailable, "prior execution is unknown"):
            self.selector.select(options, handoff_id="original-a")
        discovered = self.selector.select(options)
        with self.assertRaises(ProviderSelectionUnavailable):
            self.selector.assert_allowed(discovered, "original-a")
        self.selector.assert_allowed(discovered, "original-b")
        self.assertFalse(self.selector.snapshot()["health"])
        self.assertTrue(self.selector.reconcile_terminal("original-a", self.terminal_receipt(provider),
                                                         host_confirmed=True))
        self.selector.record_failure(provider, "Verified process exit", terminal_confirmed=True,
                                     handoff_id="original-a", request_id="request-a")
        self.assertEqual("secondary", self.selector.select(options, handoff_id="original-a").name)

    def test_real_approval_refusal_is_not_a_failover_trigger(self):
        options = self.options()
        provider = self.selector.select(options, handoff_id="original-a")
        result = self.selector.record_failure(provider, "Tool approval denied by user",
                                              terminal_confirmed=True, handoff_id="original-a")
        self.assertFalse(result["switch_allowed"])
        self.assertFalse(self.selector.snapshot()["health"], "a refusal is not transport failure")
        # The original host can perform a diagnostic/resumption turn and
        # remains responsible for any real tool approval.
        pinned = self.selector.select(options, handoff_id="original-a")
        self.assertEqual("primary", pinned.name)
        self.selector.assert_allowed(pinned, "original-a")
        self.assertTrue(self.selector.last_selection["approval_recovery_only"])
        fallback = self.selector.loader(options["fallback_provider_configs"][0])
        with self.assertRaisesRegex(ProviderSelectionUnavailable, "original host"):
            self.selector.assert_allowed(fallback, "original-a")
        self.selector.assert_allowed(self.selector.select(options), "original-b")
        with self.assertRaises(ValueError):
            self.selector.record_approval_resolution("original-a", reference="actual-approval-event")
        self.selector.record_approval_resolution("original-a", host_confirmed=True,
                                                 reference="actual-approval-event")
        self.selector.assert_allowed(fallback, "original-a")

    def test_duplicate_alias_is_not_a_new_fallback_and_cooldown_expires(self):
        options = self.options()
        alias = copy.deepcopy(options["provider_config"])
        alias.update(name="renamed-primary", artifact_dir=str(self.workspace / "alias-artifacts"))
        options["fallback_provider_configs"].insert(0, alias)
        provider = self.selector.select(options)
        self.selector.record_failure(provider, "service unavailable", not_started_confirmed=True,
                                     handoff_id="original-a", cooldown_seconds=120)
        self.assertEqual("secondary", self.selector.select(options).name)
        self.assertEqual(2, self.selector.last_selection["configured_index"])
        self.now += 121
        self.assertEqual("primary", self.selector.select(options).name)

    def test_approval_timeout_retains_the_same_action_boundary(self):
        options = self.options()
        provider = self.selector.select(options)
        result = self.selector.record_failure(provider, "Computer Use app approval timed out",
                                              terminal_confirmed=True, handoff_id="original-a")
        self.assertFalse(result["switch_allowed"])
        self.selector.assert_allowed(self.selector.select(options, handoff_id="original-a"), "original-a")
        with self.assertRaises(ProviderSelectionUnavailable) as caught:
            self.selector.assert_allowed(self.selector.loader(options["fallback_provider_configs"][0]), "original-a")
        self.assertEqual("approval_resolution_required", caught.exception.code)
        self.selector.assert_allowed(self.selector.select(options), "original-b")

    def test_host_snapshot_preserves_cooldown_without_configuration_secrets(self):
        options = self.options()
        secret = "do-not-store-test-secret"
        options["provider_config"]["env"] = {"API_TOKEN": secret}
        provider = self.selector.select(options)
        self.selector.record_failure(provider, f"service unavailable; Bearer {secret}; API_TOKEN={secret}",
                                     terminal_confirmed=True, handoff_id="original-a")
        snapshot = self.selector.snapshot()
        serialized = json.dumps(snapshot)
        self.assertNotIn(secret, serialized)
        self.assertNotIn('"command"', serialized)
        self.assertNotIn('"env"', serialized)
        restored = ProviderSelector(clock=lambda: self.now)
        restored.restore(snapshot)
        self.assertIsNone(restored.last_selection)
        self.assertEqual("secondary", restored.select(options).name)
        options["provider_config"]["env"]["API_TOKEN"] = "rotated-test-secret"
        self.assertEqual("primary", restored.select(options).name, "new config must not inherit old transport failure")

    def test_denial_and_unknown_holds_survive_restart(self):
        options = self.options()
        provider = self.selector.select(options)
        self.selector.record_failure(provider, "approval required", terminal_confirmed=True,
                                     handoff_id="original-a")
        self.selector.record_failure(provider, "missing terminal", handoff_id="original-b", request_id="request-b")
        restored = ProviderSelector(clock=lambda: self.now)
        restored.restore(self.selector.snapshot())
        restored.assert_allowed(restored.select(options, handoff_id="original-a"), "original-a")
        with self.assertRaises(ProviderSelectionUnavailable):
            restored.assert_allowed(restored.loader(options["fallback_provider_configs"][0]), "original-a")
        with self.assertRaises(ProviderSelectionUnavailable):
            restored.select(options, handoff_id="original-b")
        self.assertTrue(restored.reconcile_terminal("original-b", self.terminal_receipt(provider, "request-b"),
                                                    host_confirmed=True))
        restored.assert_allowed(restored.select(options, handoff_id="original-b"), "original-b")
        restored.assert_allowed(restored.select(options), "original-c")

    def test_later_exact_terminal_settles_unknown_but_does_not_override_denial(self):
        options = self.options()
        provider = self.selector.select(options)
        self.selector.record_failure(provider, "approval denied", handoff_id="original-a", request_id="request-a")
        self.selector.record_approval_resolution("original-a", host_confirmed=True,
                                                 reference="supported-approval-event")
        with self.assertRaisesRegex(ProviderSelectionUnavailable, "prior execution is unknown"):
            self.selector.assert_allowed(provider, "original-a")
        self.selector.record_failure(provider, "previous process ended with approval denied",
                                     terminal_confirmed=True, handoff_id="original-a", request_id="request-a")
        with self.assertRaisesRegex(ProviderSelectionUnavailable, "prior execution is unknown"):
            self.selector.assert_allowed(provider, "original-a")
        self.assertTrue(self.selector.reconcile_terminal("original-a", self.terminal_receipt(provider),
                                                         host_confirmed=True))
        self.selector.assert_allowed(provider, "original-a")
        fallback = self.selector.loader(options["fallback_provider_configs"][0])
        with self.assertRaisesRegex(ProviderSelectionUnavailable, "original host"):
            self.selector.assert_allowed(fallback, "original-a")
        self.selector.record_approval_resolution("original-a", host_confirmed=True,
                                                 reference="supported-current-approval-event")
        self.selector.assert_allowed(fallback, "original-a")

    def test_unknown_only_clears_for_exact_bound_request_and_host_terminal(self):
        provider = self.selector.select(self.options())
        self.selector.record_failure(provider, "stream lost", handoff_id="original-a", request_id="request-a")
        receipt = self.terminal_receipt(provider)
        self.assertFalse(self.selector.reconcile_terminal("original-a", receipt))
        for change in ({"request_id": "different-request"}, {"binding_id": "f" * 64},
                       {"provider": "different-provider"}, {"process_exited": False},
                       {"status": "running"}, {"returncode": None}, {"returncode": True},
                       {"process_id": 0}):
            with self.subTest(change=change):
                self.assertFalse(self.selector.reconcile_terminal("original-a", {**receipt, **change},
                                                                  host_confirmed=True))
        with self.assertRaises(ProviderSelectionUnavailable):
            self.selector.assert_allowed(provider, "original-a")
        self.assertTrue(self.selector.reconcile_terminal("original-a", receipt, host_confirmed=True))
        self.selector.assert_allowed(provider, "original-a")

    def test_approval_pinned_provider_unavailable_does_not_use_fallback(self):
        options = self.options()
        provider = self.selector.select(options)
        self.selector.record_failure(provider, "approval denied", terminal_confirmed=True,
                                     handoff_id="original-a", request_id="request-a")
        # A changed primary executable is a different registered binding.
        options["provider_config"]["command"][0] = str(self.workspace / "missing")
        with self.assertRaisesRegex(ProviderSelectionUnavailable, "original host approval path") as caught:
            self.selector.select(options, handoff_id="original-a")
        self.assertEqual("approval_resolution_required", caught.exception.code)
        self.assertEqual("secondary", self.selector.select(options, handoff_id="original-b").name)

    def test_rejected_fallback_cannot_repin_the_original_approval_boundary(self):
        options = self.options()
        original = self.selector.select(options)
        fallback = self.selector.loader(options["fallback_provider_configs"][0])
        self.selector.record_failure(original, "approval denied", terminal_confirmed=True, handoff_id="original-a")
        with self.assertRaises(ProviderSelectionUnavailable) as error:
            self.selector.assert_allowed(fallback, "original-a")
        self.selector.record_failure(fallback, error.exception, not_started_confirmed=True, handoff_id="original-a")
        self.selector.assert_allowed(original, "original-a")
        with self.assertRaises(ProviderSelectionUnavailable):
            self.selector.assert_allowed(fallback, "original-a")

    def test_all_unavailable_returns_a_concrete_next_check(self):
        options = {"provider_config": self.config("missing")}
        options["provider_config"]["command"][0] = str(self.workspace / "missing")
        with self.assertRaises(ProviderSelectionUnavailable) as caught:
            self.selector.select(options)
        self.assertEqual(self.now + 60, caught.exception.retry_at)
        self.assertEqual(1, len(caught.exception.observations))
        self.assertIn("executable", caught.exception.observations[0]["reason"])

    def test_invalid_configuration_and_restore_are_rejected(self):
        with self.assertRaises(ValueError):
            self.selector.select({"provider_config": self.config("primary"), "fallback_provider_configs": "discover"})
        with self.assertRaises(ValueError):
            self.selector.restore({"version": 1, "health": {"invalid": {}}})
        with self.assertRaises(ValueError):
            self.selector.record_failure(self.selector.select(self.options()), "unknown outcome")


if __name__ == "__main__":
    unittest.main()
