from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import eval_runner  # noqa: E402


HKT = timezone(timedelta(hours=8))
DAY = datetime(2026, 10, 26, 0, 0, tzinfo=HKT)
SKILL_ROOT = "C:/skills/session-log-recovery"
SKILL = {
    "name": "session-log-recovery",
    "paths": [SKILL_ROOT],
    "profile": {
        "functions": [{"id": "check", "pattern": r"session_log\.py.*check"}],
    },
}


def user_row(timestamp: str, text: str = "question") -> dict:
    return {"timestamp": timestamp, "type": "response_item", "payload": {
        "type": "message", "role": "user", "content": [{"type": "input_text", "text": text}]}}


def call_row(timestamp: str, call_id: str = "c1", args: str | dict | None = None) -> dict:
    if args is None:
        args = {"command": f'python "{SKILL_ROOT}/scripts/session_log.py" check x.jsonl'}
    return {"timestamp": timestamp, "type": "response_item", "payload": {
        "type": "function_call", "call_id": call_id, "name": "exec_command", "arguments": args}}


def output_row(timestamp: str, call_id: str = "c1", text: str = "Process exited with code 0") -> dict:
    return {"timestamp": timestamp, "type": "response_item", "payload": {
        "type": "function_call_output", "call_id": call_id, "output": text}}


