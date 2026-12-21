#!/usr/bin/env python3
"""Send Telegram decision cards through the existing Oracle bridge and look up the owner's choice."""
import argparse
import hashlib
import json
import re
import sqlite3
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path


CHOICES = {"review:approve": "同意", "review:defer": "暂缓", "review:reject": "拒绝"}
MEMORY_FIELDS = ("problem_id", "context", "rationale", "prediction", "metric", "evidence")
HKT = timezone(timedelta(hours=8))
FIRST_EVAL_SLOT = "2026-11-25-21"
EVAL_DELIVERY = "not_applicable"


# Keep the existing status columns and include the original text-based decisions.
STATUS_VIEW = """
CREATE VIEW telegram_product_review_status AS
WITH votes AS (
    SELECT c.approval_key, m.message_id AS reply_message_id, m.created AS at,
           option.value AS decision, 0 AS clicked, m.message_id AS sequence
      FROM telegram_product_review_cards c
      LEFT JOIN telegram_review_originals old USING (approval_key)
      LEFT JOIN telegram_review_options opts USING (approval_key)
      JOIN json_each(coalesce(opts.labels,'["同意","暂缓","拒绝"]')) option
      JOIN telegram_codex_messages m ON m.source=c.source AND m.message_id>coalesce(old.message_id,c.message_id)
     WHERE (c.delivery='sent' OR old.message_id IS NOT NULL) AND (
         (m.reply_to=c.card_text AND trim(m.text)=option.value)
         OR trim(m.text)=c.approval_key||' '||option.value)
    UNION ALL
    SELECT approval_key, NULL, created, decision, 1, rowid FROM telegram_product_review_clicks
), ranked AS (
    SELECT *, row_number() OVER (
        PARTITION BY approval_key ORDER BY at DESC, clicked DESC, sequence DESC
    ) AS position FROM votes
)
SELECT c.approval_key, c.delivery, c.message_id,
       CASE WHEN c.delivery!='not_applicable' THEN coalesce(r.decision,'pending') END AS decision, r.reply_message_id
  FROM telegram_product_review_cards c LEFT JOIN ranked r ON c.approval_key=r.approval_key AND r.position=1
"""


def ensure_schema(con):
    con.execute("""CREATE TABLE IF NOT EXISTS telegram_review_execution (
        approval_key TEXT PRIMARY KEY, spec TEXT NOT NULL, phase TEXT NOT NULL DEFAULT 'waiting',
        detail TEXT NOT NULL DEFAULT '', sha TEXT, updated REAL NOT NULL DEFAULT 0)""")
    con.execute("""CREATE TABLE IF NOT EXISTS scheduled_eval_batches (
        source TEXT NOT NULL, batch TEXT NOT NULL, sha256 TEXT NOT NULL, PRIMARY KEY (source,batch))""")
    con.execute("""CREATE TABLE IF NOT EXISTS scheduled_eval_recommendations (
        source TEXT NOT NULL, batch TEXT NOT NULL, position INTEGER NOT NULL,
        approval_key TEXT NOT NULL, fingerprint TEXT NOT NULL, scoped INTEGER NOT NULL,
        PRIMARY KEY (source,batch,position))""")
    con.execute("""CREATE TABLE IF NOT EXISTS telegram_product_review_cards (
        approval_key TEXT PRIMARY KEY, source TEXT NOT NULL, card_text TEXT NOT NULL, delivery TEXT NOT NULL,
        message_id INTEGER, receipt_json TEXT, remote_session TEXT NOT NULL, created_hkt TEXT NOT NULL)""")
    con.execute("""CREATE TABLE IF NOT EXISTS telegram_product_review_clicks (
        callback_id TEXT PRIMARY KEY, approval_key TEXT NOT NULL, decision TEXT NOT NULL, created REAL NOT NULL)""")
    con.execute("""CREATE TABLE IF NOT EXISTS telegram_product_review_display (
        source TEXT NOT NULL, message_id INTEGER NOT NULL, decision TEXT NOT NULL, receipt_json TEXT,
        PRIMARY KEY (source,message_id))""")
    con.execute("CREATE TABLE IF NOT EXISTS telegram_review_channels (source TEXT PRIMARY KEY)")
    con.execute("""CREATE TABLE IF NOT EXISTS telegram_review_options (
        approval_key TEXT PRIMARY KEY, labels TEXT NOT NULL)""")
    con.execute("""CREATE TABLE IF NOT EXISTS telegram_review_originals (
        approval_key TEXT PRIMARY KEY, message_id INTEGER NOT NULL)""")
    current = con.execute("SELECT sql FROM sqlite_master WHERE type='view' AND name='telegram_product_review_status'").fetchone()
    if not current or current[0].strip() != STATUS_VIEW.strip():
        con.execute("DROP VIEW IF EXISTS telegram_product_review_status")
        con.execute(STATUS_VIEW)


