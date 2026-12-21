"""Multi-harness wake router, delivery journal, and hard Pass Limit circuit breaker.

Design adapted from Agent HUD's cross-harness messaging discipline:
- Capability table per harness (explicitly declares what each harness can do).
- Journal-first delivery: record SHA-256 fingerprint + `uncertain` BEFORE sending
  any bytes; never blindly retry uncertain deliveries.
- Hard Pass Limit per item: stop autonomous ping-pong loops after N consecutive
  auto-wakes and surface them as `held` in the HUD until a human releases/resets.
"""

from __future__ import annotations

from contextlib import closing, contextmanager
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid

DEFAULT_PASS_LIMIT = 3
FINGERPRINT_TTL_SECONDS = 7 * 86400

HARNESS_ABILITIES = {
    "codex": {
        "id": "codex",
        "label": "Codex",
        "role": "Supervisor",
        "color": "#60a5fa",
        "light_color": "#2563eb",
        "wake_idle": True,
        "queue": True,
        "steer": False,
        "start_session": False,
        "transport": "codex queue --thread <id> --resume",
    },
    "yoncode": {
        "id": "yoncode",
        "label": "YonCode",
        "role": "Worker",
        "color": "#2dd4bf",
        "light_color": "#0d9488",
        "wake_idle": False,
        "queue": False,
        "steer": False,
        "start_session": False,
        "transport": "DSH Toolkit ledger dispatch (bridge.py); direct HUD wake is unsupported",
    },
    "antigravity": {
        "id": "antigravity",
        "label": "Antigravity",
        "role": "Peer / Supervisor",
        "color": "#c084fc",
        "light_color": "#9333ea",
        "wake_idle": False,
        "queue": False,
        "steer": False,
        "start_session": True,
        "transport": "ConversationService/CreateConversation",
    },
    "dsh": {
        "id": "dsh",
        "label": "DeepSeek Harness",
        "role": "Transport / Peer",
        "color": "#fb923c",
        "light_color": "#ea580c",
        "wake_idle": False,
        "queue": False,
        "steer": False,
        "start_session": False,
        "transport": "dsh-yonclaw-tasks plugin",
    },
}

LEGACY_SAMPLE_COUNT_HOLD = "连续自动接力已达上限 ("

JOURNAL_SCHEMA = """
CREATE TABLE IF NOT EXISTS wake_journal (
    id TEXT PRIMARY KEY,
    fingerprint TEXT NOT NULL,
    item_id TEXT,
    item_key TEXT,
    item_title TEXT,
    seqs_json TEXT NOT NULL DEFAULT '[]',
    source_harness TEXT NOT NULL,
    target_harness TEXT NOT NULL,
    target_id TEXT NOT NULL,
    mode TEXT NOT NULL,
    status TEXT NOT NULL,
    pass_count INTEGER NOT NULL DEFAULT 0,
    message TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_wake_journal_fp ON wake_journal(fingerprint, created_at);
CREATE INDEX IF NOT EXISTS idx_wake_journal_created ON wake_journal(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_wake_journal_status ON wake_journal(status, updated_at DESC);
CREATE INDEX IF NOT EXISTS wake_dependency_history ON wake_journal(target_harness,target_id,created_at)
    WHERE mode='dependency_review';

CREATE TABLE IF NOT EXISTS wake_dependency_receipts (
    target_harness TEXT NOT NULL, target_id TEXT NOT NULL, witness TEXT NOT NULL,
    wake_id TEXT NOT NULL REFERENCES wake_journal(id),
    PRIMARY KEY(target_harness,target_id,witness)
);
CREATE INDEX IF NOT EXISTS wake_dependency_receipts_entry ON wake_dependency_receipts(wake_id);
CREATE TABLE IF NOT EXISTS wake_dependency_scans (
    target_harness TEXT NOT NULL, target_id TEXT NOT NULL, route TEXT NOT NULL,
    after_item_id TEXT NOT NULL, next_at REAL NOT NULL,
    PRIMARY KEY(target_harness,target_id,route)
);

CREATE TABLE IF NOT EXISTS wake_return_reviews (
    wake_id TEXT NOT NULL REFERENCES wake_journal(id),
    seq INTEGER NOT NULL,
    original_json TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'awaiting_delivery',
    decision_seq INTEGER,
    verdict TEXT,
    checked_at REAL NOT NULL DEFAULT 0,
    apply_allowed INTEGER NOT NULL DEFAULT 0,
    cause TEXT NOT NULL DEFAULT '',
    recovery TEXT NOT NULL DEFAULT '',
    detail TEXT NOT NULL DEFAULT '',
    PRIMARY KEY(wake_id,seq)
);
CREATE INDEX IF NOT EXISTS idx_wake_return_review_status ON wake_return_reviews(status,wake_id);

CREATE TABLE IF NOT EXISTS ephemeral_reviews (
    wake_id TEXT PRIMARY KEY REFERENCES wake_journal(id),
    route_id TEXT NOT NULL,
    thread_id TEXT NOT NULL UNIQUE,
    turn_id TEXT NOT NULL UNIQUE,
    result TEXT
);

CREATE TABLE IF NOT EXISTS judgment_feedback (
    item_id TEXT NOT NULL, decision_seq INTEGER NOT NULL, project TEXT NOT NULL, module TEXT NOT NULL,
    vote TEXT NOT NULL, reason TEXT NOT NULL, scope TEXT NOT NULL, updated REAL NOT NULL,
    PRIMARY KEY(item_id,decision_seq)
);

CREATE TABLE IF NOT EXISTS pass_counters (
    item_id TEXT PRIMARY KEY,
    item_key TEXT NOT NULL,
    item_title TEXT NOT NULL DEFAULT '',
    consecutive_passes INTEGER NOT NULL DEFAULT 0,
    limit_cap INTEGER NOT NULL DEFAULT 3,
    last_seq INTEGER,
    last_wake_at REAL,
    human_reset_at REAL,
    held_reason TEXT
);
"""


def journal_path_for(ledger_db: Path, cursor_path: Path | None = None) -> Path:
    if cursor_path is not None:
        return Path(cursor_path).resolve().with_suffix(".sqlite3")
    return Path(ledger_db).resolve().with_name("sample-return-wake.sqlite3")