class RunnerTests(unittest.TestCase):
    def analyze(self, rows: list[dict | str], skills: list[dict] | None = None):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "rollout-test.jsonl"
            with path.open("w", encoding="utf-8") as stream:
                for row in rows:
                    stream.write(row if isinstance(row, str) else json.dumps(row, ensure_ascii=False))
                    stream.write("\n")
            return eval_runner.analyze_file(path, skills or [SKILL], DAY, DAY + timedelta(days=1))

    def test_cli_config_priority_and_paths_relative_to_selected_file(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ):
            os.environ.pop('YONCLAW_EVALUATION_CONFIG', None)
            root = Path(td)
            paths = {}
            for name in ('default', 'environment', 'explicit'):
                folder = root / name
                folder.mkdir()
                (folder / 'original-profiles.json').write_text('{}', encoding='utf-8')
                paths[name] = folder / 'config.json'
                paths[name].write_text(json.dumps({
                    'profiles': 'original-profiles.json', 'registry': 'missing',
                    'install_root': 'missing', 'primary_log_source': name,
                    'output_dir': 'reports', 'log_search_paths': [],
                    'log_roots': [{'id': name, 'path': 'original-sessions', 'role': 'primary'}],
                }), encoding='utf-8')
            for expected in ('default', 'environment', 'explicit'):
                with self.subTest(selected=expected):
                    if expected != 'default':
                        os.environ['YONCLAW_EVALUATION_CONFIG'] = str(paths['environment'])
                    args = ['eval_runner.py', '--inventory']
                    if expected == 'explicit':
                        args.extend(['--config', str(paths['explicit'])])
                    capture = StringIO()
                    with patch.object(eval_runner, 'BASE', paths['default'].parent), \
                            patch('sys.argv', args), redirect_stdout(capture):
                        eval_runner.main()
                    inventory = json.loads(capture.getvalue())
                    self.assertEqual(expected, inventory['log_roots']['primary'])
                    self.assertEqual(str(root / expected / 'original-sessions'),
                                     inventory['log_roots']['registered'][0]['path'])
                    self.assertEqual([], inventory['skills'])

    def test_selected_missing_malformed_or_empty_config_never_falls_back(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ):
            root = Path(td)
            (root / 'config.json').write_text('{"log_roots":[],"log_search_paths":[]}', encoding='utf-8')
            malformed = root / 'malformed.json'
            malformed.write_text('{broken', encoding='utf-8')
            wrong_type = root / 'array.json'
            wrong_type.write_text('[]', encoding='utf-8')
            for selected, error in ((str(root / 'missing.json'), FileNotFoundError),
                                    (str(malformed), ValueError), (str(wrong_type), ValueError), ('', ValueError)):
                with self.subTest(selected=selected):
                    os.environ['YONCLAW_EVALUATION_CONFIG'] = selected
                    with patch.object(eval_runner, 'BASE', root), \
                            patch('sys.argv', ['eval_runner.py', '--check-logs']), self.assertRaises(error):
                        eval_runner.main()
            os.environ['YONCLAW_EVALUATION_CONFIG'] = str(root / 'config.json')
            with patch('sys.argv', ['eval_runner.py', '--config', str(root / 'missing-explicit.json'), '--check-logs']), \
                    self.assertRaises(FileNotFoundError):
                eval_runner.main()

    def test_older_backfill_never_replaces_newest_latest_report(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            config = root / 'config.json'
            config.write_text(json.dumps({'output_dir': 'out'}), encoding='utf-8')
            output = root / 'out'
            output.mkdir()
            latest = {'date_hkt': '2026-11-20', 'marker': 'newest'}
            (output / 'latest.json').write_text(json.dumps(latest), encoding='utf-8')
            (output / 'latest.md').write_text('newest report', encoding='utf-8')

            def build(_config, day, **_kwargs):
                return {'date_hkt': day, 'window': {'completeness': 'complete', 'mode': 'backfill'},
                        'coverage': {'active_sessions': 0, 'unique_failing_calls': 0},
                        'skills': [], 'global_call_metrics': {'failures': 0}}

            with patch.object(eval_runner, 'build_report', side_effect=build), \
                 patch.object(eval_runner, 'markdown', side_effect=lambda report, _previous: report['date_hkt']), \
                 patch('sys.argv', ['eval_runner.py', '--config', str(config), '--from-date', '2026-11-15',
                                    '--to-date', '2026-11-16']), redirect_stdout(StringIO()):
                eval_runner.main()

            self.assertEqual(latest, json.loads((output / 'latest.json').read_text(encoding='utf-8')))
            self.assertEqual('newest report', (output / 'latest.md').read_text(encoding='utf-8'))
            self.assertTrue((output / '2026-11-15' / 'report.json').is_file())
            self.assertTrue((output / '2026-11-16' / 'report.json').is_file())

    def test_catalog_and_skill_name_mentions_are_not_invocations(self):
        rows = [
            user_row("2026-10-25T16:10:00Z", f"Available skill: {SKILL_ROOT}/SKILL.md; use session-log-recovery"),
            {"timestamp": "2026-10-25T16:11:00Z", "type": "response_item", "payload": {
                "type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "session-log-recovery can inspect a log."}]}},
        ]
        result = self.analyze(rows)
        self.assertTrue(result["active"])
        self.assertEqual({}, result["skills"])

    def test_function_marker_only_in_assistant_output_is_not_a_call(self):
        row = {"timestamp": "2026-10-25T16:11:00Z", "type": "response_item", "payload": {
            "type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "python session_log.py check"}]}}
        result = self.analyze([user_row("2026-10-25T16:10:00Z"), row])
        self.assertEqual({}, result["skills"])

    def test_targeted_skill_script_call_and_linked_success_output(self):
        result = self.analyze([user_row("2026-10-25T16:01:00Z"), call_row("2026-10-25T16:02:00Z"),
                               output_row("2026-10-25T16:02:01Z", text="Process exited with code 0; check passed")])
        m = result["skills"][SKILL["name"]]
        self.assertEqual((1, 1, 0, 0), (m["calls"], m["succeeded"], m["failures"], m["unknown"]))
        self.assertEqual(1, m["functions"]["check"])
        self.assertEqual(1000, result["tool_calls"][0]["duration_ms"])

    def test_linked_error_and_missing_output_are_distinct(self):
        failed = self.analyze([user_row("2026-10-25T16:01:00Z"), call_row("2026-10-25T16:02:00Z"),
                               output_row("2026-10-25T16:02:01Z", text="Process exited with code 2")])
        self.assertEqual(1, failed["skills"][SKILL["name"]]["failures"])
        unknown = self.analyze([user_row("2026-10-25T16:01:00Z"), call_row("2026-10-25T16:02:00Z")])
        self.assertEqual(1, unknown["skills"][SKILL["name"]]["unknown"])
        self.assertEqual(0, unknown["skills"][SKILL["name"]]["failures"])
        yielded = self.analyze([user_row("2026-10-25T16:01:00Z"), call_row("2026-10-25T16:02:00Z"),
                                output_row("2026-10-25T16:02:01Z", text='{"status":"running"}')])
        yielded_call = yielded["tool_calls"][0]
        self.assertEqual("unknown", yielded_call["status"])
        self.assertTrue(yielded_call["has_output"])
        self.assertIsNotNone(yielded_call["duration_ms"])

    def test_duplicate_call_ids_count_once_and_outputs_correlate_by_id(self):
        result = self.analyze([user_row("2026-10-25T16:01:00Z"), call_row("2026-10-25T16:02:00Z"),
                               call_row("2026-10-25T16:02:02Z"), output_row("2026-10-25T16:02:03Z")])
        self.assertEqual(1, result["total_calls"])
        self.assertEqual(1, result["skills"][SKILL["name"]]["calls"])
        self.assertEqual(1, result["skills"][SKILL["name"]]["succeeded"])

    def test_hkt_start_inclusive_end_exclusive(self):
        result = self.analyze([
            user_row("2026-10-25T15:59:59Z"),
            call_row("2026-10-25T16:00:00Z", "inside-start"),
            output_row("2026-10-25T16:00:01Z", "inside-start"),
            call_row("2026-10-26T16:00:00Z", "at-end"),
            output_row("2026-10-26T16:00:01Z", "at-end"),
        ])
        self.assertEqual(1, result["total_calls"])
        self.assertEqual(1, result["skills"][SKILL["name"]]["calls"])

    def test_relative_script_uses_observed_cwd(self):
        row = call_row("2026-10-25T16:02:00Z", args={"command": "python scripts/session_log.py check x.jsonl", "workdir": SKILL_ROOT})
        result = self.analyze([user_row("2026-10-25T16:01:00Z"), row])
        self.assertEqual(1, result["skills"][SKILL["name"]]["calls"])

    def test_direct_skill_definition_read_counts_a_load(self):
        row = call_row("2026-10-25T16:02:00Z", args=f'Get-Content "{SKILL_ROOT}/SKILL.md"')
        result = self.analyze([user_row("2026-10-25T16:01:00Z"), row])
        metric = result["skills"][SKILL["name"]]
        self.assertEqual(1, metric["loads"])
        self.assertEqual(1, metric["calls"])

    def test_build_report_keeps_no_sample_as_null_usage(self):
        with tempfile.TemporaryDirectory() as td:
            config = {"_base": td, "log_roots": [{"id": "fixture", "path": td}]}
            profile_skill = {**SKILL, "repository": "https://example.test/owner/repo", "scope": "fixture"}
            with patch.object(eval_runner, "discover", return_value=([profile_skill], [])):
                report = eval_runner.build_report(config, "2026-10-26")
        metric = report["skills"][0]
        self.assertEqual(0, metric["invoked_sessions"])
        self.assertIsNone(metric["usage_share"])
        self.assertEqual("no-sample", metric["observation_status"])

    def test_malformed_and_unrecognized_rows_are_counted_without_crashing(self):
        result = self.analyze(["{broken", user_row("2026-10-25T16:01:00Z"),
                               {"timestamp": "2026-10-25T16:02:00Z", "type": "event_msg", "payload": {"type": "item_completed"}}])
        self.assertEqual(1, result["parse_errors"])
        self.assertEqual(0, result["unparsed_rows"])
        self.assertEqual(1, result["ignored_rows"])

    def test_apply_patch_and_skill_file_content_echo_do_not_count(self):
        row = call_row("2026-10-25T16:02:00Z", args=f'*** Add File: {SKILL_ROOT}/scripts/session_log.py\npython session_log.py check')
        row["payload"]["name"] = "apply_patch"
        result = self.analyze([user_row("2026-10-25T16:01:00Z"), row])
        self.assertEqual({}, result["skills"])

    def test_failure_type_classifies_error_channels(self):
        self.assertEqual("filesystem.missing", eval_runner.failure_type({"text": "FileNotFoundError: missing"}))
        self.assertEqual("timeout", eval_runner.failure_type({"text": "ETIMEDOUT"}))
        self.assertEqual("protocol.error", eval_runner.failure_type({"text": '{"error":{"code":-32000}}'}))
        self.assertEqual("tool.is_error", eval_runner.failure_type({"is_error": True, "text": "rejected"}))

    def test_call_metrics_report_latency_failures_and_recovered_exact_repeats(self):
        calls = [
            {"name": "exec_command", "args_hash": "same", "status": "failures", "error_type": "timeout", "has_output": True, "duration_ms": 100},
            {"name": "exec_command", "args_hash": "same", "status": "succeeded", "error_type": None, "has_output": True, "duration_ms": 200},
            {"name": "exec_command", "args_hash": "different", "status": "unknown", "error_type": None, "has_output": False, "duration_ms": None},
        ]
        metric = eval_runner.call_metrics(calls)
        self.assertEqual((3, 1, 1, 1), (metric["calls"], metric["failures"], metric["succeeded"], metric["unknown"]))
        self.assertAlmostEqual(1 / 3, metric["tool_failure_rate"])
        self.assertAlmostEqual(1 / 3, metric["unknown_rate"])
        self.assertAlmostEqual(1 / 2, metric["confirmed_outcome_failure_rate"])
        self.assertAlmostEqual(2 / 3, metric["output_return_rate"])
        self.assertEqual(100, metric["p50_call_to_output_ms"])
        self.assertEqual(200, metric["p95_call_to_output_ms"])
        self.assertEqual(1, metric["exact_repeat_calls"])
        self.assertEqual(1, metric["failed_exact_call_groups"])
        self.assertEqual(1, metric["recovered_exact_call_groups"])
        self.assertEqual(1.0, metric["exact_call_recovery_rate"])

    def test_protocol_errors_mcp_result_and_error_like_success_output(self):
        self.assertEqual("failures", eval_runner.output_status({"text": '{"error":{"code":-32000}}'}))
        self.assertEqual("failures", eval_runner.output_status({"text": {"error": {"code": -32000}}}))
        self.assertEqual("succeeded", eval_runner.output_status({"text": '{"result":{"content":[{"type":"text","text":"ok"}],"isError":false}}'}))
        self.assertEqual("failures", eval_runner.output_status({"text": '{"result":{"content":[],"isError":true}}'}))
        self.assertEqual("succeeded", eval_runner.output_status({"text": 'Traceback (most recent call last) appears in a document\nProcess exited with code 0'}))

    def test_unassigned_tool_failure_remains_in_global_metrics(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            logs = root / "logs"
            logs.mkdir()
            session = logs / "rollout-unassigned.jsonl"
            rows = [user_row("2026-10-25T16:01:00Z"),
                    call_row("2026-10-25T16:02:00Z", "unassigned", {"command": "echo unrelated"}),
                    output_row("2026-10-25T16:02:01Z", "unassigned", "Process exited with code 2")]
            session.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
            profile_skill = {**SKILL, "repository": "https://example.test/owner/repo", "scope": "fixture"}
            config = {"_base": td, "log_roots": [{"id": "fixture", "path": str(logs)}]}
            with patch.object(eval_runner, "discover", return_value=([profile_skill], [])):
                report = eval_runner.build_report(config, "2026-10-26")
        self.assertEqual(1, report["global_call_metrics"]["failures"])
        self.assertEqual(0, report["coverage"]["unique_failing_calls"])
        self.assertEqual([], report["tool_calls"][0]["skills"])

    def test_exact_failure_groups_are_scoped_to_each_session(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            logs = root / "logs"
            logs.mkdir()
            command = {"command": f'python "{SKILL_ROOT}/scripts/session_log.py" check'}
            for filename, call_id, output in [
                ("rollout-failed.jsonl", "failed-call", "Process exited with code 2"),
                ("rollout-success.jsonl", "success-call", "Process exited with code 0"),
            ]:
                rows = [user_row("2026-10-25T16:01:00Z"), call_row("2026-10-25T16:02:00Z", call_id, command),
                        output_row("2026-10-25T16:02:01Z", call_id, output)]
                (logs / filename).write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
            profile_skill = {**SKILL, "repository": "https://example.test/owner/repo", "scope": "fixture"}
            config = {"_base": td, "log_roots": [{"id": "fixture", "path": str(logs)}]}
            with patch.object(eval_runner, "discover", return_value=([profile_skill], [])):
                report = eval_runner.build_report(config, "2026-10-26")
        skill_metric = report["skills"][0]
        self.assertEqual(0, skill_metric["recovered_exact_call_groups"])
        self.assertEqual(1, skill_metric["failed_exact_call_groups"])
        self.assertEqual(0, report["global_call_metrics"]["exact_repeat_calls"])

    def test_discover_includes_explicit_priority_skill_without_repo_provenance(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            skill_root = root / "priority-skill"
            skill_root.mkdir()
            (skill_root / "SKILL.md").write_text("---\nname: priority-probe\ndescription: fixture\n---\n", encoding="utf-8")
            (root / "profiles.json").write_text(json.dumps({"priority-probe": {"functions": []}}), encoding="utf-8")
            config = {"_base": td, "profiles": "profiles.json", "registry": "missing-registry",
                      "install_root": "missing-install", "owners": ["example"], "repositories": [],
                      "priority_skills": ["priority-skill"]}
            skills, _ = eval_runner.discover(config)
        self.assertEqual(["priority-probe"], [s["name"] for s in skills])
        self.assertEqual("explicit-priority-local-skill", skills[0]["scope"])

    def test_manual_inclusive_date_range_writes_both_reports_and_latest(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            skill_root = root / "skill"
            skill_root.mkdir()
            (skill_root / "SKILL.md").write_text("---\nname: probe\ndescription: fixture\n---\n", encoding="utf-8")
            (root / "profiles.json").write_text(json.dumps({"probe": {"functions": [{"id": "helper", "pattern": "helper\\.py"}]}}), encoding="utf-8")
            logs = root / "logs"
            logs.mkdir()
            session = logs / "rollout-probe.jsonl"
            rows = [
                user_row("2026-10-25T15:59:00Z"),
                call_row("2026-10-25T15:59:30Z", "day-25", {"command": f'python "{skill_root}/scripts/helper.py"'}),
                output_row("2026-10-25T15:59:31Z", "day-25"),
                user_row("2026-10-25T16:00:00Z"),
                call_row("2026-10-25T16:01:00Z", "day-26", {"command": f'python "{skill_root}/scripts/helper.py"'}),
                output_row("2026-10-25T16:01:01Z", "day-26"),
            ]
            session.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
            config = {"profiles": "profiles.json", "registry": "missing", "install_root": "missing",
                      "owners": [], "repositories": [], "priority_skills": ["skill"],
                      "log_roots": [{"id": "fixture", "path": "logs"}], "output_dir": "out"}
            config_path = root / "config.json"
            config_path.write_text(json.dumps(config), encoding="utf-8")
            command = [sys.executable, "-X", "utf8", str(Path(eval_runner.__file__)), "--config", str(config_path),
                       "--from-date", "2026-10-25", "--to-date", "2026-10-26"]
            completed = __import__("subprocess").run(command, capture_output=True, text=True, encoding="utf-8", timeout=30)
            self.assertEqual(0, completed.returncode, completed.stderr)
            self.assertEqual(2, len([json.loads(line) for line in completed.stdout.splitlines() if line.strip()]))
            first = json.loads((root / "out/2026-10-25/report.json").read_text(encoding="utf-8"))
            second = json.loads((root / "out/2026-10-26/report.json").read_text(encoding="utf-8"))
            latest = json.loads((root / "out/latest.json").read_text(encoding="utf-8"))
            rendered = (root / "out/2026-10-26/report.md").read_text(encoding="utf-8")
        self.assertEqual(1, first["skills"][0]["calls"])
        self.assertEqual(1, second["skills"][0]["calls"])
        self.assertEqual("2026-10-26", latest["date_hkt"])
        self.assertIn("tool_failure_rate", latest["skills"][0])
        self.assertIn("p95_call_to_output_ms", latest["skills"][0])
        self.assertNotIn("outcome_proxies", latest["skills"][0])
        self.assertIn("Quantitative call metrics", rendered)
        self.assertIn("Function call evidence", rendered)
        self.assertNotIn("Outcome proxy", rendered)

    def test_missing_skill_evidence_leaves_zero_sample(self):
        result = self.analyze([user_row("2026-10-25T16:01:00Z")])
        self.assertEqual({}, result["skills"])

    def test_normalize_claude_tool_use_and_tool_result(self):
        row = {"timestamp": "2026-10-25T16:02:00Z", "type": "assistant", "cwd": SKILL_ROOT,
               "message": {"content": [
                   {"type": "tool_use", "id": "tool-1", "name": "exec_command", "input": {"command": "python scripts/session_log.py check"}},
                   {"type": "tool_result", "tool_use_id": "tool-1", "content": "exit code 0", "is_error": False},
               ]}}
        events = eval_runner.normalize(row)
        self.assertEqual(["call", "output"], [e["kind"] for e in events])
        self.assertEqual("tool-1", events[0]["id"])
        self.assertEqual("tool-1", events[1]["id"])


if __name__ == "__main__":
    unittest.main()