def choices(labels):
    if labels is None or labels == list(CHOICES.values()):
        return CHOICES
    if not 1 <= len(labels) <= 9 or any(not isinstance(v, str) or not v.strip() for v in labels):
        raise ValueError("supply one to nine nonempty option labels")
    if len(set(labels)) != len(labels) or "pending" in labels:
        raise ValueError("use distinct option labels and reserve 'pending' for an undecided card")
    return {f"review:opt:{i}": label for i, label in enumerate(labels)}


def render_card(approval_key, card_text, decision="pending", labels=None):
    legacy_footer = (f"请回复本条消息，发送「同意」「暂缓」或「拒绝」。也可直接发送编号和决定，"
                     f"例如「{approval_key} 暂缓」。本次回复只登记决定，实施另行安排。")
    body = card_text.replace(legacy_footer, "", 1).rstrip()
    status = "待审批" if decision == "pending" else f"已选择「{decision}」"
    buttons = [{"text": ("✓ " if label == decision else "") + label, "callback_data": data}
               for data, label in choices(labels).items()]
    return {"text": f"{body}\n\n{status} · 点下方按钮登记决定",
            "reply_markup": {"inline_keyboard": [buttons[i:i+3] for i in range(0, len(buttons), 3)]}}


def text_vote_card(con, source, parent_id, text):
    return con.execute("""SELECT c.card_text FROM telegram_product_review_cards c
        LEFT JOIN telegram_review_originals old USING (approval_key)
        LEFT JOIN telegram_review_options opts USING (approval_key)
        JOIN json_each(coalesce(opts.labels,'["同意","暂缓","拒绝"]')) option
        WHERE c.source=? AND c.delivery!='not_applicable' AND (
            ((c.message_id=? OR old.message_id=?) AND ?=option.value)
            OR ?=c.approval_key||' '||option.value) LIMIT 1""",
                       (source, parent_id, parent_id, text, text)).fetchone()


def record_click(con, source, message_id, callback_id, data):
    if not callback_id:
        return None
    card = con.execute("""SELECT c.approval_key,o.labels FROM telegram_product_review_cards c
                          LEFT JOIN telegram_review_options o USING (approval_key)
                          WHERE c.source=? AND c.message_id=? AND c.delivery='sent'""", (source, message_id)).fetchone()
    if not card:
        return None
    key = card[0]
    decision = choices(json.loads(card[1]) if card[1] else None).get(data)
    if not decision:
        return None
    inserted = con.execute("""INSERT INTO telegram_product_review_clicks VALUES (?,?,?,?)
                           ON CONFLICT(callback_id) DO NOTHING""", (callback_id, key, decision, time.time()))
    if not inserted.rowcount:
        original = con.execute("SELECT approval_key,decision FROM telegram_product_review_clicks WHERE callback_id=?",
                               (callback_id,)).fetchone()
        if tuple(original) != (key, decision):
            return None
    return con.execute("SELECT decision FROM telegram_product_review_status WHERE approval_key=?", (key,)).fetchone()[0]


def pending_cards(con, source):
    return con.execute("""SELECT c.approval_key,c.card_text || CASE
        WHEN e.phase IS NULL OR e.phase='waiting' THEN ''
        ELSE char(10)||char(10)||'执行：'||e.phase||' '||coalesce(substr(e.sha,1,12),'')||
             char(10)||substr(e.detail,1,240) END AS card_text,c.message_id,s.decision,o.labels
        FROM telegram_product_review_cards c JOIN telegram_product_review_status s USING (approval_key)
        LEFT JOIN telegram_review_options o USING (approval_key)
        LEFT JOIN telegram_review_execution e USING (approval_key)
        LEFT JOIN telegram_product_review_display d ON d.source=c.source AND d.message_id=c.message_id
        WHERE c.source=? AND c.delivery='sent' AND c.message_id IS NOT NULL
          AND (d.decision IS NULL OR d.decision!=s.decision OR
               json_extract(d.receipt_json,'$.legacy_force_reply')=1)
        ORDER BY c.message_id""", (source,)).fetchall()