@contextmanager
def file_lock(path: Path, blocking: bool = True, timeout: float = 10.0):
    """Acquire an exclusive lock file (Windows msvcrt, POSIX fcntl)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as handle:
        if handle.seek(0, os.SEEK_END) == 0:
            handle.write(b"\0")
            handle.flush()
            handle.seek(0)
        if sys.platform == "win32":
            import msvcrt

            deadline = time.monotonic() + timeout
            while True:
                try:
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    if not blocking or time.monotonic() >= deadline:
                        yield False
                        return
                    time.sleep(0.1)
            try:
                yield True
            finally:
                try:
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
        else:
            import fcntl

            mode = fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB)
            try:
                fcntl.flock(handle.fileno(), mode)
            except OSError:
                yield False
                return
            try:
                yield True
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def make_fingerprint(target_harness: str, target_id: str, seqs: list[int], message: str) -> str:
    payload = json.dumps(
        {
            "target_harness": target_harness,
            "target_id": str(target_id),
            "seqs": sorted(int(s) for s in seqs),
            "message": message.strip(),
        },
        sort_keys=True,
        ensure_ascii=False,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


class WakeJournal:
    """Durable SQLite journal for cross-harness wake deliveries and Pass Limit state."""

    def __init__(self, db_path: Path):
        self.db_path = Path(db_path).resolve()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as con:
            con.executescript(JOURNAL_SCHEMA)

    @contextmanager
    def _connect(self):
        con = sqlite3.connect(str(self.db_path), timeout=10.0)
        con.row_factory = sqlite3.Row
        try:
            con.execute("PRAGMA journal_mode=WAL")
            with con:
                yield con
        finally:
            con.close()

    def record_judgment(self, item_id, decision_seq, project, module, vote, reason, scope):
        """Feedback belongs to the local review journal, never a member acceptance."""
        if vote not in ("up", "down") or not isinstance(reason, str) or not 1 <= len(reason.strip()) <= 600:
            raise ValueError("请选择评价并填写 1–600 字理由。")
        if (scope not in ("item", "module", "project", "global") or
                scope in ("module", "project") and not project or scope == "module" and not module):
            raise ValueError("请选择适用范围。")
        from attempt_evidence import redact_text
        reason = redact_text(reason.strip())
        with self._connect() as con:
            con.execute("""INSERT INTO judgment_feedback VALUES (?,?,?,?,?,?,?,?)
                ON CONFLICT(item_id,decision_seq) DO UPDATE SET
                vote=excluded.vote,reason=excluded.reason,scope=excluded.scope,updated=excluded.updated""",
                (item_id, decision_seq, project, module, vote, reason, scope, time.time()))
            return dict(con.execute("""SELECT decision_seq,vote,reason,scope FROM judgment_feedback
                                    WHERE item_id=? AND decision_seq=?""", (item_id, decision_seq)).fetchone())

    def item_feedback(self, item_id):
        with self._connect() as con:
            return {r["decision_seq"]: dict(r) for r in con.execute(
                "SELECT decision_seq,vote,reason,scope FROM judgment_feedback WHERE item_id=?", (item_id,))}

    def judgment_hints(self, item_id, project, module):
        # Send only the explicitly scoped reason, not another task's receipt or identity.
        with self._connect() as con:
            return [dict(r) for r in con.execute("""SELECT vote,reason,scope FROM judgment_feedback
                WHERE item_id=? OR scope='global' OR
                      (project=? AND (scope='project' OR (scope='module' AND module=?)))
                ORDER BY (item_id=?) DESC, updated DESC LIMIT 5""", (item_id, project, module, item_id))]

    def recent_duplicate(self, fingerprint: str, ttl: float = FINGERPRINT_TTL_SECONDS) -> dict | None:
        cutoff = time.time() - ttl
        with self._connect() as con:
            row = con.execute(
                """SELECT * FROM wake_journal
                   WHERE fingerprint=? AND created_at>=?
                     AND status IN ('uncertain', 'delivered', 'held')
                   ORDER BY created_at DESC LIMIT 1""",
                (fingerprint, cutoff),
            ).fetchone()
            return dict(row) if row else None

    @staticmethod
    def _covered_events(con, target_harness, target_id, seqs):
        if not seqs:
            return {}
        rows = con.execute(
            """SELECT j.id, j.status, js.value AS seq FROM wake_journal j
               CROSS JOIN json_each(CASE WHEN json_valid(j.seqs_json) THEN j.seqs_json ELSE '[]' END) js
               WHERE j.target_harness=? AND j.target_id=?
                 AND (j.status IN ('uncertain', 'failed', 'delivered','technical_wait','technical_closed')
                      OR (j.status='dismissed' AND j.mode='auto' AND j.source_harness='yoncode'))
                 AND js.type='integer'
                 AND js.value IN (SELECT value FROM json_each(?))
               ORDER BY j.created_at, j.id""",
            (target_harness, str(target_id), json.dumps(seqs)),
        ).fetchall()
        return {row["seq"]: {"id": row["id"], "status": row["status"]} for row in rows}

    def covered_events(self, target_harness, target_id, seqs):
        """Exact event coverage, independent of batching, wording or fingerprint TTL."""
        with self._connect() as con:
            return self._covered_events(con, target_harness, target_id, seqs)

    @staticmethod
    def _bound_supervision_coverage(con, originals):
        """Ownership survives a harness/target change in this same ledger journal.

        Never infer a prior start from a policy hold or a proven no-turn. Old
        unstructured entries may only match an exact immutable event sequence;
        a typed ambiguous delivery also fences its exact native request.
        """
        originals=tuple(originals)
        if not originals:
            return {}
        items={o.get("item_id") for o in originals if o.get("item_id")}
        events={s for o in originals for s in (o.get("seq"),*o.get("evidence_seqs",())) if type(s) is int and s>0}
        if not items:
            return {}
        # A confirmed 'failed' wake never started a reviewer and must not permanently
        # poison future supervision/flow ownership across versions or harnesses.
        statuses = ("delivered","uncertain","technical_wait","technical_closed")
        modes = ("auto","screen_escalation","capacity","continuation","verification","verification_followup",
                 "receipt_followup","pending_review","handoff_resume","technical_return")
        records = con.execute("""
            SELECT j.id,j.item_id,j.status,j.seqs_json,j.target_harness,j.target_id,j.updated_at,
                   j.mode,j.source_harness,
                   r.original_json
            FROM wake_journal j LEFT JOIN wake_return_reviews r ON r.wake_id=j.id
            WHERE j.status IN (SELECT value FROM json_each(?))
              AND j.mode IN (SELECT value FROM json_each(?))
              AND ((r.original_json IS NOT NULL
                    AND json_extract(r.original_json,'$.item_id') IN (SELECT value FROM json_each(?)))
                OR (r.original_json IS NULL
                    AND (j.item_id IS NULL OR j.item_id IN (SELECT value FROM json_each(?)))
                    AND EXISTS (SELECT 1 FROM json_each(j.seqs_json) s
                                WHERE s.type='integer' AND s.value IN (SELECT value FROM json_each(?)))))
            ORDER BY j.created_at,j.id
        """,(json.dumps(statuses),json.dumps(modes),json.dumps(sorted(items)),
              json.dumps(sorted(items)),json.dumps(sorted(events)))).fetchall()
        by_item, by_event = {}, {}
        for row in records:
            ref = json.loads(row["original_json"]) if row["original_json"] else None
            if ref:
                by_item.setdefault(ref["item_id"],[]).append((row,ref))
                continue
            for seq in json.loads(row["seqs_json"]):
                if type(seq) is int:
                    by_event.setdefault(seq,[]).append(row)
        saved = {}
        for ident in originals:
            item,generation,request = (ident.get(k) for k in ("item_id","generation","request_id"))
            if not item or type(generation) is not int:
                continue
            seqs = {x for x in (ident.get("seq"),*ident.get("evidence_seqs",())) if type(x) is int and x>0}
            def note(row):
                # A launch awaiting acknowledgement outranks an old delivery
                # acknowledgement and never seeds an automatic retry.
                # A completed private turn still deduplicates delivery. A pending
                # writeback on that exact return is work for a newer reader, not
                # a live executor. Never infer completion from delivery alone.
                if (ident.get("native_readback_at", 0) > row["updated_at"] and row["status"] == "delivered"
                        and row["target_harness"] == "codex" and row["item_id"] == item
                        and con.execute("""SELECT 1 FROM ephemeral_reviews e WHERE e.wake_id=?
                            AND json_extract(e.result,'$.status')='completed'
                            AND json_extract(e.result,'$.thread_id')=e.thread_id
                            AND json_extract(e.result,'$.turn_id')=e.turn_id
                            AND NOT EXISTS (SELECT 1 FROM wake_return_reviews r
                                WHERE r.wake_id=e.wake_id AND r.status IS NOT 'acknowledged'
                                  AND NOT (r.status IS 'review_unconsumed' AND r.detail IS 'completed'
                                    AND r.cause IS 'four_state_writeback_pending'
                                    AND json_extract(r.original_json,'$.task_id') IS ?
                                    AND json_extract(r.original_json,'$.item_id') IS ?
                                    AND json_extract(r.original_json,'$.generation') IS ?
                                    AND json_extract(r.original_json,'$.request_id') IS ?))""",
                            (row["id"],ident.get("task_id"),item,generation,request)).fetchone()):
                    return
                old=saved.get(item)
                uncertain=row["status"] in ("uncertain","failed")
                # A local recovery marker must not mask a delivered or uncertain review.
                if (not old or uncertain and not old["uncertain"]
                        or old["status"] == "technical_wait" and row["status"] != "technical_wait"):
                    saved[item] = {k:row[k] for k in ("id","status","target_harness","target_id")}
                    saved[item]["uncertain"] = uncertain
            for row,ref in by_item.get(item,()):
                if (ref.get("generation")==generation and ref.get("request_id")==request
                        and (not ident.get("task_id") or ref.get("task_id")==ident["task_id"])
                        and (ref.get("seq") in seqs or seqs.intersection(json.loads(row["seqs_json"]))
                             or request and row["status"] in ("uncertain","failed"))):
                    note(row)
            for seq in seqs:
                for row in by_event.get(seq,()):
                    # Legacy auto messages to a chat carried event IDs only.
                    # A newer same-generation ledger handback supersedes that
                    # notification for readback, never for duplicate delivery.
                    if (not request and ident.get("notice_review_at", 0) > row["updated_at"]
                            and row["status"] == "delivered" and row["mode"] == "auto"
                            and row["source_harness"] == "yoncode" and row["target_harness"] == "codex"
                            and row["target_id"] and not row["target_id"].startswith("workspace:")
                            and not con.execute("SELECT 1 FROM ephemeral_reviews WHERE wake_id=?",
                                                (row["id"],)).fetchone()):
                        continue
                    if row["item_id"] in (None,item):
                        note(row)
        return saved

    def transfer_technical_wait(self, entry_id, target, original, order_seq):
        """Retire only the exact local marker after its read-only successor is durable."""
        with self._connect() as con:
            row = con.execute("""SELECT message FROM wake_journal WHERE id=? AND item_id=?
                AND mode='technical_return' AND target_harness='dsh' AND target_id=?
                AND status='technical_wait'""", (entry_id, original["item_id"], target)).fetchone()
            if not row or json.loads(row["message"]) != original:
                return False
            return con.execute("""UPDATE wake_journal SET status='released', updated_at=?, detail=?
                WHERE id=? AND status='technical_wait' AND message=?""",
                (time.time(), f"YonCode readback order #{order_seq}", entry_id, row["message"])).rowcount == 1

    def bound_supervision_coverage(self, originals):
        with self._connect() as con:
            return self._bound_supervision_coverage(con,originals)

    @staticmethod
    def _covered_dependencies(con, harness, target, witnesses):
        covered = {}
        for w in witnesses:
            key = w["witness"]
            row = con.execute("""SELECT j.id,j.status FROM wake_dependency_receipts d JOIN wake_journal j
                ON j.id=d.wake_id WHERE d.target_harness=? AND d.target_id=? AND d.witness=?
                  AND j.status<>'dependency_no_turn'""",
                (harness, target, key)).fetchone()
            if row is None:
                # Pre-upgrade fan-out used the child's completion seq as the
                # only key. Keep that coverage only for waits already present
                # when the old event could have been delivered.
                row = con.execute("""SELECT j.id,j.status FROM wake_journal j
                    JOIN json_each(CASE WHEN json_valid(j.seqs_json) THEN j.seqs_json ELSE '[]' END) s
                    WHERE j.target_harness=? AND j.target_id=? AND j.mode='dependency_review'
                      AND j.status IN ('uncertain','failed','delivered') AND s.type='integer'
                      AND s.value IN (SELECT value FROM json_each(?))
                      AND j.created_at>=? AND (j.item_id IS NULL OR j.item_id=?)
                      AND NOT EXISTS (SELECT 1 FROM wake_dependency_receipts d WHERE d.wake_id=j.id)
                    LIMIT 1""", (harness,target,json.dumps(w["completion_copies"]),w["wait_at"],w["item_id"])).fetchone()
            if row:
                covered[key] = dict(row)
        return covered

    def covered_dependencies(self, harness, target, witnesses):
        with self._connect() as con:
            return self._covered_dependencies(con, harness, target, witnesses)

    def bound_dependency_coverage(self, witnesses):
        """A dependency witness already identifies the exact parent, wait and result."""
        keys = [w["witness"] for w in witnesses]
        if not keys:
            return {}
        with self._connect() as con:
            rows=con.execute("""SELECT j.id,j.status,d.witness FROM wake_dependency_receipts d
                JOIN wake_journal j ON j.id=d.wake_id WHERE d.witness IN (SELECT value FROM json_each(?))
                AND j.status IN ('uncertain','failed','delivered')""",(json.dumps(keys),))
            return {r["witness"]:{"id":r["id"],"status":r["status"]} for r in rows}

    def claim_dependency_scan(self, harness, target, route, *, interval=30):
        """Throttle the existing owner; a restart cannot reset the pagination."""
        now = time.time()
        identity = harness, target, route
        read = "SELECT after_item_id,next_at FROM wake_dependency_scans WHERE target_harness=? AND target_id=? AND route=?"
        with self._connect() as con:
            row = con.execute(read, identity).fetchone()
            if row and row["next_at"] > now:
                return None
            con.execute("BEGIN IMMEDIATE")
            row = con.execute(read, identity).fetchone()
            if row and row["next_at"] > now:
                return None
            cursor = row["after_item_id"] if row else ""
            con.execute("""INSERT INTO wake_dependency_scans VALUES(?,?,?,?,?)
                ON CONFLICT(target_harness,target_id,route) DO UPDATE SET next_at=excluded.next_at""",
                (*identity,cursor,now+interval))
            return cursor

    def move_dependency_scan(self, harness, target, route, cursor, next_cursor):
        with self._connect() as con:
            con.execute("""UPDATE wake_dependency_scans SET after_item_id=?
                WHERE target_harness=? AND target_id=? AND route=? AND after_item_id=?""",
                (next_cursor,harness,target,route,cursor))

    def list_sample_count_holds(self, target_harness, target_id):
        with self._connect() as con:
            rows = con.execute(
                """SELECT * FROM wake_journal WHERE status='held' AND mode='auto'
                     AND source_harness='yoncode' AND target_harness=? AND target_id=?
                     AND detail LIKE ? ORDER BY created_at, id""",
                (target_harness, str(target_id), LEGACY_SAMPLE_COUNT_HOLD + "%"),
            ).fetchall()
        return [self._decode(row) for row in rows]

    def technical_waits(self, target_id):
        with self._connect() as con:
            rows = con.execute("""SELECT * FROM wake_journal WHERE target_harness='dsh'
                AND target_id=? AND mode='technical_return' AND status='technical_wait'
                ORDER BY created_at""", (target_id,))
            return [self._decode(row) for row in rows]

    def capacity_waits(self, target_id):
        with self._connect() as con:
            rows = con.execute("""SELECT * FROM wake_journal WHERE mode='capacity'
                AND target_harness='codex' AND target_id=? AND status='waiting_capacity'
                ORDER BY created_at,id""", (target_id,)).fetchall()
        return [self._decode(row) for row in rows]

    def claim_capacity_wake(self, entry_id, detail):
        with self._connect() as con:
            return con.execute("""UPDATE wake_journal SET status='uncertain',detail=?,updated_at=?
                WHERE id=? AND mode='capacity' AND status='waiting_capacity'""",
                (detail, time.time(), entry_id)).rowcount == 1

    def mark_sample_count_hold(self, entry_id, status, detail):
        """Retire only the advisory legacy journal row, never the business item."""
        with self._connect() as con:
            row = con.execute(
                """UPDATE wake_journal SET status=?, detail=?, updated_at=?
                   WHERE id=? AND status='held' AND mode='auto'
                   AND source_harness='yoncode' AND detail LIKE ?
                   RETURNING item_id, seqs_json""",
                (status, detail, time.time(), entry_id, LEGACY_SAMPLE_COUNT_HOLD + "%"),
            ).fetchone()
            if not row:
                return False
            con.execute(
                """UPDATE pass_counters SET limit_cap=0, held_reason=NULL
                   WHERE item_id=? AND held_reason LIKE ?
                   AND last_seq IN (SELECT value FROM json_each(?))""",
                (row["item_id"], LEGACY_SAMPLE_COUNT_HOLD + "%", row["seqs_json"]),
            )
            return True

    def get_pass_counter(self, item_id: str) -> dict | None:
        with self._connect() as con:
            row = con.execute("SELECT * FROM pass_counters WHERE item_id=?", (item_id,)).fetchone()
            return dict(row) if row else None

    def list_pass_counters(self) -> list[dict]:
        with self._connect() as con:
            rows = con.execute("SELECT * FROM pass_counters ORDER BY last_wake_at DESC").fetchall()
            return [dict(r) for r in rows]

    def evaluate_pass_limit(
        self,
        item_id: str,
        item_key: str,
        item_title: str,
        seq: int,
        limit_cap: int | None = DEFAULT_PASS_LIMIT,
    ) -> tuple[bool, int]:
        """Return (allowed, next_or_current_pass_count) for an automated wake."""
        now = time.time()
        with self._connect() as con:
            row = con.execute("SELECT * FROM pass_counters WHERE item_id=?", (item_id,)).fetchone()
            current = int(row["consecutive_passes"]) if row else 0
            # None explicitly disables a count-only stop. The journal still
            # tracks every pass and retains transport uncertainty/dedup rules.
            cap = 0 if limit_cap is None else int(limit_cap) if limit_cap and limit_cap > 0 else DEFAULT_PASS_LIMIT
            if cap and current >= cap:
                reason = f"连续自动接力已达上限 ({current}/{cap})，等待人工确认或放行"
                con.execute(
                    """INSERT INTO pass_counters
                       (item_id, item_key, item_title, consecutive_passes, limit_cap, last_seq, last_wake_at, held_reason)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                       ON CONFLICT(item_id) DO UPDATE SET
                         item_key=excluded.item_key,
                         item_title=excluded.item_title,
                         limit_cap=excluded.limit_cap,
                         last_seq=excluded.last_seq,
                         last_wake_at=excluded.last_wake_at,
                         held_reason=excluded.held_reason""",
                    (item_id, item_key, item_title, current, cap, seq, now, reason),
                )
                return False, current
            # The cursor can be recovered after a pre-journal crash. Keep this
            # advisory counter idempotent for the same latest feedback.
            next_count = current if cap == 0 and row and row["last_seq"] == seq else current + 1
            con.execute(
                """INSERT INTO pass_counters
                   (item_id, item_key, item_title, consecutive_passes, limit_cap, last_seq, last_wake_at, held_reason)
                   VALUES (?, ?, ?, ?, ?, ?, ?, NULL)
                   ON CONFLICT(item_id) DO UPDATE SET
                     item_key=excluded.item_key,
                     item_title=excluded.item_title,
                     consecutive_passes=excluded.consecutive_passes,
                     limit_cap=excluded.limit_cap,
                     last_seq=excluded.last_seq,
                     last_wake_at=excluded.last_wake_at,
                     held_reason=NULL""",
                (item_id, item_key, item_title, next_count, cap, seq, now),
            )
            return True, next_count

    def reset_pass_limit(self, item_id: str, item_key: str = "", item_title: str = "") -> dict:
        """Reset consecutive automated pass counter after human intervention."""
        now = time.time()
        with self._connect() as con:
            row = con.execute("SELECT * FROM pass_counters WHERE item_id=?", (item_id,)).fetchone()
            key = item_key or (row["item_key"] if row else item_id)
            title = item_title or (row["item_title"] if row else "")
            cap = int(row["limit_cap"]) if row else DEFAULT_PASS_LIMIT
            last_seq = row["last_seq"] if row else None
            con.execute(
                """INSERT INTO pass_counters
                   (item_id, item_key, item_title, consecutive_passes, limit_cap, last_seq, last_wake_at, human_reset_at, held_reason)
                   VALUES (?, ?, ?, 0, ?, ?, ?, ?, NULL)
                   ON CONFLICT(item_id) DO UPDATE SET
                     consecutive_passes=0,
                     human_reset_at=excluded.human_reset_at,
                     held_reason=NULL""",
                (item_id, key, title, cap, last_seq, now, now),
            )
            updated = con.execute("SELECT * FROM pass_counters WHERE item_id=?", (item_id,)).fetchone()
            return dict(updated)

    def record_entry(
        self,
        *,
        fingerprint: str,
        item_id: str | None,
        item_key: str | None,
        item_title: str | None,
        seqs: list[int],
        source_harness: str,
        target_harness: str,
        target_id: str,
        mode: str,
        status: str,
        pass_count: int,
        message: str,
        detail: str = "",
        deduplicate_events: bool = False,
        return_reviews=(),
        apply_allowed_seqs=(),
        dependency_witnesses=(),
    ) -> dict:
        entry_id = uuid.uuid4().hex[:16]
        now = time.time()
        with self._connect() as con:
            if dependency_witnesses or (deduplicate_events and seqs):
                # Check and journal under one write transaction, including a
                # concurrent legacy HUD release. No business claim is created.
                con.execute("BEGIN IMMEDIATE")
                if dependency_witnesses:
                    prior = self._covered_dependencies(con, target_harness, target_id, dependency_witnesses)
                    covered = {w["completion_seq"]:prior[w["witness"]] for w in dependency_witnesses
                               if w["witness"] in prior}
                else:
                    covered = self._covered_events(con, target_harness, target_id, seqs)
                    if return_reviews and mode in ("auto","screen_escalation","continuation","verification","verification_followup"):
                        previous = self._bound_supervision_coverage(con,return_reviews)
                        covered.update({original["seq"]:previous[original["item_id"]]
                                        for original in return_reviews if original["item_id"] in previous})
                if covered:
                    return {"event_duplicate": True, "covered": covered}
            con.execute(
                """INSERT INTO wake_journal
                   (id, fingerprint, item_id, item_key, item_title, seqs_json,
                    source_harness, target_harness, target_id, mode, status,
                    pass_count, message, detail, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    entry_id,
                    fingerprint,
                    item_id,
                    item_key,
                    item_title or "",
                    json.dumps(seqs),
                    source_harness,
                    target_harness,
                    str(target_id),
                    mode,
                    status,
                    int(pass_count),
                    message,
                    detail,
                    now,
                    now,
                ),
            )
            con.executemany("""INSERT INTO wake_dependency_receipts VALUES(?,?,?,?)
                ON CONFLICT(target_harness,target_id,witness) DO UPDATE SET wake_id=excluded.wake_id
                WHERE (SELECT status FROM wake_journal WHERE id=wake_dependency_receipts.wake_id)
                    ='dependency_no_turn'""",
                            ((target_harness, str(target_id), w["witness"], entry_id)
                             for w in dependency_witnesses))
            approvals=set(apply_allowed_seqs)
            con.executemany("INSERT INTO wake_return_reviews(wake_id,seq,original_json,apply_allowed) VALUES (?,?,?,?)",
                            ((entry_id,r["seq"],json.dumps(r,sort_keys=True),int(r["seq"] in approvals))
                             for r in return_reviews))
            row = con.execute("SELECT * FROM wake_journal WHERE id=?", (entry_id,)).fetchone()
            return self._decode(row)

    def bind_ephemeral(self, wake_id, route_id, thread_id, turn_id, detail):
        with self._connect() as con:
            con.execute("INSERT INTO ephemeral_reviews VALUES (?,?,?,?,NULL)",
                        (wake_id, route_id, thread_id, turn_id))
            if not con.execute("UPDATE wake_journal SET status='delivered', detail=?, updated_at=? WHERE id=?",
                               (detail, time.time(), wake_id)).rowcount:
                raise ValueError("Missing ephemeral wake")

    def finish_ephemeral(self, wake_id, result):
        with self._connect() as con:
            if not con.execute("""UPDATE ephemeral_reviews SET result=? WHERE wake_id=? AND thread_id=?
                                  AND turn_id=? AND result IS NULL""",
                               (json.dumps(result), wake_id, result["thread_id"], result["turn_id"])).rowcount:
                raise ValueError("Unmatched or already completed ephemeral review")

    def ephemeral(self, wake_id):
        with self._connect() as con:
            row = con.execute("SELECT * FROM ephemeral_reviews WHERE wake_id=?", (wake_id,)).fetchone()
            return dict(row) if row else None

    def interrupt_previous_reviews(self, target):
        # Only the new lifetime lock holder can retire streams lost on exit.
        with self._connect() as con:
            con.execute("""UPDATE ephemeral_reviews SET result=json_object(
                    'thread_id',thread_id,'turn_id',turn_id,'status','interrupted')
                WHERE result IS NULL AND wake_id IN (SELECT id FROM wake_journal WHERE target_id=?)""",
                        (target,))

    def missing_fixed_reviews(self, target, thread_id, imported):
        """Recover a lost turn once. Completed decisions are reconciled locally."""
        with self._connect() as con:
            return [r[0] for r in con.execute("""SELECT DISTINCT r.seq FROM wake_return_reviews r
                JOIN wake_journal j ON j.id=r.wake_id
                WHERE j.target_id=? AND j.mode='auto' AND r.status='review_unconsumed'
                AND r.detail IN ('interrupted','failed','cancelled')
                AND NOT EXISTS (SELECT 1 FROM wake_return_reviews prior JOIN wake_journal w ON w.id=prior.wake_id
                    WHERE w.target_id=j.target_id AND prior.seq=r.seq AND prior.detail='completed')
                AND (instr(j.detail,?)>0 OR j.id IN (SELECT wake_id FROM ephemeral_reviews WHERE route_id=?) OR r.seq IN (SELECT value FROM json_each(?)))
                AND NOT EXISTS (SELECT 1 FROM wake_return_reviews rr JOIN wake_journal jj ON jj.id=rr.wake_id
                    WHERE jj.target_id=j.target_id AND rr.seq=r.seq AND
                    ((jj.mode='receipt_followup' AND NOT (jj.status='failed' AND jj.detail LIKE 'Codex thread/resume:%already has an active writer')) OR rr.status='acknowledged'))
                ORDER BY r.seq""",(target,"thread "+thread_id+", turn ",thread_id,json.dumps(imported)))]

    def dependency_receipts(self, target):
        """Locators only. The original ledger owns both the link and the proof."""
        with self._connect() as con:
            return [r[0] for r in con.execute("""SELECT DISTINCT r.decision_seq
                FROM wake_return_reviews r JOIN wake_journal j ON j.id=r.wake_id
                WHERE j.target_harness='codex' AND j.target_id=? AND r.status='acknowledged'
                    AND r.cause='shared_dependency' AND r.decision_seq IS NOT NULL""", (target,))]

    def reviews_with_new_evidence(self, target, thread, evidence):
        """Only the latest delivery for a return can consume later attempt evidence."""
        if not evidence:
            return []
        from receipt_disposition import AUTO, LEGACY_HOLD
        with self._connect() as con:
            rows = con.execute("""
                WITH latest AS (
                    SELECT r.original_json,r.status,r.verdict,r.detail,j.created_at,
                           j.status AS transport,j.detail AS address,e.route_id,
                           row_number() OVER (PARTITION BY r.seq ORDER BY j.created_at DESC,j.id DESC) AS n
                    FROM wake_return_reviews r JOIN wake_journal j ON j.id=r.wake_id
                    LEFT JOIN ephemeral_reviews e ON e.wake_id=j.id
                    WHERE j.target_id=? AND j.target_harness='codex'
                )
                SELECT original_json,created_at FROM latest
                WHERE n=1 AND transport='delivered' AND detail='completed'
                  AND (route_id=? OR (route_id IS NULL AND instr(address,?)>0))
                  AND (status='review_unconsumed' OR
                       (status='acknowledged' AND verdict IN (?,?,'Pending')))
                ORDER BY created_at""", (target, thread, "thread "+thread+", ", AUTO, LEGACY_HOLD))
            candidates = []
            for raw, started in rows:
                original = json.loads(raw)
                if evidence.get((original["item_id"], original["generation"]), 0) > started:
                    candidates.append(original)
            return candidates

    def active_return_reviews(self, target_id, limit=10, fixed_thread=None, *, ledger_limit=None):
        """Budget native lookups separately from ledger-only checks for late decisions."""
        with self._connect() as con:
            rows = con.execute("""WITH candidates AS (
                    SELECT j.id,j.detail,j.mode,j.seqs_json,j.updated_at,MIN(r.checked_at) AS checked,
                        MAX(r.status IN ('awaiting_delivery','awaiting_review_slot') AND e.wake_id IS NULL) AS needs_lookup,
                        MAX(CASE WHEN r.status IN ('review_unconsumed','acknowledged') THEN r.detail END) AS prior_terminal
                    FROM wake_journal j JOIN wake_return_reviews r ON r.wake_id=j.id
                    LEFT JOIN ephemeral_reviews e ON e.wake_id=j.id
                    WHERE j.target_harness='codex' AND j.target_id=? AND j.mode IN ('auto','receipt_followup','pending_review','handoff_resume')
                        AND (e.wake_id IS NULL OR e.result IS NOT NULL)
                        AND j.status='delivered' AND (r.status IN ('awaiting_delivery','awaiting_review_slot','review_unconsumed')
                            OR (j.mode IN ('auto','receipt_followup') AND r.status='acknowledged'
                                AND r.cause NOT IN ('four_state_readback','shared_dependency') AND instr(j.detail,?)>0))
                    GROUP BY j.id
                ), ranked AS (
                    SELECT *,ROW_NUMBER() OVER (PARTITION BY needs_lookup ORDER BY prior_terminal IS NOT NULL,checked,updated_at,id) AS ordinal
                    FROM candidates
                ) SELECT id,detail,mode,seqs_json,updated_at,prior_terminal FROM ranked
                  WHERE ordinal<=CASE WHEN needs_lookup THEN ? ELSE ? END
                  ORDER BY prior_terminal IS NOT NULL,ordinal,needs_lookup""",(target_id,("thread "+fixed_thread+", ") if fixed_thread else None,
                                                  limit,ledger_limit or limit)).fetchall()
            entries=[]
            for row in rows:
                members=con.execute("SELECT original_json,apply_allowed,status FROM wake_return_reviews WHERE wake_id=? ORDER BY seq",
                                    (row['id'],)).fetchall()
                pending=[r for r in members if r[2] in ('awaiting_delivery','awaiting_review_slot')]
                entries.append({**dict(row), "originals":[json.loads(r[0]) for r in members],
                                "needs_turn":bool(pending),
                                "pending_apply":[json.loads(r[0]) for r in pending if r[1]],
                                "apply_allowed":[json.loads(r[0]) for r in members if r[1]]})
            return entries

    def item_return_reviews(self,item_id,limit=20):
        with self._connect() as con:
            rows=con.execute("""SELECT r.*,j.status AS transport FROM wake_return_reviews r
                JOIN wake_journal j ON j.id=r.wake_id
                WHERE json_extract(r.original_json,'$.item_id')=?
                ORDER BY r.seq DESC LIMIT ?""",(item_id,limit)).fetchall()
            return [{"wake_id":r["wake_id"],"transport":r["transport"],"seq":r["seq"],
                     "generation":json.loads(r["original_json"])["generation"],
                     "status":r["status"],"cause":r["cause"],"recovery":r["recovery"],
                     "decision_seq":r["decision_seq"],"verdict":r["verdict"]} for r in rows]

    def get_return_reviews(self,wake_id):
        with self._connect() as con:
            return [{"original":json.loads(row['original_json']),"status":row['status'],
                     "decision_seq":row['decision_seq'],"verdict":row['verdict'],"native_turn_status":row['detail'],
                     "cause":row['cause'],"recovery":row['recovery']}
                    for row in con.execute("SELECT * FROM wake_return_reviews WHERE wake_id=? ORDER BY seq",
                                           (wake_id,))]

    def touch_return_reviews(self, wake_id):
        with self._connect() as con:
            con.execute("UPDATE wake_return_reviews SET checked_at=? WHERE wake_id=?",
                        (time.time(),wake_id))

    def record_return_review_observations(self, wake_id, observations, turn_status):
        with self._connect() as con:
            for result in observations:
                con.execute("""UPDATE wake_return_reviews SET status=?,decision_seq=?,verdict=?,detail=?,cause=CASE WHEN ?='' THEN cause ELSE ? END,
                    recovery=CASE WHEN ?='acknowledged' THEN '' WHEN ?='' THEN recovery ELSE ? END
                    WHERE wake_id=? AND seq=? AND original_json=? AND (status<>'acknowledged'
                    OR (? IN ('four_state_readback','shared_dependency','four_state_writeback_pending')
                        AND cause NOT IN ('four_state_readback','shared_dependency')))""",
                    (result['status'],result['decision_seq'],result.get('verdict'),turn_status,result.get('cause',''),
                     result.get('cause',''),result['status'],result.get('recovery',''),result.get('recovery',''),wake_id,
                     result['original']['seq'],json.dumps(result['original'],sort_keys=True),result.get('cause','')))

    def update_status(self, entry_id: str, status: str, detail: str = "") -> dict | None:
        now = time.time()
        with self._connect() as con:
            con.execute(
                "UPDATE wake_journal SET status=?, detail=?, updated_at=? WHERE id=?",
                (status, detail, now, entry_id),
            )
            row = con.execute("SELECT * FROM wake_journal WHERE id=?", (entry_id,)).fetchone()
            return self._decode(row) if row else None

    def transition_held(self, entry_id, status, detail):
        """Compare-and-set for deliberate manual actions on an existing hold."""
        with self._connect() as con:
            return con.execute(
                "UPDATE wake_journal SET status=?, detail=?, updated_at=? WHERE id=? AND status='held'",
                (status, detail, time.time(), entry_id),
            ).rowcount == 1

    def get_entry(self, entry_id: str) -> dict | None:
        with self._connect() as con:
            row = con.execute("SELECT * FROM wake_journal WHERE id=?", (entry_id,)).fetchone()
            return self._with_return_summary(con,row) if row else None

    @classmethod
    def _with_return_summary(cls,con,row):
        d=cls._decode(row)
        summary={state:count for state,count in con.execute(
            "SELECT status,count(*) FROM wake_return_reviews WHERE wake_id=? GROUP BY status",(d["id"],))}
        if summary:
            d["original_review_counts"]=summary
        return d

    def list_held(self, limit: int = 50) -> list[dict]:
        with self._connect() as con:
            rows = con.execute(
                "SELECT * FROM wake_journal WHERE status='held' ORDER BY created_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
            return [self._decode(r) for r in rows]

    def list_recent(self, limit: int = 30) -> list[dict]:
        with self._connect() as con:
            rows = con.execute(
                "SELECT * FROM wake_journal ORDER BY created_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
            return [self._with_return_summary(con,r) for r in rows]

    @staticmethod
    def _decode(row: sqlite3.Row) -> dict:
        d = dict(row)
        try:
            d["seqs"] = json.loads(d.pop("seqs_json", "[]"))
        except Exception:
            d["seqs"] = []
        return d


def deliver_to_harness(
    target_harness: str,
    target_id: str,
    message: str,
    *,
    codex_exe: str | Path | None = None,
    antigravity_ls_address: str | None = None,
    antigravity_csrf_token: str | None = None,
    antigravity_project_id: str | None = None,
    title: str | None = None,
    output_schema: dict | None = None,
) -> dict:
    """Deliver a thin wake message to the configured target harness."""
    harness = (target_harness or "codex").strip().lower()
    if harness == "yoncode":
        raise RuntimeError("YonCode does not support direct HUD wake; dispatch through the DSH Toolkit ledger (bridge.py).")
    if harness == "codex":
        if not codex_exe:
            raise RuntimeError("Codex executable path is not configured")
        if str(target_id).startswith("workspace:"):
            from codex_workspace import start_supervisor
            return start_supervisor(codex_exe, target_id.removeprefix("workspace:"), message,
                                    **({"output_schema": output_schema} if output_schema is not None else {}))
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        result = subprocess.run(
            [str(codex_exe), "queue", "--thread", str(target_id), "--resume", "--message", message],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
            creationflags=creationflags,
        )
        stderr_low = (result.stderr or "").lower()
        desktop_active = "already has an active writer" in stderr_low
        if result.returncode or ("could not resume" in stderr_low and not desktop_active):
            detail = (result.stderr or result.stdout or "").strip()
            raise RuntimeError(f"Codex did not confirm wake ({detail})")
        return {
            "ok": True,
            "harness": "codex",
            "stdout": (result.stdout or "").strip(),
            "desktop_active": desktop_active,
        }

    if harness == "antigravity":
        addr = antigravity_ls_address or os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
        token = antigravity_csrf_token or os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
        if not addr or not token:
            raise RuntimeError("Antigravity LS address/CSRF token not available for ConversationService")
        payload = {
            "title": title or "YonClaw Task Wake",
            "model": "flash",
            "tags": ["yonclaw-wake"],
            "prompt": [{"text": message}],
        }
        proj = antigravity_project_id or os.environ.get("ANTIGRAVITY_PROJECT_ID", "").strip()
        if proj:
            payload["projectId"] = proj
        req = urllib.request.Request(
            f"http://{addr}/product.v1.ConversationService/CreateConversation",
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Connect-Protocol-Version": "1",
                "x-antigravity-csrf-token": token,
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                body = json.loads(resp.read().decode("utf-8", errors="replace"))
        except urllib.error.URLError as exc:
            raise RuntimeError(f"Antigravity ConversationService failed: {exc}") from exc
        conv_id = (body.get("conversation") or {}).get("id", "")
        return {
            "ok": True,
            "harness": "antigravity",
            "stdout": f"Created Antigravity conversation {conv_id}",
            "conversation_id": conv_id,
        }

    raise RuntimeError(f"Harness '{harness}' does not support direct wake delivery yet")


class DependencyWakeNotStarted(RuntimeError):
    """The host rejected stale dependency evidence before turn/start."""


def send_journaled_wake(
    journal: WakeJournal,
    *,
    target_harness: str,
    target_id: str,
    message: str,
    source_harness: str = "yoncode",
    mode: str = "auto",
    item_id: str | None = None,
    item_key: str | None = None,
    item_title: str | None = None,
    seqs: list[int] | None = None,
    pass_count: int = 0,
    deduplicate: bool = True,
    deduplicate_events: bool = False,
    codex_exe: str | Path | None = None,
    antigravity_ls_address: str | None = None,
    antigravity_csrf_token: str | None = None,
    antigravity_project_id: str | None = None,
    deliver_fn=None,
    background_sender=None,
    return_reviews=(),
    apply_allowed_seqs=(),
    output_schema=None,
    dependency_witnesses=(),
) -> dict:
    """Journal-first wake delivery; exact-event callers reserve only once."""
    seq_list = [int(s) for s in (seqs or [])]
    fp = make_fingerprint(target_harness, target_id, seq_list, message)
    if deduplicate:
        dup = journal.recent_duplicate(fp)
        if dup:
            return {"delivered": False, "duplicate": True, "entry": dup}

    entry = journal.record_entry(
        fingerprint=fp,
        item_id=item_id,
        item_key=item_key,
        item_title=item_title,
        seqs=seq_list,
        source_harness=source_harness,
        target_harness=target_harness,
        target_id=str(target_id),
        mode=mode,
        status="uncertain",
        pass_count=pass_count,
        message=message,
        detail="sending",
        deduplicate_events=deduplicate_events,
        return_reviews=return_reviews,
        apply_allowed_seqs=apply_allowed_seqs,
        dependency_witnesses=dependency_witnesses,
    )
    if entry.get("event_duplicate"):
        return {"delivered": False, "duplicate": True, "covered": entry["covered"]}
    sender = deliver_fn or deliver_to_harness
    try:
        res = background_sender(entry["id"], message) if background_sender else sender(
            target_harness,
            str(target_id),
            message,
            codex_exe=codex_exe,
            antigravity_ls_address=antigravity_ls_address,
            antigravity_csrf_token=antigravity_csrf_token,
            antigravity_project_id=antigravity_project_id,
            title=f"YonClaw Wake: {item_key or 'SAMPLE'}",
            **({"output_schema": output_schema} if output_schema is not None else {}),
        )
    except DependencyWakeNotStarted as exc:
        if not dependency_witnesses:
            journal.update_status(entry["id"], "supervisor_no_turn", str(exc))
            raise
        updated = journal.update_status(entry["id"], "dependency_no_turn", str(exc))
        return {"delivered": False, "not_started": True, "entry": updated}
    except subprocess.TimeoutExpired as exc:
        # Bytes may have left; keep uncertain and never auto-retry.
        updated = journal.update_status(entry["id"], "uncertain", f"timeout: {exc}")
        raise RuntimeError(f"Wake timed out (left uncertain): {exc}") from exc
    except Exception as exc:
        updated = journal.update_status(entry["id"], "failed", str(exc))
        raise RuntimeError(str(exc)) from exc

    updated = journal.update_status(entry["id"], "delivered", res.get("stdout", "ok"))
    return {"delivered": True, "entry": updated, "transport": res}
