from __future__ import annotations

import hashlib
import json
import sqlite3
import sys
import tempfile
import unittest
import os
import time
from argparse import Namespace
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

try:
    import zstandard
except ImportError:  # The GitHub Actions evaluation job installs this collector dependency.
    zstandard = None

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import dsh_sync  # noqa: E402


def wire(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()


def event(session, seq, kind, tool, call_id, *, run_id=None, requested=None,
          is_error=None, error_code=None, at="2026-11-24T10:00:00+00:00"):
    return dict(session=session, seq=seq, time=dsh_sync.timestamp(at), kind=kind, tool=tool,
                call_id=call_id, run_id=run_id, requested=requested,
                is_error=is_error, error_code=error_code)


class DshSyncTests(unittest.TestCase):
    @unittest.skipIf(zstandard is None, "zstandard is installed by the GitHub Actions evaluation job")
    def test_old_cursor_backfills_shell_calls_and_results_once(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            sessions = root / "sessions"
            folder = sessions / "project" / "session-1"
            folder.mkdir(parents=True)
            source = folder / "session.v4.jsonl.zstd"
            rows = [
                {"type": "session", "version": 4, "id": "session-1"},
                {"type": "tool/call", "seq": 1, "time": 1795500000000,
                 "data": {"name": "pwsh", "callId": "shell-1", "arguments":
                          {"command": r'& "C:\Program Files\Ego\ego-browser.exe" nodejs -e "1"'}}},
                {"type": "tool/result", "seq": 2, "time": 1795500001000,
                 "data": {"message": {"toolCallId": "shell-1", "isError": False}}},
            ]
            # Result 4 is still being written while the old cursor is upgraded.
            rows.append({**rows[1], "seq": 3, "data": {**rows[1]["data"], "callId": "shell-2"}})
            tail = json.dumps({**rows[2], "seq": 4, "data": {"message": {"toolCallId": "shell-2"}}}).encode()
            compressor = zstandard.ZstdCompressor()
            source.write_bytes(compressor.compress(
                ("\n".join(json.dumps(row) for row in rows) + "\n").encode() + tail[:10]))
            state = root / "state"
            stat = source.stat()
            with closing(dsh_sync.local_db(state)) as db, db:
                dsh_sync.save_key(db, "cursor", {"files": {str(source.relative_to(sessions)):
                    {"seq": 3, "size": stat.st_size, "stamp": [stat.st_size, stat.st_mtime_ns]}},
                    "watch": {}, "baseline": None})
            packet_path = root / "packet.json"
            args = Namespace(state_dir=state, sessions=sessions, recorder=root / "unused.sqlite",
                             packet=packet_path, host="fixture", since="2026-11-24T00:00:00+08:00", baseline=None)
            first = dsh_sync.collect(args)
            packet = json.loads(packet_path.read_text(encoding="utf-8"))
            self.assertEqual(first["events"], 3)
            self.assertEqual([(row["kind"], row["browser_source"], row["call_id"]) for row in packet["events"]],
                             [("tool/call", "shell_browser", "shell-1"), ("tool/result", "shell_browser", "shell-1"),
                              ("tool/call", "shell_browser", "shell-2")])
            self.assertFalse(packet["events"][1]["is_error"])
            dsh_sync.ack(Namespace(state_dir=state, sha256=first["sha256"]))
            with source.open("ab") as stream:
                stream.write(compressor.compress(tail[10:] + b"\n"))
            second = dsh_sync.collect(args)
            events = json.loads(packet_path.read_text(encoding="utf-8"))["events"]
            self.assertEqual([(e["seq"], e["kind"], e["call_id"]) for e in events],
                             [(4, "tool/result", "shell-2")])
            self.assertEqual(dsh_sync.collect(args), second, "until ACK the same packet is retried")
            dsh_sync.ack(Namespace(state_dir=state, sha256=second["sha256"]))
            self.assertEqual(dsh_sync.collect(args)["events"], 0)

    def test_browser_event_normalizes_calls_and_paired_results_without_raw_arguments(self):
        calls = {}
        native_call = {"type": "tool/call", "seq": 14, "time": 1795500000000,
                       "data": {"name": "mcp__browser-ai__run_finish", "callId": "call-14",
                                "arguments": '{"runId":"run-1","outcome":"unknown"}'}}
        normalized = dsh_sync.browser_event(native_call, "session-1", calls)
        self.assertEqual(normalized, dict(session="session-1", seq=14, time=1795500000000,
            kind="tool/call", tool="run_finish", call_id="call-14", run_id="run-1",
            requested="unknown", is_error=None, error_code=None))
        native_result = {"type": "tool/result", "seq": 15, "time": 1795500005000,
                         "data": {"message": {"toolCallId": "call-14", "isError": True,
                             "content": [{"type": "text", "text": 'Error: {"data":{"code":"INVALID_MEMORY"}}'}]}}}
        result = dsh_sync.browser_event(native_result, "session-1", calls)
        self.assertEqual(result["error_code"], "INVALID_MEMORY")
        self.assertNotIn("arguments", result)
        self.assertIsNone(dsh_sync.browser_event({"type": "tool/call", "seq": 1,
            "data": {"name": "other__tool", "callId": "ignored"}}, "session-1", calls))

    def test_baseline_rows_keeps_timezone_and_observation_provenance(self):
        with tempfile.TemporaryDirectory() as td:
            baseline = Path(td) / "baseline.json"
            baseline.write_text(json.dumps({"recorded_hkt": "2026-11-24T18:07:00+08:00", "source": "captured-readback",
                "runs": [{"run": "run-1", "state": "completed", "outcome": "succeeded", "updated": 1795500000000,
                          "verification_refs": [{"criterion": "saved", "observation": "obs-1"}]},
                         {"run": "not-an-observation", "error": True, "state": "failed"}]}
                ), encoding="utf-8")
            rows = dsh_sync.baseline_rows(baseline)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["source"], "captured-readback")
        self.assertEqual(rows[0]["verification_refs"], [{"criterion": "saved", "observation": "obs-1"}])
        self.assertEqual(rows[0]["observed_at"], dsh_sync.timestamp("2026-11-24T18:07:00+08:00"))

    @unittest.skipIf(zstandard is None, "zstandard is installed by the GitHub Actions evaluation job")
    def test_collect_reuses_pending_bytes_until_ack_then_resumes_after_saved_cursor(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            sessions = root / "sessions"
            session_dir = sessions / "project" / "session-1"
            session_dir.mkdir(parents=True)
            session_file = session_dir / "session.v4.jsonl.zstd"
            header = {"type": "session", "version": 4, "id": "session-1"}
            rows = [
                {"type": "tool/call", "seq": 3, "time": 1795500000000,
                 "data": {"name": "mcp__browser-ai__run_begin", "callId": "begin-1",
                          "arguments": '{"requestId":"begin-1","goal":"fixture","url":"https://example.test"}'}},
                {"type": "tool/result", "seq": 4, "time": 1795500001000,
                 "data": {"message": {"toolCallId": "begin-1", "isError": False,
                          "content": [{"type": "text", "text": '{"data":{"runId":"run-1"}}'}]}}},
                {"type": "tool/call", "seq": 5, "time": 1795500002000,
                 "data": {"name": "mcp__browser-ai__run_finish", "callId": "finish-1",
                          "arguments": '{"runId":"run-1","outcome":"unknown"}'}},
                {"type": "tool/result", "seq": 6, "time": 1795500003000,
                 "data": {"message": {"toolCallId": "finish-1", "isError": False,
                          "content": [{"type": "text", "text": '{"data":{"state":"needs_verification"}}'}]}}},
            ]
            content = "\n".join(json.dumps(row) for row in [header, *rows]).encode() + b"\n"
            session_file.write_bytes(zstandard.ZstdCompressor().compress(content))
            since_ms = dsh_sync.timestamp("2026-11-24T00:00:00+08:00")
            mtime = max(time.time_ns(), (since_ms + 1000) * 1_000_000)
            os.utime(session_file, ns=(mtime, mtime))

            recorder = root / "recorder.sqlite"
            with closing(sqlite3.connect(recorder)) as db, db:
                db.execute("CREATE TABLE entities (kind TEXT, id TEXT, json TEXT)")
                db.execute("INSERT INTO entities VALUES ('run','run-1',?)", (json.dumps({
                    "state": "needs_verification", "outcome": "unknown", "updatedAt": 1795500003000,
                    "feedback": {"verification": []}}),))
            state_dir, packet_path = root / "state", root / "packet.json"
            args = Namespace(state_dir=state_dir, sessions=sessions, recorder=recorder, packet=packet_path,
                             host="offline-host", since="2026-11-24T00:00:00+08:00", baseline=None)
            first = dsh_sync.collect(args)
            packet_bytes = packet_path.read_bytes()
            self.assertEqual((first["events"], first["observations"]), (4, 1))
            self.assertEqual(hashlib.sha256(packet_bytes).hexdigest(), first["sha256"])
            self.assertEqual(dsh_sync.collect(args), first)
            self.assertEqual(packet_path.read_bytes(), packet_bytes, "unacknowledged collection is byte-identical")

            with self.assertRaisesRegex(ValueError, "receipt does not match"):
                dsh_sync.ack(Namespace(state_dir=state_dir, sha256="0" * 64))
            dsh_sync.ack(Namespace(state_dir=state_dir, sha256=first["sha256"]))
            self.assertEqual(dsh_sync.ack(Namespace(state_dir=state_dir, sha256=first["sha256"])),
                             {"sha256": first["sha256"]})
            self.assertEqual(dsh_sync.collect(args)["events"], 0, "acknowledged source rows are not resent")

    def test_ingest_is_idempotent_and_rejects_a_conflicting_native_identity(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            packet_file, db_file = root / "packet.json", root / "eval.sqlite"
            packet = {"schema": 1, "host": "offline-host", "harness": "dsh", "captured_at": 1795500000000,
                      "events": [event("session-1", 7, "tool/call", "run_finish", "call-7", run_id="run-1")],
                      "observations": [{"run_id": "run-1", "observed_at": 1795500001000,
                          "state": "needs_verification", "outcome": "unknown", "updated": 1795500000000,
                          "verification_refs": [], "source": "browser-ai Recorder"}]}
            raw = wire(packet)
            packet_file.write_bytes(raw)
            sha = hashlib.sha256(raw).hexdigest()
            expected = {"sha256": sha, "events_inserted": 1, "observations_inserted": 1}
            self.assertEqual(dsh_sync.ingest(Namespace(packet=packet_file, db=db_file, sha256=sha)), expected)
            self.assertEqual(dsh_sync.ingest(Namespace(packet=packet_file, db=db_file, sha256=sha)),
                             {"sha256": sha, "events_inserted": 0, "observations_inserted": 0})

            packet["events"][0]["requested"] = "succeeded"
            conflicting = wire(packet)
            packet_file.write_bytes(conflicting)
            with self.assertRaisesRegex(ValueError, "conflicting native event"):
                dsh_sync.ingest(Namespace(packet=packet_file, db=db_file,
                    sha256=hashlib.sha256(conflicting).hexdigest()))

    def test_native_error_message_survives_old_packet_replay_without_duplicate_counts(self):
        calls = {}
        call_row = {"type": "tool/call", "seq": 20, "time": dsh_sync.timestamp("2026-11-23T12:00:00+08:00"),
                    "data": {"name": "mcp__browser-ai__run_finish", "callId": "message-call",
                             "arguments": '{"runId":"run-23","outcome":"succeeded"}'}}
        dsh_sync.browser_event(call_row, "native-session", calls)
        result_row = {"type": "tool/result", "seq": 21, "time": dsh_sync.timestamp("2026-11-23T12:00:01+08:00"),
                      "data": {"message": {"toolCallId": "message-call", "isError": True,
                          "content": [{"type": "text", "text": 'Error: {"data":{"code":"VERIFICATION_REQUIRED","message":"Saved customer needs a fresh observation."}}'}]}}}
        enriched_event = dsh_sync.browser_event(result_row, "native-session", calls)
        self.assertEqual(enriched_event["error_code"], "VERIFICATION_REQUIRED")
        self.assertEqual(enriched_event["error_message"], "Saved customer needs a fresh observation.")

        no_message_calls = {}
        no_message_call = dict(call_row, data={**call_row["data"], "callId": "code-only-call"})
        dsh_sync.browser_event(no_message_call, "native-session", no_message_calls)
        no_message_result = dict(result_row, seq=23, data={"message": {"toolCallId": "code-only-call", "isError": True,
            "content": [{"type": "text", "text": 'Error: {"data":{"code":"VERIFICATION_REQUIRED"}}'}]}})
        code_only = dsh_sync.browser_event(no_message_result, "native-session", no_message_calls)
        self.assertNotIn("error_message", code_only)

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            db_path = root / "eval.sqlite"
            legacy_event = dict(enriched_event)
            legacy_event.pop("error_message")
            nov23 = dsh_sync.timestamp("2026-11-23T00:00:00+08:00")
            nov24 = dsh_sync.timestamp("2026-11-24T00:00:00+08:00")

            def ingest_packet(name, captured_at, rows, since=nov23):
                packet_path = root / f"{name}.json"
                packet = {"schema": 1, "host": "same-host", "harness": "dsh", "captured_at": captured_at,
                          "since": since,
                          "active_source_files": 1, "events": rows, "observations": []}
                raw = wire(packet)
                packet_path.write_bytes(raw)
                return dsh_sync.ingest(Namespace(packet=packet_path, db=db_path,
                                                 sha256=hashlib.sha256(raw).hexdigest()))

            before_update = ingest_packet("legacy", dsh_sync.timestamp("2026-11-23T12:05:00+08:00"), [legacy_event])
            self.assertEqual(before_update["events_inserted"], 1)
            upgraded = ingest_packet("enriched", dsh_sync.timestamp("2026-11-24T00:05:00+08:00"), [enriched_event], since=nov24)
            self.assertEqual(upgraded["events_inserted"], 0, "backfill enrichment must not count an existing event again")

            with closing(sqlite3.connect(db_path)) as db, db:
                stored = json.loads(db.execute("SELECT data FROM events WHERE host='same-host' AND session='native-session' AND seq=21").fetchone()[0])
            self.assertEqual(stored, enriched_event)

            replay = ingest_packet("old-replay", dsh_sync.timestamp("2026-11-24T00:10:00+08:00"), [legacy_event], since=nov24)
            self.assertEqual(replay["events_inserted"], 0)
            with closing(sqlite3.connect(db_path)) as db, db:
                retained = json.loads(db.execute("SELECT data FROM events WHERE host='same-host' AND session='native-session' AND seq=21").fetchone()[0])
            self.assertEqual(retained, enriched_event, "replaying an old packet must not erase the enriched message")

            conflict = dict(enriched_event, error_message="Different explanation")
            with self.assertRaisesRegex(ValueError, "conflicting native event"):
                ingest_packet("conflict", dsh_sync.timestamp("2026-11-24T00:15:00+08:00"), [conflict], since=nov24)

    def test_report_counts_finish_receipts_separately_from_asof_recorder_states(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            packet_path, db_path = root / "report-packet.json", root / "eval.sqlite"
            states = ["completed", "completed", "failed", "failed", "needs_verification", "needs_verification", "needs_verification"]
            events, observations = [], []
            for index in range(13):
                run_index = index % len(states)
                run_id = f"run-{run_index + 1}"
                call_id = f"finish-{index + 1}"
                minute, second = divmod(index * 30, 60)
                at = f"2026-11-24T06:{minute:02d}:{second:02d}+00:00"
                requested = {"completed": "succeeded", "failed": "failed", "needs_verification": "unknown"}[states[run_index]]
                rejected = index < 7
                events.extend([
                    event("session-1", index * 2 + 1, "tool/call", "run_finish", call_id,
                          run_id=run_id, requested=requested, at=at),
                    event("session-1", index * 2 + 2, "tool/result", "run_finish", call_id,
                          run_id=run_id, requested=requested, is_error=rejected,
                          error_code="INVALID_MEMORY" if rejected else None, at=at),
                ])
            for index, state in enumerate(states, 1):
                observations.append({"run_id": f"run-{index}", "observed_at": dsh_sync.timestamp("2026-11-24T18:07:00+08:00"),
                    "state": state, "outcome": {"completed": "succeeded", "failed": "failed", "needs_verification": "unknown"}[state],
                    "updated": dsh_sync.timestamp("2026-11-24T18:00:00+08:00"),
                    "verification_refs": [], "source": "browser-ai Recorder"})
            packet = {"schema": 1, "host": "offline-host", "harness": "dsh", "captured_at": dsh_sync.timestamp("2026-11-24T18:07:00+08:00"),
                      "since": dsh_sync.timestamp("2026-11-24T00:00:00+08:00"), "active_source_files": 1,
                      "events": events, "observations": observations}
            packet_path.write_bytes(wire(packet))
            sha = hashlib.sha256(packet_path.read_bytes()).hexdigest()
            dsh_sync.ingest(Namespace(packet=packet_path, db=db_path, sha256=sha))
            report = dsh_sync.report(Namespace(db=db_path, host="offline-host",
                start="2026-11-24T00:00:00+08:00", until="2026-11-24T18:07:00+08:00",
                observed_as_of="2026-11-24T18:07:00+08:00"))
        self.assertEqual(report["finish_attempts"], 13)
        self.assertEqual(report["unique_runs"], 7)
        self.assertEqual(report["states"], {"completed": 2, "failed": 2, "needs_verification": 3})
        self.assertEqual(report["finish_rejected"], 7)
        self.assertEqual(report["finish_unconfirmed"], 0)
        self.assertEqual(report["window_coverage"], "within_collection")
        self.assertEqual(sum(attempt["receipt"] == "returned" for attempt in report["attempts"]), 6)

    def test_newer_daily_packet_preserves_older_day_coverage_and_real_source_records(self):
        start = dsh_sync.timestamp("2026-11-23T00:00:00+08:00")
        boundary = dsh_sync.timestamp("2026-11-24T00:00:00+08:00")
        newer_capture = dsh_sync.timestamp("2026-11-24T00:05:00+08:00")
        observed_as_of = dsh_sync.timestamp("2026-11-24T00:10:00+08:00")

        # The 23rd's original packet is retained alongside a later, 24th-only incremental packet.
        # A complete first interval covers the report window; a short first interval leaves a real gap.
        for case, older_capture, expected_coverage in (
            ("continuous", boundary, "within_collection"),
            ("gap", dsh_sync.timestamp("2026-11-23T18:00:00+08:00"), "partial"),
        ):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as td:
                root = Path(td)
                db = root / "eval.sqlite"
                packets = [
                    {"schema": 1, "host": "same-host", "harness": "dsh", "captured_at": older_capture,
                     "since": start, "active_source_files": 1,
                     "events": [event("session-23", 1, "tool/call", "run_finish", "finish-23",
                                      run_id="run-23", requested="unknown", at="2026-11-23T12:00:00+08:00")],
                     "observations": []},
                    {"schema": 1, "host": "same-host", "harness": "dsh", "captured_at": newer_capture,
                     "since": boundary, "active_source_files": 1,
                     "events": [event("session-24", 1, "tool/call", "run_finish", "finish-24",
                                      run_id="run-24", requested="unknown", at="2026-11-24T00:02:00+08:00")],
                     "observations": []},
                ]
                for index, packet in enumerate(packets, 1):
                    packet_path = root / f"packet-{index}.json"
                    raw = wire(packet)
                    packet_path.write_bytes(raw)
                    dsh_sync.ingest(Namespace(packet=packet_path, db=db, sha256=hashlib.sha256(raw).hexdigest()))

                report = dsh_sync.report(Namespace(db=db, host="same-host",
                    start="2026-11-23T00:00:00+08:00", until="2026-11-24T00:00:00+08:00",
                    observed_as_of="2026-11-24T00:10:00+08:00"))

                self.assertEqual(report["finish_attempts"], 1, "the original 23rd source event remains queryable")
                self.assertIn("run-23", report["runs"])
                self.assertEqual(report["window_coverage"], expected_coverage)
                self.assertEqual(report["latest_intake"]["captured"], newer_capture)
                self.assertEqual(report["latest_intake"]["coverage"]["since"], boundary)


if __name__ == "__main__":
    unittest.main()
