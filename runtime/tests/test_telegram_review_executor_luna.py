from __future__ import annotations

import json
import sqlite3
import tempfile
import time
import unittest
from datetime import datetime
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import telegram_review_cards as cards
import telegram_review_executor as executor


SPEC = {
    "repository": "zhiyaunhe-ops/browser-ai",
    "branch": "main",
    "paths": ["src/service.js", "tests/contract-regressions.test.js"],
    "workflow": "mcp.yml",
    "acceptance": "GitHub Actions succeeds",
}


def make_db():
    con = sqlite3.connect(":memory:")
    con.row_factory = sqlite3.Row
    con.execute("""CREATE TABLE telegram_codex_messages (
        source TEXT NOT NULL, message_id INTEGER NOT NULL, text TEXT NOT NULL, reply_to TEXT,
        state TEXT NOT NULL DEFAULT 'queued', card_id INTEGER, turn_id TEXT, answer TEXT,
        delivered_parts INTEGER NOT NULL DEFAULT 0, created REAL NOT NULL,
        PRIMARY KEY(source, message_id))""")
    cards.ensure_schema(con)
    return con


def prepare_cli_db(path):
    con = sqlite3.connect(path)
    con.row_factory = sqlite3.Row
    con.execute("""CREATE TABLE telegram_codex_messages (
        source TEXT NOT NULL, message_id INTEGER NOT NULL, text TEXT NOT NULL, reply_to TEXT,
        state TEXT NOT NULL DEFAULT 'queued', card_id INTEGER, turn_id TEXT, answer TEXT,
        delivered_parts INTEGER NOT NULL DEFAULT 0, created REAL NOT NULL,
        PRIMARY KEY(source, message_id))""")
    cards.ensure_schema(con)
    cards.register_receiver(con, "private-chat")
    con.commit()
    con.close()


def run_cli(db_path, *args):
    output = StringIO()
    argv = [str(Path(cards.__file__)), "--db", str(db_path), "--source", "private-chat", *args]
    with patch.object(cards.sys, "argv", argv), redirect_stdout(output):
        cards.main()
    return json.loads(output.getvalue())


def add_card(con, key, *, text=None, source="private-chat", message_id=100, labels=None):
    text = text or f"Card body {key}"
    con.execute("""INSERT INTO telegram_product_review_cards
        (approval_key,source,card_text,delivery,message_id,remote_session,created_hkt)
        VALUES (?,?,?,'sent',?,'fixture','2026-11-24T18:00:00+08:00')""",
        (key, source, text, message_id))
    con.execute("INSERT INTO telegram_review_options VALUES (?,?)",
                (key, json.dumps(labels or list(cards.CHOICES.values()), ensure_ascii=False)))
    return text


def vote(con, key, text, *, message_id, created, reply_to=None, source="private-chat"):
    if reply_to is None:
        reply_to = con.execute("SELECT card_text FROM telegram_product_review_cards WHERE approval_key=?", (key,)).fetchone()[0]
    con.execute("INSERT INTO telegram_codex_messages(source,message_id,text,reply_to,created) VALUES (?,?,?,?,?)",
                (source, message_id, text, reply_to, created))


def approved_fixture(key="MCP-1124-1", *, scope="本次及今后", decision="同意"):
    con = make_db()
    ticket_text = add_card(con, key, message_id=100)
    scope_text = add_card(con, "EXEC-SCOPE-1124", message_id=10,
                          labels=["本次及今后", "仅本次三项", "拒绝"])
    con.execute("INSERT INTO telegram_review_execution(approval_key,spec) VALUES (?,?)",
                (key, json.dumps(SPEC, ensure_ascii=False)))
    vote(con, "EXEC-SCOPE-1124", scope, message_id=11, created=1, reply_to=scope_text)
    vote(con, key, decision, message_id=101, created=2, reply_to=ticket_text)
    con.commit()
    return con