def mark_rendered(con, source, message_id, decision, receipt=None):
    con.execute("""INSERT INTO telegram_product_review_display VALUES (?,?,?,?)
        ON CONFLICT(source,message_id) DO UPDATE SET decision=excluded.decision,receipt_json=excluded.receipt_json""",
                (source, message_id, decision, json.dumps(receipt, ensure_ascii=False)))

def register_receiver(con, source):
    con.execute("INSERT OR IGNORE INTO telegram_review_channels VALUES (?)", (source,))
    # A crash between Telegram accepting a send and its receipt being saved needs reconciliation.
    con.execute("UPDATE telegram_product_review_cards SET delivery='uncertain' WHERE source=? AND delivery='sending'",
                (source,))


def queue_replacement(con, key, message_id):
    row = con.execute("""SELECT 1 FROM telegram_product_review_cards WHERE approval_key=? AND message_id=?
                         AND delivery='sent'""", (key, message_id)).fetchone()
    if not row:
        return
    old = con.execute("INSERT OR IGNORE INTO telegram_review_originals VALUES (?,?)", (key, message_id))
    if old.rowcount:
        con.execute("UPDATE telegram_product_review_cards SET delivery='queued' WHERE approval_key=?", (key,))


def claim_outgoing(con, source):
    row = con.execute("""SELECT c.approval_key,c.card_text,s.decision,o.labels
        FROM telegram_product_review_cards c JOIN telegram_product_review_status s USING (approval_key)
        LEFT JOIN telegram_review_options o USING (approval_key)
        WHERE c.source=? AND c.delivery='queued' ORDER BY c.created_hkt,c.rowid LIMIT 1""", (source,)).fetchone()
    if row:
        cur = con.execute("""UPDATE telegram_product_review_cards SET delivery='sending'
                             WHERE approval_key=? AND delivery='queued'""", (row["approval_key"],))
        if cur.rowcount:
            return row
    return None


def save_delivery(con, source, key, decision, response):
    message_id = response["message_id"]
    cur = con.execute("""UPDATE telegram_product_review_cards SET delivery='sent', message_id=?,receipt_json=?
                         WHERE approval_key=? AND source=? AND delivery='sending'""",
                      (message_id, json.dumps(response, ensure_ascii=False), key, source))
    if cur.rowcount:
        mark_rendered(con, source, message_id, decision, response)


