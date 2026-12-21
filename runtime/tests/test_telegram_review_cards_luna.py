from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timezone
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import telegram_review_cards as cards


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


def run_cli(db_path, *args, source="private-chat"):
    output = StringIO()
    argv = [str(Path(cards.__file__)), "--db", str(db_path), "--source", source, *args]
    with patch.object(cards.sys, "argv", argv), redirect_stdout(output):
        cards.main()
    return json.loads(output.getvalue())


class TelegramReviewCardTests(unittest.TestCase):
    def setUp(self):
        self.con = sqlite3.connect(":memory:")
        self.con.row_factory = sqlite3.Row
        self.con.execute("""CREATE TABLE telegram_codex_messages (
            source TEXT NOT NULL, message_id INTEGER NOT NULL, text TEXT NOT NULL, reply_to TEXT,
            state TEXT NOT NULL DEFAULT 'queued', card_id INTEGER, turn_id TEXT, answer TEXT,
            delivered_parts INTEGER NOT NULL DEFAULT 0, created REAL NOT NULL,
            PRIMARY KEY(source, message_id))""")
        cards.ensure_schema(self.con)
        self.insert_card("MCP-1", "proposal text", 53)

    def tearDown(self):
        self.con.close()

    def insert_card(self, key, text, message_id, *, source="private-chat", delivery="sent"):
        self.con.execute("""INSERT INTO telegram_product_review_cards
            (approval_key,source,card_text,delivery,message_id,receipt_json,remote_session,created_hkt)
            VALUES (?,?,?,?,?,NULL,'session-fixture','2026-11-24T18:00:00+08:00')""",
            (key, source, text, delivery, message_id))

    def insert_text_vote(self, message_id, text, *, reply_to=None, created=200):
        self.con.execute("""INSERT INTO telegram_codex_messages(source,message_id,text,reply_to,created)
            VALUES ('private-chat',?,?,?,?)""", (message_id, text, reply_to, created))

    def current_decision(self, key="MCP-1"):
        return self.con.execute("""SELECT decision FROM telegram_product_review_status
            WHERE approval_key=?""", (key,)).fetchone()[0]

    def test_render_card_places_three_short_callback_buttons_in_inline_keyboard(self):
        text = "Suggestion body\n\n请回复本条消息，发送「同意」「暂缓」或「拒绝」。也可直接发送编号和决定，例如「MCP-1 暂缓」。本次回复只登记决定，实施另行安排。"
        rendered = cards.render_card("MCP-1", text)

        self.assertEqual(rendered["reply_markup"].keys(), {"inline_keyboard"})
        keyboard = rendered["reply_markup"]["inline_keyboard"]
        self.assertEqual(len(keyboard), 1)
        self.assertEqual([button["callback_data"] for button in keyboard[0]], list(cards.CHOICES))
        self.assertTrue(all(len(button["callback_data"].encode("utf-8")) <= 64 for button in keyboard[0]))
        self.assertEqual([button["text"].lstrip("✓ ") for button in keyboard[0]], list(cards.CHOICES.values()))
        self.assertIn("Suggestion body", rendered["text"])
        self.assertNotIn("也可直接发送编号", rendered["text"])

    def test_custom_option_count_and_callback_routes_cover_two_through_nine_choices(self):
        for count in range(2, 10):
            key = f"CUSTOM-{count}"
            message_id = 100 + count
            labels = [f"Option {i}" for i in range(count)]
            self.insert_card(key, f"Proposal {count}", message_id)
            self.con.execute("INSERT INTO telegram_review_options VALUES (?,?)",
                             (key, json.dumps(labels, ensure_ascii=False)))
            rendered = cards.render_card(key, f"Proposal {count}", labels=labels)
            buttons = [button for row in rendered["reply_markup"]["inline_keyboard"] for button in row]
            self.assertEqual([button["callback_data"] for button in buttons],
                             [f"review:opt:{i}" for i in range(count)])
            self.assertLessEqual(max(map(len, rendered["reply_markup"]["inline_keyboard"])), 3)
            self.assertTrue(all(len(button["callback_data"].encode("utf-8")) <= 64 for button in buttons))
            for index, label in enumerate(labels):
                self.assertEqual(cards.record_click(self.con, "private-chat", message_id,
                    f"cb-{count}-{index}", f"review:opt:{index}"), label)
            self.assertEqual(self.con.execute("SELECT decision FROM telegram_product_review_status WHERE approval_key=?",
                             (key,)).fetchone()[0], labels[-1])

    def test_custom_option_validation_rejects_invalid_labels_and_more_than_nine_options(self):
        for labels in ([], [""], ["same", "same"], ["pending"], [f"Choice {i}" for i in range(10)], list(range(10))):
            with self.subTest(labels=labels):
                with self.assertRaises(ValueError):
                    cards.choices(labels)
        long_label = "x" * 49
        self.assertIn(long_label, cards.choices([long_label]).values())
        self.assertIn(long_label, [button["text"] for row in cards.render_card("long-label", "Body", labels=[long_label])
                                  ["reply_markup"]["inline_keyboard"] for button in row])
        with self.assertRaisesRegex(ValueError, "shorten the card text"):
            cards.enqueue(self.con, "private-chat", "too-long", "Title", "body " + "x" * 5000, None, "")

    def test_replacement_preserves_legacy_force_reply_choices_and_uses_new_message_for_callbacks(self):
        # Old 53/54/55 cards have ForceReply receipts and are replaced with editable buttons.
        cards.save_delivery(self.con, "private-chat", "MCP-1", "pending",
                            {"message_id": 53, "legacy_force_reply": True, "force_reply": {"force_reply": True}})
        self.con.commit()
        self.assertEqual(self.con.execute("SELECT delivery FROM telegram_product_review_cards").fetchone()[0], "sent")

        cards.queue_replacement(self.con, "MCP-1", 53)
        self.insert_text_vote(54, "暂缓", reply_to="proposal text", created=200)
        self.assertEqual(self.current_decision(), "暂缓", "a reply to the original ForceReply message still counts")
        replacement = cards.claim_outgoing(self.con, "private-chat")
        self.assertEqual(replacement["approval_key"], "MCP-1")
        cards.save_delivery(self.con, "private-chat", "MCP-1", replacement["decision"],
                            {"message_id": 56, "reply_markup": cards.render_card("MCP-1", replacement["card_text"])["reply_markup"]})
        self.con.commit()
        self.assertEqual(self.con.execute("SELECT message_id FROM telegram_product_review_cards").fetchone()[0], 56)
        self.assertEqual(self.current_decision(), "暂缓")

        self.assertEqual(cards.record_click(self.con, "private-chat", 56, "new-card-click", "review:approve"), "同意")
        self.assertIsNone(cards.record_click(self.con, "private-chat", 53, "old-card-click", "review:reject"))

    def test_send_cli_retries_same_key_and_rejects_conflicting_content(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "telegram.sqlite"
            prepare_cli_db(db_path)
            args = ("send", "--key", "single-1", "--title", "Title", "--body", "Body")
            first = run_cli(db_path, *args)
            retry = run_cli(db_path, *args)
            self.assertEqual(first, retry)
            self.assertEqual(len(first), 1)
            self.assertEqual(first[0]["approval_key"], "single-1")
            self.assertEqual(first[0]["delivery"], "queued")

            with self.assertRaises(ValueError) as raised:
                run_cli(db_path, "send", "--key", "single-1", "--title", "Changed", "--body", "Body")
            self.assertIn("different card", str(raised.exception))
            con = sqlite3.connect(db_path)
            row = con.execute("SELECT card_text,delivery FROM telegram_product_review_cards WHERE approval_key='single-1'").fetchone()
            count = con.execute("SELECT COUNT(*) FROM telegram_product_review_cards").fetchone()[0]
            con.close()
            self.assertEqual(row, ("Title\n\nBody\n\n审批编号 single-1", "queued"))
            self.assertEqual(count, 1)

    def test_raw_recommendations_batch_is_idempotent_and_invalid_batch_rolls_back(self):
        review = {"recommendations": [
            {"title": "First", "change": "Change A", "impact": "Impact A"},
            {"title": "Second", "change": "Change B", "impact": "Impact B"},
        ]}
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            db_path, review_path = root / "telegram.sqlite", root / "review.json"
            prepare_cli_db(db_path)
            review_path.write_text(json.dumps(review, ensure_ascii=False), encoding="utf-8")
            args = ("send-review", "--batch", "review-2026-11", "--file", str(review_path))
            first = run_cli(db_path, *args)
            retry = run_cli(db_path, *args)
            self.assertEqual(first, retry)
            self.assertEqual([row["approval_key"] for row in first], ["review-2026-11-1", "review-2026-11-2"])

            broken_path = root / "broken.json"
            broken_path.write_text(json.dumps({"recommendations": [
                {"title": "Valid first", "change": "Queued before error"},
                {"title": "Missing change"},
            ]}, ensure_ascii=False), encoding="utf-8")
            with self.assertRaises(ValueError):
                run_cli(db_path, "send-review", "--batch", "rollback-batch", "--file", str(broken_path))
            con = sqlite3.connect(db_path)
            rows = con.execute("SELECT approval_key FROM telegram_product_review_cards ORDER BY approval_key").fetchall()
            con.close()
            self.assertEqual(rows, [("review-2026-11-1",), ("review-2026-11-2",)])

    def test_memory_linking_history_filter_replay_and_batch_rollback(self):
        memory = {"problem_id": "slow-review", "context": "Queue grows",
                  "rationale": "Reduce delay", "prediction": "Faster reviews",
                  "metric": "Median hours", "evidence": "November report"}
        other = {**memory, "problem_id": "missing-context", "context": "Incomplete reports"}
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            db_path, review_path = root / "telegram.sqlite", root / "review.json"
            prepare_cli_db(db_path)
            report = {"recommendations": [
                {"title": "First", "change": "Change A", "memory": memory},
                {"title": "Second", "change": "Change B", "memory": other},
            ]}
            review_path.write_text(json.dumps(report), encoding="utf-8")
            args = ("send-review", "--batch", "memory", "--file", str(review_path))
            first = run_cli(db_path, *args)
            self.assertEqual(first, run_cli(db_path, *args))
            history = run_cli(db_path, "history")
            self.assertEqual(history["source"], "private-chat")
            problems = {row["problem_id"]: row["attempts"] for row in history["problems"]}
            self.assertEqual(set(problems), {"slow-review", "missing-context"})
            attempt = problems["slow-review"][0]
            self.assertEqual(attempt["approval_key"], "memory-1")
            self.assertEqual(attempt["memory"], memory)
            self.assertEqual(attempt["decision"], "pending")
            filtered = run_cli(db_path, "history", "--problem-id", "slow-review")
            self.assertEqual([row["problem_id"] for row in filtered["problems"]], ["slow-review"])

            report["recommendations"][1]["memory"] = {**other, "metric": 42}
            review_path.write_text(json.dumps(report), encoding="utf-8")
            with self.assertRaises(ValueError):
                run_cli(db_path, "send-review", "--batch", "invalid-memory", "--file", str(review_path))
            con = sqlite3.connect(db_path)
            self.assertEqual(con.execute("SELECT count(*) FROM telegram_product_review_cards WHERE approval_key LIKE 'invalid-memory-%'").fetchone()[0], 0)
            con.close()

    def test_legacy_link_memory_and_history_are_scoped_to_source(self):
        memory = {"problem_id": "legacy-problem", "context": "Old card",
                  "rationale": "Keep history", "prediction": "Traceable",
                  "metric": "Count", "evidence": "Original review"}
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            db_path, memory_path = root / "telegram.sqlite", root / "memory.json"
            prepare_cli_db(db_path)
            con = sqlite3.connect(db_path)
            cards.register_receiver(con, "other-chat")
            con.commit()
            con.close()
            run_cli(db_path, "send", "--key", "old", "--title", "Old", "--body", "Proposal")
            run_cli(db_path, "send", "--key", "other", "--title", "Other", "--body", "Proposal", source="other-chat")
            memory_path.write_text(json.dumps(memory), encoding="utf-8")
            args = ("link-memory", "--key", "old", "--file", str(memory_path))
            run_cli(db_path, *args)
            run_cli(db_path, *args)
            history = run_cli(db_path, "history")
            self.assertEqual(history["problems"][0]["attempts"][0]["memory"], memory)
            self.assertEqual(run_cli(db_path, "history", source="other-chat")["problems"], [])
            with self.assertRaises(ValueError):
                run_cli(db_path, *args, source="other-chat")

    def test_history_uses_actual_decision_and_execution_receipt(self):
        memory = {"problem_id": "receipt-problem", "context": "Before",
                  "rationale": "Reason", "prediction": "After", "metric": "Rate", "evidence": "Report"}
        spec = {"repository": "zhiyaunhe-ops/project", "branch": "main", "paths": ["src/app.py"],
                "workflow": "ci.yml", "acceptance": "CI passes"}
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            db_path, review_path = root / "telegram.sqlite", root / "review.json"
            prepare_cli_db(db_path)
            review_path.write_text(json.dumps({"recommendations": [
                {"title": "Execute", "change": "Update", "memory": memory, "execution": spec}
            ]}), encoding="utf-8")
            run_cli(db_path, "send-review", "--batch", "receipt", "--file", str(review_path))
            con = sqlite3.connect(db_path)
            con.row_factory = sqlite3.Row
            self.assertEqual(cards.claim_outgoing(con, "private-chat")["approval_key"], "receipt-1")
            cards.save_delivery(con, "private-chat", "receipt-1", "pending", {"message_id": 99})
            cards.record_click(con, "private-chat", 99, "receipt-click", "review:approve")
            published = datetime(2025, 11, 24, 8, 0, tzinfo=timezone.utc)
            con.execute("UPDATE telegram_review_execution SET phase='published',detail=?,sha=?,updated=? WHERE approval_key=?",
                        ("CI passed", "abc123", published.timestamp(), "receipt-1"))
            con.commit()
            con.close()
            attempt = run_cli(db_path, "history", "--problem-id", "receipt-problem")["problems"][0]["attempts"][0]
            self.assertEqual((attempt["delivery"], attempt["message_id"], attempt["decision"]), ("sent", 99, "同意"))
            execution = attempt["execution"]
            self.assertEqual((execution["phase"], execution["detail"], execution["sha"]), ("published", "CI passed", "abc123"))
            self.assertEqual(execution["spec"], spec)
            self.assertEqual(datetime.fromisoformat(execution["published_at"]), published)

    def test_observations_preserve_distinct_outcomes_revisions_and_replay(self):
        memory = {"problem_id": "observed-problem", "context": "Before", "rationale": "Reason",
                  "prediction": "After", "metric": "Rate", "evidence": "Baseline"}
        spec = {"repository": "zhiyaunhe-ops/project", "branch": "main", "paths": ["src/app.py"],
                "workflow": "ci.yml", "acceptance": "CI passes"}
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            db_path, review_path = root / "telegram.sqlite", root / "review.json"
            prepare_cli_db(db_path)
            report = {"recommendations": [{"title": "Execute", "change": "Update", "memory": memory,
                                           "execution": spec}]}
            review_path.write_text(json.dumps(report), encoding="utf-8")
            run_cli(db_path, "send-review", "--batch", "observe", "--file", str(review_path))
            con = sqlite3.connect(db_path)
            published = datetime(2025, 11, 24, 8, 0, tzinfo=timezone.utc)
            con.execute("UPDATE telegram_review_execution SET phase='published',sha=?,updated=? WHERE approval_key=?",
                        ("abc123", published.timestamp(), "observe-1"))
            con.commit()
            con.close()
            base = {"approval_key": "observe-1", "version": "abc123", "evidence": "Daily report"}
            unknown = {**base, "day": "2025-11-25", "eligible": None, "affected": None, "finding": "unknown"}
            no_sample = {**base, "day": "2025-11-26", "eligible": 0, "affected": 0, "finding": "no_sample"}
            outcomes = [{**base, "day": f"2025-11-{day}", "eligible": 10, "affected": 5, "finding": finding,
                         "baseline": {"eligible": 10, "affected": baseline, "evidence": "Baseline report"}}
                        for day, finding, baseline in ((27, "improved", 8), (28, "unchanged", 5), (29, "regressed", 2))]
            observations = [unknown, no_sample, *outcomes]
            observe_path = root / "observations.json"
            observe_path.write_text(json.dumps({"observations": observations}), encoding="utf-8")
            args = ("observe-review", "--file", str(observe_path))
            run_cli(db_path, *args)
            run_cli(db_path, *args)
            revised = {**unknown, "eligible": 10, "affected": 5, "finding": "observed"}
            # A later review can carry an observation for an earlier recommendation.
            report = {"recommendations": [{"title": "Next", "change": "Continue"}], "observations": [revised]}
            review_path.write_text(json.dumps(report), encoding="utf-8")
            run_cli(db_path, "send-review", "--batch", "next", "--file", str(review_path))
            run_cli(db_path, *args)  # An earlier retry must not undo the revision.
            attempt = run_cli(db_path, "history", "--problem-id", "observed-problem")["problems"][0]["attempts"][0]
            recorded = {row["day"]: row for row in attempt["observations"]}
            self.assertEqual([recorded[f"2025-11-{day}"]["finding"] for day in range(25, 30)],
                             ["observed", "no_sample", "improved", "unchanged", "regressed"])
            self.assertEqual(recorded["2025-11-25"]["prior_revisions"][0]["finding"], "unknown")
            self.assertEqual(len(recorded["2025-11-25"]["prior_revisions"]), 1)
            self.assertEqual(recorded["2025-11-27"]["version"], "abc123")
            self.assertEqual((recorded["2025-11-27"]["eligible"], recorded["2025-11-27"]["affected"]), (10, 5))

            conflict = {**outcomes[0], "finding": "regressed"}
            observe_path.write_text(json.dumps({"observations": [conflict]}), encoding="utf-8")
            with self.assertRaises(ValueError):
                run_cli(db_path, *args)

    def test_custom_option_cli_sends_and_routes_two_through_nine_labels(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "telegram.sqlite"
            prepare_cli_db(db_path)
            con = sqlite3.connect(db_path)
            con.row_factory = sqlite3.Row
            for count in range(2, 10):
                key = f"cli-options-{count}"
                labels = [f"Choice {index}" for index in range(count)]
                args = ("send", "--key", key, "--title", "Options", "--body", "Choose one", "--options", *labels)
                queued = run_cli(db_path, *args)
                self.assertEqual(queued[0]["approval_key"], key)
                for index, label in enumerate(labels):
                    card = cards.claim_outgoing(con, "private-chat")
                    self.assertEqual(card["approval_key"], key)
                    message_id = 500 + count
                    cards.save_delivery(con, "private-chat", key, "pending", {"message_id": message_id})
                    con.commit()
                    result = cards.record_click(con, "private-chat", message_id, f"{key}-{index}",
                                                f"review:opt:{index}")
                    self.assertEqual(result, label)
                    con.commit()
                    # Only send one message for this card; later labels test callback routing on the same card.
                    break
                for index, label in enumerate(labels[1:], 1):
                    result = cards.record_click(con, "private-chat", 500 + count, f"{key}-{index}",
                                                f"review:opt:{index}")
                    self.assertEqual(result, label)
                    con.commit()
            con.close()

    def test_callback_id_is_idempotent_and_bound_to_source_message_and_choice(self):
        with patch.object(cards.time, "time", side_effect=[100, 300, 400]):
            self.assertEqual(cards.record_click(self.con, "private-chat", 53, "cb-1", "review:approve"), "同意")
            self.assertEqual(cards.record_click(self.con, "private-chat", 53, "cb-1", "review:approve"), "同意")
            # Reusing an ID with different data cannot replace the original accepted callback.
            self.assertIsNone(cards.record_click(self.con, "private-chat", 53, "cb-1", "review:reject"))
            self.assertIsNone(cards.record_click(self.con, "other-chat", 53, "cb-2", "review:reject"))
            self.assertIsNone(cards.record_click(self.con, "private-chat", 99, "cb-3", "review:reject"))
            self.assertIsNone(cards.record_click(self.con, "private-chat", 53, "cb-4", "review:unknown"))
        rows = self.con.execute("SELECT callback_id,approval_key,decision FROM telegram_product_review_clicks ORDER BY callback_id").fetchall()
        self.assertEqual([tuple(row) for row in rows], [("cb-1", "MCP-1", "同意")])
        self.assertEqual(self.current_decision(), "同意")

    def test_latest_text_or_button_decision_wins_and_legacy_match_forms_remain_readable(self):
        self.insert_text_vote(54, "暂缓", reply_to="proposal text", created=200)
        self.assertEqual(self.current_decision(), "暂缓", "quoted-reply matching keeps the existing choice")

        # The older click does not outrank a later legacy text decision.
        with patch.object(cards.time, "time", return_value=100):
            self.assertEqual(cards.record_click(self.con, "private-chat", 53, "cb-old", "review:approve"), "暂缓")
        self.assertEqual(self.current_decision(), "暂缓")

        with patch.object(cards.time, "time", return_value=300):
            self.assertEqual(cards.record_click(self.con, "private-chat", 53, "cb-new", "review:approve"), "同意")
        self.assertEqual(self.current_decision(), "同意", "newer callback choice outranks older text")

        self.insert_text_vote(55, "MCP-1 拒绝", created=400)
        self.assertEqual(self.current_decision(), "拒绝", "key-prefixed text choice remains supported and latest")

    def test_pending_cards_tracks_rendered_decision_and_renders_changed_choice_again(self):
        rows = cards.pending_cards(self.con, "private-chat")
        self.assertEqual([(row["approval_key"], row["decision"], row["message_id"]) for row in rows],
                         [("MCP-1", "pending", 53)])

        receipt = {"message_id": 53, "text": "updated card", "reply_markup": {"inline_keyboard": []}}
        cards.mark_rendered(self.con, "private-chat", 53, "pending", receipt)
        self.assertEqual(cards.pending_cards(self.con, "private-chat"), [])
        self.assertEqual(json.loads(self.con.execute("SELECT receipt_json FROM telegram_product_review_display").fetchone()[0]), receipt)

        self.assertEqual(cards.record_click(self.con, "private-chat", 53, "cb-approve", "review:approve"), "同意")
        changed = cards.pending_cards(self.con, "private-chat")
        self.assertEqual([(row["approval_key"], row["decision"]) for row in changed], [("MCP-1", "同意")])
        cards.mark_rendered(self.con, "private-chat", 53, "同意", {"message_id": 53})
        self.assertEqual(cards.pending_cards(self.con, "private-chat"), [])

    def test_schema_migration_preserves_existing_text_vote_view(self):
        self.insert_text_vote(54, "MCP-1 同意", created=100)
        self.con.execute("DROP VIEW telegram_product_review_status")
        self.con.execute("""CREATE VIEW telegram_product_review_status AS
            WITH matched AS (
                SELECT c.approval_key,m.message_id AS reply_message_id,
                    CASE WHEN trim(m.text) IN ('同意',c.approval_key||' 同意') THEN '同意'
                         WHEN trim(m.text) IN ('暂缓',c.approval_key||' 暂缓') THEN '暂缓'
                         WHEN trim(m.text) IN ('拒绝',c.approval_key||' 拒绝') THEN '拒绝' END AS decision
                FROM telegram_product_review_cards c
                JOIN telegram_codex_messages m ON c.source=m.source AND m.message_id>c.message_id
                WHERE c.delivery='sent' AND (
                    (m.reply_to=c.card_text AND trim(m.text) IN ('同意','暂缓','拒绝'))
                    OR trim(m.text) IN (c.approval_key||' 同意',c.approval_key||' 暂缓',c.approval_key||' 拒绝'))
            ), last_vote AS (
                SELECT approval_key,decision,reply_message_id,
                       row_number() OVER (PARTITION BY approval_key ORDER BY reply_message_id DESC) AS position
                FROM matched
            )
            SELECT c.approval_key,c.delivery,c.message_id,coalesce(v.decision,'pending') AS decision,v.reply_message_id
            FROM telegram_product_review_cards c
            LEFT JOIN last_vote v ON v.approval_key=c.approval_key AND v.position=1""")
        cards.ensure_schema(self.con)
        self.assertEqual(self.current_decision(), "同意")
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM telegram_product_review_clicks").fetchone()[0], 0)


if __name__ == "__main__":
    unittest.main()