class TelegramReviewExecutorTests(unittest.TestCase):
    def test_scheduled_commit_includes_rationale_from_review_memory(self):
        con = make_db()
        self.addCleanup(con.close)
        cards.ensure_memory_schema(con)
        memory = {'problem_id': 'slow-review', 'context': 'Queue', 'rationale': 'Reduce wait',
                  'prediction': 'Faster reviews', 'metric': 'duration', 'evidence': 'Observed run 42'}
        con.execute("INSERT INTO telegram_review_memory VALUES (?,?)", ('daily-eval-job-1', json.dumps(memory)))
        row = {'approval_key': 'daily-eval-job-1', 'phase': 'waiting', 'spec': json.dumps(SPEC),
               'sha': None, 'card_text': 'Improve review routing'}
        commits = []
        staged = executor.stage_name(row['approval_key'])

        def fake_cmd(*argv, cwd=None, timeout=120):
            if argv[:2] == ('git', 'branch'):
                return staged
            if argv[:3] == ('git', 'log', '-1'):
                return 'previous change'
            if argv[:2] == ('git', 'status'):
                return ' M src/service.js'
            if argv[:3] == ('git', 'add', '-A'):
                return ''
            if argv[:3] == ('git', '-c', 'core.quotepath=false'):
                return 'src/service.js'
            if argv[:2] == ('git', '-c') and 'commit' in argv:
                commits.append(argv)
                return ''
            if argv[:2] == ('git', 'rev-parse'):
                return 'a' * 40
            raise AssertionError(f'unexpected command: {argv}')

        with patch.object(executor, 'scheduled_eval_job', return_value=True), \
             patch.object(executor, 'authorized', return_value=False), \
             patch.object(executor, 'checkout', return_value=(Path('.'), Path('.'))), \
             patch.object(executor, 'stage_name', return_value=staged), \
             patch.object(executor, 'proposal', return_value='Implementation summary'), \
             patch.object(executor, 'codex_model', return_value='gpt-6.1-sol'), \
             patch.object(executor, 'phase'), patch.object(executor, 'cmd', side_effect=fake_cmd):
            executor.advance(con, row, Path('.'))

        self.assertEqual(len(commits), 1)
        commit = '\n'.join(commits[0])
        for expected in ('Problem: slow-review', 'Reason: Reduce wait', 'Expected outcome: Faster reviews',
                         'Measure: duration', 'Evidence: Observed run 42', 'Submitted-by: Codex (gpt-6.1-sol)'):
            self.assertIn(expected, commit)

    def test_review_batch_exposes_execution_scope_and_only_scoped_cards_have_status(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path, review_path = root / "telegram.sqlite", root / "review.json"
            prepare_cli_db(db_path)
            review_path.write_text(json.dumps({"recommendations": [
                {"title": "Scoped", "change": "Change", "impact": "Impact", "execution": SPEC},
                {"title": "Ordinary", "change": "Advice", "impact": "Impact"},
            ]}, ensure_ascii=False), encoding="utf8")
            rows = run_cli(db_path, "send-review", "--batch", "review-1124", "--file", str(review_path))
            self.assertEqual([row["approval_key"] for row in rows], ["review-1124-1", "review-1124-2"])
            self.assertEqual(rows[0]["execution"], {"phase": "waiting", "detail": "", "sha": None})
            self.assertNotIn("execution", rows[1])

            con = sqlite3.connect(db_path)
            card = con.execute("SELECT card_text FROM telegram_product_review_cards WHERE approval_key='review-1124-1'").fetchone()[0]
            spec = json.loads(con.execute("SELECT spec FROM telegram_review_execution WHERE approval_key='review-1124-1'").fetchone()[0])
            ordinary_meta = con.execute("SELECT 1 FROM telegram_review_execution WHERE approval_key='review-1124-2'").fetchone()
            con.close()
            self.assertEqual(spec, {**SPEC, "paths": sorted(SPEC["paths"])})
            for visible in ("zhiyaunhe-ops/browser-ai", "main", "src/service.js", "mcp.yml", "GitHub Actions succeeds"):
                self.assertIn(visible, card)
            self.assertIsNone(ordinary_meta)

    def test_scheduled_eval_routes_scoped_jobs_and_deduplicates_across_slots(self):
        con = make_db()
        self.addCleanup(con.close)
        memory = {'problem_id': 'slow-review', 'context': 'Queue', 'rationale': 'Reduce wait',
                  'prediction': 'Faster', 'metric': 'duration', 'evidence': 'report'}
        scoped = {'title': 'Improve', 'change': 'Change service', 'memory': memory, 'execution': SPEC}
        report = {'recommendations': [scoped, {'title': 'Advice', 'change': 'Discuss',
                                               'memory': {**memory, 'problem_id': 'advice'}}],
                  'observations': []}
        class FixedDatetime(datetime):
            @classmethod
            def now(cls, tz=None):
                return cls(2026, 11, 27, tzinfo=tz)
        with patch.object(cards, 'datetime', FixedDatetime):
            first = cards.submit_eval(con, 'private-chat', 'daily-eval-2026-11-25-21', report)
            replay = cards.submit_eval(con, 'private-chat', 'daily-eval-2026-11-25-21', report)
            second = cards.submit_eval(con, 'private-chat', 'daily-eval-2026-11-26-09', report)
        self.assertEqual((first['recommendations'], first['jobs']), (2, 1))
        self.assertEqual(first['status'], replay['status'])
        self.assertEqual([row['approval_key'] for row in first['status']],
                         [row['approval_key'] for row in second['status']])
        key, advice = [row['approval_key'] for row in first['status']]
        self.assertTrue(executor.authorized(con, key))
        self.assertFalse(executor.authorized(con, advice))
        self.assertTrue(all(row['delivery'] == 'not_applicable' and row['decision'] is None
                            for row in first['status']))
        with patch.object(cards, 'datetime', FixedDatetime), self.assertRaisesRegex(ValueError, 'different submitted review'):
            cards.submit_eval(con, 'private-chat', 'daily-eval-2026-11-25-21',
                              {**report, 'recommendations': []})

    def test_spec_accepts_only_owned_repository_and_bounded_relative_paths(self):
        normalized = executor.normalize_spec({**SPEC, "paths": ["z.js", "a.js", "a.js"]})
        self.assertEqual(normalized["paths"], ["a.js", "z.js"])
        for unsafe in (
            {**SPEC, "repository": "somebody-else/browser-ai"},
            {**SPEC, "paths": ["../outside.py"]},
            {**SPEC, "paths": ["src/../../outside.py"]},
            {**SPEC, "paths": [".git/config"]},
            {**SPEC, "paths": ["-option"]},
            {**SPEC, "paths": ["src\\file.py"]},
            {**SPEC, "branch": "feature/../main"},
        ):
            with self.subTest(spec=unsafe):
                with self.assertRaises(ValueError):
                    executor.normalize_spec(unsafe)

    def test_approval_requires_sent_ticket_and_same_source_owner_scope(self):
        con = approved_fixture()
        self.addCleanup(con.close)
        self.assertTrue(executor.approved(con, "MCP-1124-1"))

        # A plain-text approval for an old review card cannot authorize execution.
        legacy_text = add_card(con, "LEGACY-1", message_id=200)
        vote(con, "LEGACY-1", "同意", message_id=201, created=3, reply_to=legacy_text)
        self.assertFalse(executor.approved(con, "LEGACY-1"))

        # A matching decision on a different source cannot stand in for the owner's private-source vote.
        other = add_card(con, "MCP-OTHER", source="group-chat", message_id=300)
        con.execute("INSERT INTO telegram_review_execution(approval_key,spec) VALUES (?,?)",
                    ("MCP-OTHER", json.dumps(SPEC)))
        vote(con, "MCP-OTHER", "同意", message_id=301, created=4, reply_to=other, source="group-chat")
        self.assertFalse(executor.approved(con, "MCP-OTHER"))

        # An unsent card or missing owner decision does not pass the gate.
        add_card(con, "UNSENT", source="private-chat", message_id=400)
        con.execute("UPDATE telegram_product_review_cards SET delivery='queued' WHERE approval_key='UNSENT'")
        con.execute("INSERT INTO telegram_review_execution(approval_key,spec) VALUES (?,?)",
                    ("UNSENT", json.dumps(SPEC)))
        self.assertFalse(executor.approved(con, "UNSENT"))

    def test_latest_defer_withdraws_approval_until_newer_agreement(self):
        con = approved_fixture()
        self.addCleanup(con.close)
        ticket = con.execute("SELECT card_text FROM telegram_product_review_cards WHERE approval_key='MCP-1124-1'").fetchone()[0]
        vote(con, "MCP-1124-1", "暂缓", message_id=102, created=3, reply_to=ticket)
        self.assertFalse(executor.approved(con, "MCP-1124-1"))
        vote(con, "MCP-1124-1", "同意", message_id=103, created=4, reply_to=ticket)
        self.assertTrue(executor.approved(con, "MCP-1124-1"))

    def test_one_time_scope_is_limited_to_the_three_named_cards(self):
        con = approved_fixture(key="MCP-1124-1", scope="仅本次三项")
        self.addCleanup(con.close)
        self.assertTrue(executor.approved(con, "MCP-1124-1"))

        other_text = add_card(con, "MCP-NEW", message_id=500)
        con.execute("INSERT INTO telegram_review_execution(approval_key,spec) VALUES (?,?)",
                    ("MCP-NEW", json.dumps(SPEC)))
        vote(con, "MCP-NEW", "同意", message_id=501, created=3, reply_to=other_text)
        self.assertFalse(executor.approved(con, "MCP-NEW"))

    def test_unchanged_proposal_requires_review_and_staging_restart_reuses_candidate(self):
        con = approved_fixture()
        self.addCleanup(con.close)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            directory, repo = root / "stage", root / "repo"
            directory.mkdir()
            repo.mkdir()
            key = "MCP-1124-1"
            row = con.execute("""SELECT e.*,c.card_text FROM telegram_review_execution e
                JOIN telegram_product_review_cards c USING(approval_key) WHERE e.approval_key=?""", (key,)).fetchone()
            with patch.object(executor, "checkout", return_value=(directory, repo)), \
                    patch.object(executor, "proposal", return_value="No files changed"), \
                    patch.object(executor, "cmd", side_effect=[executor.stage_name(key), "older commit", ""]) as cmd:
                executor.advance(con, row, root)
                self.assertFalse(any("commit" in call.args for call in cmd.call_args_list))
            saved = con.execute("SELECT phase,sha FROM telegram_review_execution WHERE approval_key=?", (key,)).fetchone()
            self.assertEqual(tuple(saved), ("needs_verification", None))

            head = "a" * 40
            con.execute("UPDATE telegram_review_execution SET phase='staging',sha=? WHERE approval_key=?", (head, key))
            con.commit()
            resumed = con.execute("""SELECT e.*,c.card_text FROM telegram_review_execution e
                JOIN telegram_product_review_cards c USING(approval_key) WHERE e.approval_key=?""", (key,)).fetchone()
            with patch.object(executor, "checkout", return_value=(directory, repo)), \
                    patch.object(executor, "proposal", side_effect=AssertionError("restart must reuse staged state")), \
                    patch.object(executor, "approved", return_value=True), \
                    patch.object(executor, "check_target", return_value=head), \
                    patch.object(executor, "cmd", return_value="") as cmd:
                executor.advance(con, resumed, root)
                self.assertIn(("git", "push", "origin", f"{head}:refs/heads/{executor.stage_name(key)}"),
                              [call.args[:4] for call in cmd.call_args_list])
            self.assertEqual(con.execute("SELECT phase FROM telegram_review_execution WHERE approval_key=?", (key,)).fetchone()[0], "testing")

    def test_actions_result_for_another_sha_is_ignored_and_exact_success_is_verified_before_publish(self):
        con = approved_fixture()
        self.addCleanup(con.close)
        key, head = "MCP-1124-1", "b" * 40
        con.execute("UPDATE telegram_review_execution SET phase='testing',sha=?,updated=? WHERE approval_key=?",
                    (head, time.time(), key))
        con.commit()
        row = con.execute("""SELECT e.*,c.card_text FROM telegram_review_execution e
            JOIN telegram_product_review_cards c USING(approval_key) WHERE e.approval_key=?""", (key,)).fetchone()
        def staged_ref(*args, **_kwargs):
            if args[:2] == ("git", "rev-parse") and len(args) > 2 and args[2] == "FETCH_HEAD":
                return head
            return ""

        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(executor, "checkout", return_value=(Path(tmp), Path(tmp))), \
                    patch.object(executor, "gh_json", return_value=[{
                        "headSha": "c" * 40, "status": "completed", "conclusion": "success", "url": "https://actions.example/other",
                    }]), patch.object(executor, "check_target") as check_target, \
                    patch.object(executor, "cmd", side_effect=staged_ref) as cmd:
                executor.advance(con, row, Path(tmp))
                self.assertEqual(con.execute("SELECT phase FROM telegram_review_execution WHERE approval_key=?", (key,)).fetchone()[0], "testing")
                check_target.assert_not_called()
                self.assertEqual(cmd.call_args_list[0].args[:3], ("git", "fetch", "origin"))

            with patch.object(executor, "checkout", return_value=(Path(tmp), Path(tmp))), \
                    patch.object(executor, "gh_json", return_value=[{
                        "headSha": head, "status": "completed", "conclusion": "success", "url": "https://actions.example/exact",
                    }]), patch.object(executor, "check_target", return_value=head) as check_target, \
                    patch.object(executor, "cmd", side_effect=lambda *args, **kwargs:
                        head if args[:3] == ("git", "rev-parse", "FETCH_HEAD") else
                        (head + "\trefs/heads/main\n" if args[:2] == ("git", "ls-remote") else "")) as cmd:
                executor.advance(con, row, Path(tmp))
                check_target.assert_called_once()
                self.assertEqual(cmd.call_args.args[:3], ("git", "ls-remote", "origin"))
            result = con.execute("SELECT phase,detail,sha FROM telegram_review_execution WHERE approval_key=?", (key,)).fetchone()
            self.assertEqual(tuple(result), ("published", "https://actions.example/exact", head))

    def test_vote_is_rechecked_after_successful_actions_before_target_publish(self):
        con = approved_fixture()
        self.addCleanup(con.close)
        key, head = "MCP-1124-1", "d" * 40
        con.execute("UPDATE telegram_review_execution SET phase='testing',sha=?,updated=? WHERE approval_key=?",
                    (head, time.time(), key))
        con.commit()
        row = con.execute("""SELECT e.*,c.card_text FROM telegram_review_execution e
            JOIN telegram_product_review_cards c USING(approval_key) WHERE e.approval_key=?""", (key,)).fetchone()

        def withdraw_then_return(*_args):
            card = con.execute("SELECT card_text FROM telegram_product_review_cards WHERE approval_key=?", (key,)).fetchone()[0]
            vote(con, key, "暂缓", message_id=102, created=3, reply_to=card)
            con.commit()
            return [{"headSha": head, "status": "completed", "conclusion": "success", "url": "https://actions.example/exact"}]

        def staged_ref(*args, **_kwargs):
            if args[:2] == ("git", "rev-parse") and len(args) > 2 and args[2] == "FETCH_HEAD":
                return head
            return ""

        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(executor, "checkout", return_value=(Path(tmp), Path(tmp))), \
                patch.object(executor, "gh_json", side_effect=withdraw_then_return), \
                patch.object(executor, "check_target") as check_target, \
                patch.object(executor, "cmd", side_effect=staged_ref) as cmd:
            executor.advance(con, row, Path(tmp))
            check_target.assert_not_called()
            self.assertEqual(cmd.call_args_list[0].args[:3], ("git", "fetch", "origin"))
        self.assertEqual(con.execute("SELECT phase FROM telegram_review_execution WHERE approval_key=?", (key,)).fetchone()[0], "testing")

    def test_proposal_cannot_write_a_file_outside_approved_path_list(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory, repo = Path(tmp) / "stage", Path(tmp) / "repo"
            directory.mkdir()
            repo.mkdir()
            allowed = repo / "src" / "safe.js"
            allowed.parent.mkdir()
            allowed.write_text("original", encoding="utf8")
            (directory / "proposal.json").write_text(json.dumps({
                "blocked": False, "summary": "attempt out-of-scope file",
                "files": [{"path": "README.md", "content": "not approved"}],
            }), encoding="utf8")
            with self.assertRaisesRegex(ValueError, "outside the approved changes"):
                executor.proposal(directory, repo, "MCP-1124-1", {**SPEC, "paths": ["src/safe.js"]}, "change")
            self.assertFalse((repo / "README.md").exists())
            self.assertEqual(allowed.read_text(encoding="utf8"), "original")


if __name__ == "__main__":
    unittest.main()