def enqueue(con, source, key, title, body, labels, batch, execution=None, memory=None):
    if not key or any(ch.isspace() for ch in key):
        raise ValueError("key must be a stable identifier without spaces")
    if not all(isinstance(value, str) and value.strip() for value in (title, body)):
        raise ValueError("title and body are required")
    if memory is not None:
        body += f"\n\n预期：{memory['prediction']}\n复验指标：{memory['metric']}"
    mapping = choices(labels)
    labels = list(mapping.values())
    if execution is not None:
        from telegram_review_executor import normalize_spec
        execution = normalize_spec(execution)
        if labels != list(CHOICES.values()):
            raise ValueError("executable proposals use the standard approval choices")
        body += (f"\n\n同意后由 Oracle Codex 实施并推送到 {execution['repository']}，分支 {execution['branch']}。"
                 f"\n改动范围：{', '.join(execution['paths'])}\n验收：{execution['acceptance']}"
                 f"\nGitHub Actions：{execution['workflow']}")
    text = f"{title.strip()}\n\n{body.strip()}\n\n审批编号 {key}"
    limit = 3500 if execution else 4096
    if any(len(render_card(key, text, value, labels)["text"].encode("utf-16-le")) // 2 > limit for value in labels):
        raise ValueError(f"{key}: shorten the card text to fit one Telegram message")
    existing = con.execute("""SELECT c.source,c.card_text,c.remote_session,c.delivery,o.labels
        FROM telegram_product_review_cards c LEFT JOIN telegram_review_options o USING (approval_key)
        WHERE c.approval_key=?""", (key,)).fetchone()
    if existing:
        old_labels = json.loads(existing["labels"]) if existing["labels"] else list(CHOICES.values())
        if existing["delivery"] == EVAL_DELIVERY or (
                existing["source"], existing["card_text"], existing["remote_session"], old_labels
        ) != (source, text, batch, labels):
            raise ValueError(f"{key}: this key already belongs to a different card")
    else:
        created = datetime.now(timezone.utc).isoformat()
        con.execute("""INSERT INTO telegram_product_review_cards
            (approval_key,source,card_text,delivery,remote_session,created_hkt) VALUES (?,?,?,'queued',?,?)""",
                    (key, source, text, batch, created))
        con.execute("INSERT INTO telegram_review_options VALUES (?,?)", (key, json.dumps(labels, ensure_ascii=False)))
        if execution is not None:
            con.execute("INSERT INTO telegram_review_execution(approval_key,spec) VALUES (?,?)",
                        (key, json.dumps(execution, ensure_ascii=False, sort_keys=True)))
    if memory is not None:
        ensure_memory_schema(con)
        link_memory(con, source, key, memory)


def eval_origin(batch):
    slot, _, host = batch.removeprefix("daily-eval-").partition("@")
    result = {"type": "scheduled_eval", "batch": batch, "slot": slot}
    if host:
        result["source_host"] = host
    return result


def status(con, source, key=None, batch=None):
    filters, params = ["c.source=?"], [source]
    if key is not None:
        filters.append("c.approval_key=?")
        params.append(key)
    if batch is not None:
        condition = "c.remote_session=? OR substr(c.approval_key,1,length(?)+1)=?||'-'"
        params.extend([batch, batch, batch])
        if con.execute("SELECT 1 FROM sqlite_master WHERE name='scheduled_eval_recommendations'").fetchone():
            condition += """ OR c.approval_key IN (
                SELECT approval_key FROM scheduled_eval_recommendations WHERE source=? AND batch=?)"""
            params.extend([source, batch])
        filters.append(f"({condition})")
    query = """SELECT s.approval_key,s.delivery,s.message_id,s.decision,s.reply_message_id,c.remote_session
        FROM telegram_product_review_status s JOIN telegram_product_review_cards c USING (approval_key)
        WHERE """ + " AND ".join(filters) + " ORDER BY c.created_hkt,c.rowid"
    results = [dict(row) for row in con.execute(query, params)]
    for row in results:
        original_batch = row.pop("remote_session")
        if row["delivery"] == EVAL_DELIVERY:
            row["origin"] = eval_origin(original_batch)
        job = con.execute("SELECT phase,detail,sha FROM telegram_review_execution WHERE approval_key=?",
                          (row["approval_key"],)).fetchone()
        if job:
            row["execution"] = dict(job)
    return results


def ensure_memory_schema(con):
    con.execute("""CREATE TABLE IF NOT EXISTS telegram_review_memory (
        approval_key TEXT PRIMARY KEY, details TEXT NOT NULL)""")
    con.execute("""CREATE TABLE IF NOT EXISTS telegram_review_observations (
        approval_key TEXT NOT NULL, day TEXT NOT NULL, details TEXT NOT NULL, recorded_at TEXT NOT NULL,
        PRIMARY KEY (approval_key, day, details))""")


def required_text(data, field):
    value = data.get(field)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} must be nonempty text")
    return value.strip()


def normalize_memory(data):
    if not isinstance(data, dict):
        raise ValueError("memory must be an object")
    memory = {field: required_text(data, field) for field in MEMORY_FIELDS}
    if "model" in data:
        memory["model"] = required_text(data, "model")
    return memory


def link_memory(con, source, key, memory):
    card = con.execute("SELECT 1 FROM telegram_product_review_cards WHERE source=? AND approval_key=?",
                       (source, key)).fetchone()
    if not card:
        raise ValueError(f"{key}: no card on this Telegram route")
    current = con.execute("SELECT details FROM telegram_review_memory WHERE approval_key=?", (key,)).fetchone()
    if current:
        if json.loads(current["details"]) != memory:
            raise ValueError(f"{key}: this card already has different memory")
        return
    con.execute("INSERT INTO telegram_review_memory VALUES (?,?)", (key, json.dumps(memory, ensure_ascii=False)))


def publication_time(job):
    if job and job["phase"] == "published" and job["updated"] > 0:
        return datetime.fromtimestamp(job["updated"], timezone.utc)
    return None


