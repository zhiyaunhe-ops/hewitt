from __future__ import annotations

import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import eval_runner  # noqa: E402

HKT = timezone(timedelta(hours=8))


def write_session(folder: Path, name: str, session_id: str) -> Path:
    """Minimal rollout that analyze_file treats as one active session."""
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{name}.jsonl"
    rows = [
        {"timestamp": "2026-10-26T03:00:00Z", "type": "session_meta",
         "payload": {"id": session_id, "cwd": "C:/work"}},
        {"timestamp": "2026-10-26T03:01:00Z", "type": "response_item",
         "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "go"}]}},
    ]
    path.write_text("\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8")
    return path


class DenominatorTests(unittest.TestCase):
    def report(self, config):
        with patch.object(eval_runner, "discover", return_value=([], [])):
            return eval_runner.build_report(config, "2026-10-26")

    def test_primary_denominator_excludes_secondary_harness(self):
        with tempfile.TemporaryDirectory() as td:
            primary, secondary = Path(td, "primary"), Path(td, "secondary")
            write_session(primary, "a", "sess-a")
            write_session(secondary, "b", "sess-b")
            write_session(secondary, "c", "sess-c")
            coverage = self.report({
                "_base": td, "primary_log_source": "primary",
                "log_roots": [{"id": "primary", "path": str(primary), "role": "primary"},
                              {"id": "secondary", "path": str(secondary), "role": "secondary"}],
            })["coverage"]
        self.assertEqual(1, coverage["active_sessions"])
        self.assertEqual(2, coverage["secondary_active_sessions"])
        self.assertEqual("primary", coverage["primary_source"])

    def test_absent_primary_configuration_keeps_one_denominator(self):
        with tempfile.TemporaryDirectory() as td:
            first, second = Path(td, "one"), Path(td, "two")
            write_session(first, "a", "sess-a")
            write_session(second, "b", "sess-b")
            coverage = self.report({
                "_base": td,
                "log_roots": [{"id": "one", "path": str(first)}, {"id": "two", "path": str(second)}],
            })["coverage"]
        self.assertEqual(2, coverage["active_sessions"])
        self.assertIsNone(coverage["primary_source"])
        self.assertNotIn("secondary_active_sessions", coverage)

    def test_empty_primary_window_yields_undefined_usage_and_says_so(self):
        with tempfile.TemporaryDirectory() as td:
            primary, secondary = Path(td, "primary"), Path(td, "secondary")
            primary.mkdir()
            write_session(secondary, "b", "sess-b")
            report = self.report({
                "_base": td, "primary_log_source": "primary",
                "log_roots": [{"id": "primary", "path": str(primary), "role": "primary"},
                              {"id": "secondary", "path": str(secondary), "role": "secondary"}],
            })
        self.assertEqual(0, report["coverage"]["active_sessions"])
        self.assertEqual(1, report["coverage"]["secondary_active_sessions"])
        self.assertTrue(any("undefined rather than zero" in line for line in report["limitations"]))

    def test_role_inferred_from_primary_id_and_archived_sibling(self):
        with tempfile.TemporaryDirectory() as td:
            live, archived = Path(td, "sessions"), Path(td, "archived_sessions")
            write_session(live, "a", "sess-a")
            write_session(archived, "a", "sess-a")
            coverage = self.report({
                "_base": td, "primary_log_source": "yonbuddy",
                "log_roots": [{"id": "yonbuddy", "path": str(live)},
                              {"id": "yonbuddy-archived", "path": str(archived)},
                              {"id": "codex", "path": str(Path(td, "missing"))}],
            })["coverage"]
        roles = {row["id"]: row["role"] for row in coverage["sources"]}
        self.assertEqual({"yonbuddy": "primary", "yonbuddy-archived": "primary", "codex": "secondary"}, roles)
        # The archived copy of a session must not double the denominator.
        self.assertEqual(1, coverage["active_sessions"])


class ProbeTests(unittest.TestCase):
    def test_probe_reports_missing_and_file_counts(self):
        with tempfile.TemporaryDirectory() as td:
            live = Path(td, "sessions")
            write_session(live, "a", "sess-a")
            probe = eval_runner.probe_log_roots({
                "_base": td,
                "log_roots": [{"id": "live", "label": "Live", "path": str(live), "role": "primary"},
                              {"id": "gone", "path": str(Path(td, "absent"))}],
            })
        self.assertEqual(["gone"], probe["missing"])
        self.assertEqual(1, probe["registered"][0]["available_files"])
        self.assertEqual("session_meta", probe["registered"][0]["sample_type"])
        self.assertIsNotNone(probe["registered"][0]["latest_write"])

    def test_probe_discovers_unregistered_session_directory(self):
        with tempfile.TemporaryDirectory() as td:
            harness = Path(td, "harness")
            write_session(harness / "sessions", "a", "sess-a")
            probe = eval_runner.probe_log_roots({"_base": td, "log_roots": [],
                                                 "log_search_paths": [str(harness)]})
        self.assertEqual(1, len(probe["discovered"]))
        self.assertEqual("session_meta", probe["discovered"][0]["sample_type"])

    def test_registered_root_is_not_reported_as_a_candidate(self):
        with tempfile.TemporaryDirectory() as td:
            harness = Path(td, "harness")
            write_session(harness / "sessions", "a", "sess-a")
            probe = eval_runner.probe_log_roots({
                "_base": td, "log_search_paths": [str(harness)],
                "log_roots": [{"id": "live", "path": str(harness / "sessions")}],
            })
        self.assertEqual([], probe["discovered"])

    def test_non_json_logs_are_labelled_so_they_can_be_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            harness = Path(td, "harness")
            logs = harness / "logs"
            logs.mkdir(parents=True)
            (logs / "perf.jsonl").write_text("[2026-10-27T03:37:25Z] {\"_type\":\"mark\"}\n", encoding="utf-8")
            probe = eval_runner.probe_log_roots({"_base": td, "log_roots": [],
                                                 "log_search_paths": [str(harness)]})
        self.assertEqual("non-json", probe["discovered"][0]["sample_type"])

    def test_adopt_registers_a_candidate_once(self):
        with tempfile.TemporaryDirectory() as td:
            harness = Path(td, "harness")
            write_session(harness / "sessions", "a", "sess-a")
            config_path = Path(td, "config.json")
            config = {"_base": td, "primary_log_source": "yonbuddy", "log_roots": [],
                      "log_search_paths": [str(harness)], "output_dir": "data"}
            config_path.write_text(json.dumps(config), encoding="utf-8")

            first = eval_runner.adopt_log_candidates(config, config_path)
            stored = json.loads(config_path.read_text(encoding="utf-8"))
            second = eval_runner.adopt_log_candidates(config, config_path)

        self.assertEqual(1, len(first))
        self.assertEqual([], second)
        self.assertEqual(first[0], stored["log_roots"][0]["id"])
        self.assertEqual("secondary", stored["log_roots"][0]["role"])
        self.assertNotIn("_base", stored)


class MarkdownTests(unittest.TestCase):
    def test_report_states_the_denominator_and_lists_log_roots(self):
        with tempfile.TemporaryDirectory() as td:
            live = Path(td, "sessions")
            write_session(live, "a", "sess-a")
            config = {"_base": td, "primary_log_source": "yonbuddy",
                      "log_roots": [{"id": "yonbuddy", "label": "yonclaw (YonBuddy)",
                                     "path": str(live), "role": "primary"}]}
            with patch.object(eval_runner, "discover", return_value=([], [])):
                report = eval_runner.build_report(config, "2026-10-26")
        rendered = eval_runner.markdown(report)
        self.assertIn("Primary harness: yonbuddy", rendered)
        self.assertIn("## Log roots", rendered)
        self.assertIn("yonclaw (YonBuddy)", rendered)
        self.assertIn(str(live), rendered)


if __name__ == "__main__":
    unittest.main()