def normalize_observation(data, now):
    if not isinstance(data, dict):
        raise ValueError("observation must be an object")
    observation = {field: required_text(data, field) for field in ("approval_key", "day", "evidence", "finding")}
    observation["day"] = date.fromisoformat(observation["day"]).isoformat()
    if observation["day"] > now.astimezone(HKT).date().isoformat():
        raise ValueError("observation day cannot be in the future")
    for field in ("eligible", "affected"):
        value = data.get(field)
        if field not in data or (value is not None and (type(value) is not int or value < 0)):
            raise ValueError(f"observation {field} must be a nonnegative integer or null")
        observation[field] = value
    eligible, affected = observation["eligible"], observation["affected"]
    if eligible is not None and affected is not None and affected > eligible:
        raise ValueError("observation affected cannot exceed eligible")
    finding = observation["finding"]
    if eligible is None or affected is None:
        allowed = ("unknown",)
    elif eligible == 0:
        allowed = ("no_sample",)
    else:
        allowed = ("observed", "improved", "unchanged", "regressed")
    if finding not in allowed:
        raise ValueError(f"observation finding must be one of {', '.join(allowed)} for these counts")
    if "baseline" in data or finding in ("improved", "unchanged", "regressed"):
        baseline = data.get("baseline")
        if not isinstance(baseline, dict):
            raise ValueError("comparison requires a baseline object")
        baseline_eligible, baseline_affected = baseline.get("eligible"), baseline.get("affected")
        if (type(baseline_eligible) is not int or baseline_eligible <= 0 or
                type(baseline_affected) is not int or not 0 <= baseline_affected <= baseline_eligible):
            raise ValueError("baseline needs positive eligibility and a valid affected count")
        observation["baseline"] = {
            "eligible": baseline_eligible, "affected": baseline_affected, "evidence": required_text(baseline, "evidence"),
        }
        if finding in ("improved", "unchanged", "regressed"):
            difference = affected * baseline_eligible - baseline_affected * eligible
            expected = "improved" if difference < 0 else "regressed" if difference > 0 else "unchanged"
            if finding != expected:
                raise ValueError(f"observed and baseline affected rates imply {expected}")
    if "version" not in data:
        raise ValueError("observation version is required; use null when unknown")
    observation["version"] = None if data["version"] is None else required_text(data, "version")
    for field in ("exposure_evidence", "supersedes"):
        if field in data:
            observation[field] = required_text(data, field)
    if data.get("observed_at") is not None:
        at = datetime.fromisoformat(required_text(data, "observed_at").replace("Z", "+00:00"))
        if at.tzinfo is None or at.astimezone(HKT).date().isoformat() != observation["day"]:
            raise ValueError("observation observed_at must include an offset and fall on its HKT day")
        if at > now:
            raise ValueError("observation observed_at cannot be in the future")
        observation["observed_at"] = at.astimezone(timezone.utc).isoformat()
    return observation


def record_observations(con, source, items):
    if not isinstance(items, list):
        raise ValueError("review JSON must contain an observations array")
    recorded = 0
    for item in items:
        now = datetime.now(timezone.utc)
        observation = normalize_observation(item, now)
        key, day = observation["approval_key"], observation["day"]
        job = con.execute("""SELECT e.phase,e.sha,e.updated
            FROM telegram_product_review_cards c JOIN telegram_review_memory m USING (approval_key)
            LEFT JOIN telegram_review_execution e USING (approval_key)
            WHERE c.source=? AND c.approval_key=?""", (source, key)).fetchone()
        if not job:
            raise ValueError(f"{key}: observations require a linked card on this Telegram route")
        details = json.dumps(observation, ensure_ascii=False, sort_keys=True)
        previous = con.execute("""SELECT details,recorded_at FROM telegram_review_observations
            WHERE approval_key=? AND day=? ORDER BY rowid DESC""", (key, day)).fetchall()
        if any(row["details"] == details for row in previous):
            continue
        supersedes = observation.get("supersedes")
        if supersedes is not None and (not previous or supersedes != previous[0]["recorded_at"]):
            raise ValueError(f"{key}: supersedes must match the current observation's recorded_at for {day}")
        if previous:
            latest = json.loads(previous[0]["details"])
            latest.pop("supersedes", None)
            new_evidence = {field: value for field, value in observation.items() if field != "supersedes"}
            if new_evidence == latest:
                raise ValueError(f"{key}: a correction must change the observation for {day}")
            allows_late_samples = latest["finding"] == "unknown" or (
                latest["finding"] == "no_sample" and observation["finding"] != "unknown")
            if not supersedes and not allows_late_samples:
                raise ValueError(f"{key}: a conclusive observation already exists for {day}")
        eligible, affected = observation["eligible"], observation["affected"]
        if eligible is not None or affected is not None:
            published = publication_time(job)
            if published is None:
                raise ValueError(f"{key}: measured observations require confirmed publication")
            published_day = published.astimezone(HKT).date().isoformat()
            at = observation.get("observed_at")
            if (day < published_day or (day == published_day and at is None)
                    or (at is not None and datetime.fromisoformat(at) < published)):
                raise ValueError(f"{key}: measured observations must cover time after publication")
        if (eligible or 0) > 0 or (affected or 0) > 0:
            version = observation["version"]
            if not version or (version != job["sha"] and not observation.get("exposure_evidence")):
                raise ValueError(f"{key}: positive exposure requires the observed published SHA or a version with exposure_evidence")
        con.execute("INSERT INTO telegram_review_observations VALUES (?,?,?,?)",
                    (key, day, details, now.isoformat()))
        recorded += 1
    return {"source": source, "recorded": recorded, "replayed": len(items) - recorded}


def eval_digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def submit_eval(con, source, batch, report):
    from telegram_review_executor import normalize_spec

    slot = eval_origin(batch)["slot"]
    if not re.fullmatch(r"daily-eval-[0-9]{4}-[0-9]{2}-[0-9]{2}-(09|21)(?:@[A-Za-z0-9_][A-Za-z0-9._-]*)?", batch):
        raise ValueError("use a daily-eval-YYYY-MM-DD-HH batch with an optional @host suffix for a 09 or 21 HKT slot")
    slot_at = datetime.strptime(slot, "%Y-%m-%d-%H").replace(tzinfo=HKT)
    if slot < FIRST_EVAL_SLOT or slot_at > datetime.now(HKT):
        raise ValueError(f"{slot}: evaluation slot is outside the active schedule")
    if not isinstance(report, dict) or not isinstance(report.get("recommendations"), list):
        raise ValueError("review JSON must contain a recommendations array")
    if report.get("review_slot_hkt", slot) != slot:
        raise ValueError(f"{slot}: review slot does not match the batch")
    ensure_schema(con)
    ensure_memory_schema(con)
    digest = eval_digest(report)
    previous = con.execute("SELECT sha256 FROM scheduled_eval_batches WHERE source=? AND batch=?",
                           (source, batch)).fetchone()
    if previous and previous["sha256"] != digest:
        raise ValueError(f"{batch}: this slot already has a different submitted review")
    observations = record_observations(con, source, report.get("observations", []))
    if not previous:
        con.execute("INSERT INTO scheduled_eval_batches VALUES (?,?,?)", (source, batch, digest))
        for position, item in enumerate(report["recommendations"], 1):
            if not isinstance(item, dict):
                raise ValueError(f"recommendation {position} must be an object")
            title, change = (required_text(item, field) for field in ("title", "change"))
            memory = normalize_memory(item.get("memory"))
            spec = normalize_spec(item["execution"]) if item.get("execution") is not None else None
            fingerprint = eval_digest([memory["problem_id"], change, spec])
            existing = con.execute("""SELECT approval_key FROM scheduled_eval_recommendations
                WHERE source=? AND fingerprint=? ORDER BY batch,position LIMIT 1""", (source, fingerprint)).fetchone()
            key = existing["approval_key"] if existing else f"{batch}-job-{position}"
            if not existing:
                body = f"{title}\n\n{change}"
                if item.get("impact"):
                    body += f"\n\n影响：{required_text(item, 'impact')}"
                body += f"\n\n改动缘由：{memory['rationale']}\n依据：{memory['evidence']}\n预期：{memory['prediction']}\n复验指标：{memory['metric']}"
                con.execute("""INSERT INTO telegram_product_review_cards
                    (approval_key,source,card_text,delivery,remote_session,created_hkt) VALUES (?,?,?,?,?,?)""",
                            (key, source, body, EVAL_DELIVERY, batch, datetime.now(timezone.utc).isoformat()))
                link_memory(con, source, key, memory)
                if spec is not None:
                    con.execute("INSERT INTO telegram_review_execution(approval_key,spec) VALUES (?,?)",
                                (key, json.dumps(spec, ensure_ascii=False, sort_keys=True)))
            con.execute("INSERT INTO scheduled_eval_recommendations VALUES (?,?,?,?,?,?)",
                        (source, batch, position, key, fingerprint, int(spec is not None)))
    receipts = con.execute("""SELECT approval_key,scoped FROM scheduled_eval_recommendations
        WHERE source=? AND batch=? ORDER BY position""", (source, batch)).fetchall()
    return dict(observations, batch=batch, slot=slot, recommendations=len(receipts),
                jobs=len({row["approval_key"] for row in receipts if row["scoped"]}),
                status=status(con, source, batch=batch))


def history(con, source, problem_id=None):
    tables = {row[0] for row in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    memory = {}
    if "telegram_review_memory" in tables:
        memory = {row["approval_key"]: json.loads(row["details"]) for row in con.execute("""
            SELECT m.* FROM telegram_review_memory m JOIN telegram_product_review_cards c USING (approval_key)
            WHERE c.source=?""", (source,))}
    observations = {}
    if "telegram_review_observations" in tables:
        for row in con.execute("""SELECT o.* FROM telegram_review_observations o
            JOIN telegram_product_review_cards c USING (approval_key)
            WHERE c.source=? ORDER BY o.day,o.rowid""", (source,)):
            entry = json.loads(row["details"])
            entry["recorded_at"] = row["recorded_at"]
            observations.setdefault(row["approval_key"], {}).setdefault(row["day"], []).append(entry)

    jobs = {}
    if "telegram_review_execution" in tables:
        jobs = {row["approval_key"]: row for row in con.execute("""
            SELECT e.* FROM telegram_review_execution e JOIN telegram_product_review_cards c USING (approval_key)
            WHERE c.source=?""", (source,))}
    problems, unlinked = {}, []
    for row in con.execute("""SELECT s.*,c.source,c.remote_session AS batch,c.created_hkt AS created_at,c.card_text
        FROM telegram_product_review_status s JOIN telegram_product_review_cards c USING (approval_key)
        WHERE c.source=? ORDER BY c.created_hkt,c.rowid""", (source,)):
        key = row["approval_key"]
        details, job = memory.get(key), jobs.get(key)
        if problem_id is not None and (details is None or details["problem_id"] != problem_id):
            continue
        if details is None and not (row["batch"] or job):
            continue
        attempt = dict(row)
        if row["delivery"] == EVAL_DELIVERY:
            attempt["origin"] = eval_origin(row["batch"])
        attempt["title"] = row["card_text"].split("\n\n", 1)[0]
        attempt["memory"] = details
        attempt["observations"] = [
            dict(revisions[-1], prior_revisions=revisions[:-1])
            for revisions in observations.get(key, {}).values()
        ]
        if job:
            published = publication_time(job)
            attempt["execution"] = {
                "spec": json.loads(job["spec"]), "phase": job["phase"], "detail": job["detail"], "sha": job["sha"],
                "published_at": published.isoformat() if published else None,
            }
        if details:
            problems.setdefault(details["problem_id"], []).append(attempt)
        else:
            unlinked.append(attempt)
    return {"source": source, "problems": [{"problem_id": key, "attempts": attempts}
                                           for key, attempts in problems.items()], "unlinked": unlinked}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=Path(__file__).resolve().parent / "data" / "tasks.sqlite3")
    parser.add_argument("--source", help="registered Telegram route (needed only if several exist)")
    sub = parser.add_subparsers(dest="command", required=True)
    single = sub.add_parser("send", help="queue one card; reuse the same key on retry")
    for arg in ("key", "title", "body"):
        single.add_argument("--" + arg, required=True)
    single.add_argument("--options", nargs="+", help="one to nine labels; default: 同意 暂缓 拒绝")
    single.add_argument("--execution-file", type=Path, help="JSON specifying repository, branch, paths, workflow and acceptance")
    single.add_argument("--memory-file", type=Path, help="JSON specifying problem memory and the prediction to review")
    batch = sub.add_parser("send-review", help="queue each recommendation in an Oracle Codex review JSON")
    batch.add_argument("--batch", required=True, help="stable batch ID; cards use ID-1, ID-2, …")
    batch.add_argument("--file", type=Path, required=True)
    evaluation = sub.add_parser("submit-eval", help="record a validated scheduled evaluation and queue its scoped changes")
    evaluation.add_argument("--batch", required=True)
    evaluation.add_argument("--file", type=Path, required=True)
    archive = sub.add_parser("local-reviews", help="read source-host findings for an HKT review date")
    archive.add_argument("--date", type=date.fromisoformat, required=True)
    archive.add_argument("--root", type=Path, default=Path.home() / ".local/share/yonclaw-eval-sync-v1/reviews")
    view = sub.add_parser("status", help="read sent message IDs and actual owner choices")
    selected = view.add_mutually_exclusive_group()
    selected.add_argument("--key")
    selected.add_argument("--batch")
    history_parser = sub.add_parser("history", help="read problem attempts and observations for this Telegram route")
    history_parser.add_argument("--problem-id")
    link = sub.add_parser("link-memory", help="attach problem memory to an existing card without sending it again")
    link.add_argument("--key", required=True)
    link.add_argument("--file", type=Path, required=True)
    observe = sub.add_parser("observe-review", help="record observations without queuing any cards")
    observe.add_argument("--file", type=Path, required=True)
    args = parser.parse_args()
    if args.command == "local-reviews":
        reviews = []
        for path in sorted(args.root.glob(f"*/{args.date.isoformat()}-*.json")):
            report = json.loads(path.read_text(encoding="utf-8-sig"))
            reviews.append({"source_host": path.parent.name, "review_slot_hkt": path.stem,
                            "business_findings": report.get("business_findings"), "archive": str(path)})
        print(json.dumps({"review_date_hkt": args.date.isoformat(), "reviews": reviews}, ensure_ascii=False, indent=2))
        return
    read_only = args.command in ("status", "history")
    con = sqlite3.connect(args.db.resolve().as_uri() + ("?mode=ro" if read_only else "?mode=rw"),
                          uri=True, timeout=30)
    con.row_factory = sqlite3.Row
    try:
        with con:
            con.execute("BEGIN" if read_only else "BEGIN IMMEDIATE")
            sources = [r[0] for r in con.execute("SELECT source FROM telegram_review_channels")]
            source = args.source or (sources[0] if len(sources) == 1 else None)
            if source not in sources:
                raise ValueError("select one registered bridge with --source; verify the Telegram bridge is running")
            if args.command == "send":
                spec = json.loads(args.execution_file.read_text(encoding="utf-8-sig")) if args.execution_file else None
                memory = normalize_memory(json.loads(args.memory_file.read_text(encoding="utf-8-sig"))) if args.memory_file else None
                enqueue(con, source, args.key, args.title, args.body, args.options, "", spec, memory)
                result = status(con, source, key=args.key)
            elif args.command == "send-review":
                report = json.loads(args.file.read_text(encoding="utf-8-sig"))
                items = report.get("recommendations") if isinstance(report, dict) else None
                if not isinstance(items, list):
                    raise ValueError("review JSON must contain a recommendations array")
                for i, item in enumerate(items, 1):
                    if not isinstance(item, dict):
                        raise ValueError(f"recommendation {i} must be an object")
                    body = item.get("change")
                    if body and item.get("impact"):
                        body = f"{body}\n\n影响：{item['impact']}"
                    key = f"{args.batch}-{i}"
                    memory = normalize_memory(item["memory"]) if "memory" in item else None
                    enqueue(con, source, key, item.get("title"), body, None, args.batch, item.get("execution"), memory)
                if "observations" in report:
                    ensure_memory_schema(con)
                    record_observations(con, source, report["observations"])
                result = status(con, source, batch=args.batch)
            elif args.command == "observe-review":
                report = json.loads(args.file.read_text(encoding="utf-8-sig"))
                ensure_memory_schema(con)
                result = record_observations(con, source, report.get("observations") if isinstance(report, dict) else None)
            elif args.command == "submit-eval":
                report = json.loads(args.file.read_text(encoding="utf-8-sig"))
                result = submit_eval(con, source, args.batch, report)
            elif args.command == "link-memory":
                memory = normalize_memory(json.loads(args.file.read_text(encoding="utf-8-sig")))
                ensure_memory_schema(con)
                link_memory(con, source, args.key, memory)
                result = status(con, source, key=args.key)
            elif args.command == "history":
                result = history(con, source, args.problem_id)
            else:
                result = status(con, source, args.key, args.batch)
        print(json.dumps(result, ensure_ascii=False, indent=2))
    finally:
        con.close()


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, sqlite3.Error) as error:
        sys.exit(str(error))
