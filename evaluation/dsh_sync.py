"""Ship native DSH browser events and independent Recorder observations to an Eval ledger."""
import argparse
from collections import Counter
from contextlib import closing
from datetime import datetime, timedelta, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import re
import sqlite3
import time
from uuid import uuid4


BROWSER_CAPTURE_VERSION = 2
BROWSER_MCP = re.compile(
    r"(?:^|[-_])(?:browsers?|playwright|puppeteer|selenium|browserbase|browserless|"
    r"chrome[-_]devtools|cdp)(?:$|[-_])"
)
SHELL_TOOLS = {"bash", "pwsh", "powershell", "shell", "shell_command", "exec_command", "terminal"}
SHELL_COMMAND = (
    r"""(?:^|[\n;&|])\s*(?:&\s*)?(?:(?:npx|pnpm\s+exec|bunx)\s+(?:-y\s+)?)?"""
    # Only a quoted executable may have spaces in its directory.
    r"""(?:"(?:[^"\n]*[\\/])?|'(?:[^'\n]*[\\/])?|(?:[^\s"';|]*[\\/])?)"""
)
BROWSER_CLI = re.compile(
    SHELL_COMMAND + r"""(?P<driver>ego-browser|agent-browser|playwright-cli|playwright)(?:\.(?:exe|cmd|ps1))?["']?[ \t]+"""
    r"(?:(?:--?[^\s]+)[ \t]+)*(?:nodejs|open|goto|navigate|click|dblclick|fill|type|press|"
    r"select|upload|hover|scroll|wait|snapshot|screenshot|eval|evaluate|tab|close|"
    r"check|uncheck|codegen|pdf|test|run-code|connect|cookies|storage|network)\b",
    re.IGNORECASE,
)
BROWSER_HELPER = re.compile(
    SHELL_COMMAND + r"""(?:node|nodejs)(?:\.exe)?["']?[ \t]+["']?(?:[^;|\n"']*[\\/])?"""
    r"""(?P<driver>(?:sample-(?:workbench|template|bill-query)|ys-(?:page|locate|transfer)|"""
    r"""yonyou-(?:nav|view|branch|publish-node)|ego-network)\.mjs)(?=[ \t"']|$)""",
    re.IGNORECASE,
)
BROWSER_SCRIPT = re.compile(
    SHELL_COMMAND + r"""(?:node|nodejs|python(?:3)?|py)(?:\.exe)?["']?[ \t]+(?:-[ce]\b|-\s|<<)""",
    re.IGNORECASE,
)
BROWSER_SCRIPT_DRIVER = re.compile(
    r"""(?:\bfrom\s+["']?|\bimport\s+["']?|\b(?:import|require)\(\s*["'])(?P<driver>"""
    r"playwright|puppeteer(?:-core)?|selenium|@playwright/test)(?=[\s./'\"]|$)"
)
BROWSER_LAUNCH = re.compile(
    SHELL_COMMAND + r"""(?P<driver>chrome|chromium|msedge|firefox|google-chrome)(?:\.exe)?["']?[ \t]+"""
    r"""[^\n;&|]*(?:https?://|--(?:dump-dom|screenshot|print-to-pdf|headless|remote-debugging-port|remote-debugging-pipe)\b)""",
    re.IGNORECASE,
)
OPEN_BROWSER = re.compile(
    SHELL_COMMAND + r"""(?P<driver>open|xdg-open|start|start-process)[ \t]+"""
    r"""(?:-FilePath[ \t]+|""[ \t]+)?["']?https?://""",
    re.IGNORECASE,
)


def encode(obj):
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def digest(data):
    return hashlib.sha256(data).hexdigest()


def timestamp(value):
    parsed = datetime.fromisoformat(value.replace(" +", "+").replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError(f"timezone required: {value}")
    return int(parsed.timestamp() * 1000)


def now_ms():
    return time.time_ns() // 1_000_000


def atomic_write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{uuid4().hex}.tmp")
    with tmp.open("xb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(tmp, path)


def unpack(value):
    if isinstance(value, str):
        try:
            value = json.loads(value.removeprefix("Error: "), strict=False)
        except ValueError:
            return {}
    return value if isinstance(value, dict) else {}


def browser_tool(name, args):
    if name.startswith(("mcp__browser-ai__", "mcp__browser_ai__")):
        return name.rsplit("__", 1)[-1], "browser_ai"
    if name.startswith("mcp__"):
        server, separator, tool = name.removeprefix("mcp__").partition("__")
        if separator and (BROWSER_MCP.search(server.lower()) or BROWSER_MCP.match(tool.lower())):
            return name, "browser_mcp"
    if name.lower() in SHELL_TOOLS:
        command = args.get("command") or args.get("cmd")
        if isinstance(command, str):
            match = (BROWSER_CLI.search(command) or BROWSER_HELPER.search(command)
                     or BROWSER_LAUNCH.search(command) or OPEN_BROWSER.search(command))
            if match is None and BROWSER_SCRIPT.search(command):
                match = BROWSER_SCRIPT_DRIVER.search(command)
            if match:
                return match["driver"].lower(), "shell_browser"
    return None, None


def browser_event(row, session, calls):
    kind, data = row["type"], row.get("data", {})
    error_message = None
    cache_facts = []
    if kind == "tool/call":
        name = data.get("name", "")
        args = unpack(data.get("arguments"))
        tool, source = browser_tool(name, args)
        if source is None:
            return
        call_id = data["callId"]
        run_id = args.get("runId") if source == "browser_ai" else None
        requested = args.get("outcome") if source == "browser_ai" else None
        calls[call_id] = (tool, run_id, requested, source, name)
        is_error = code = None
    elif kind == "tool/result":
        msg = data.get("message", {})
        call_id = msg.get("toolCallId") or (msg.get("source") or {}).get("callId")
        if call_id not in calls:
            return
        tool, run_id, requested, source, name = calls[call_id]
        is_error = msg.get("isError")
        code = None
        if source == "browser_ai":
            for part in msg.get("content") or []:
                payload = unpack(part.get("text", part))
                facts = unpack(payload.get("data", payload)).get("scriptCacheEval")
                if isinstance(facts, list):
                    cache_facts.extend(fact for fact in facts if isinstance(fact, dict))
        if is_error or (source == "browser_ai" and tool == "run_begin" and not run_id):
            for part in msg.get("content") or []:
                payload = unpack(part.get("text"))
                body = unpack(payload.get("data", payload))
                error = unpack(body.get("error"))
                code = body.get("code") or error.get("code")
                if is_error and source == "browser_ai":
                    error_message = body.get("message") or error.get("message") or error_message
                if source == "browser_ai":
                    run_id = run_id or body.get("runId")
                if code or run_id:
                    break
    else:
        return
    event = dict(session=session, seq=row["seq"], time=row["time"], kind=kind,
                 tool=tool, call_id=call_id, run_id=run_id, requested=requested,
                 is_error=is_error, error_code=code)
    if not name.startswith("mcp__browser-ai__"):
        event.update(browser_source=source, tool_name=name)
    if isinstance(error_message, str) and error_message:
        event["error_message"] = error_message
    if cache_facts:
        event["script_cache_eval"] = cache_facts
    return event


def scan(path, last_seq, since):
    import zstandard  # Only the Windows collector reads compressed sessions.

    events, calls = [], {}
    high_seq = last_seq
    with path.open("rb") as stream, zstandard.ZstdDecompressor().stream_reader(
            stream, read_across_frames=True) as frames, io.BufferedReader(frames) as lines:
        header = next(lines, b"")
        if not header.endswith(b"\n"):
            return events, high_seq, False
        meta = json.loads(header)
        if meta.get("type") != "session" or meta.get("version") != 4:
            raise ValueError(f"unsupported DSH session header in {path}")
        for line in lines:
            if not line.endswith(b"\n"):
                return events, high_seq, False
            row = json.loads(line)
            seq = row.get("seq")
            if not isinstance(seq, int):
                continue
            high_seq = max(high_seq, seq)
            # Rebuild the call map before the cursor for results spanning two uploads.
            if row["type"] == "tool/call" or (seq > last_seq and row["type"] == "tool/result"):
                event = browser_event(row, meta["id"], calls)
                if event and seq > last_seq and event["time"] >= since:
                    events.append(event)
    return events, high_seq, True


def recorder_observations(path, watch, finished, observed_at):
    pending = set(finished) | {rid for rid, previous in watch.items()
                                if previous["state"] not in ("completed", "failed", "abandoned")}
    if not pending:
        return [], {"checked": 0, "missing": []}
    rows, missing = [], []
    try:
        db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    except sqlite3.OperationalError as exc:
        return [], {"checked": 0, "missing": sorted(pending), "error": str(exc)}
    with closing(db), db:
        db.execute("BEGIN")
        for rid in sorted(pending):
            persisted = db.execute("SELECT json FROM entities WHERE kind='run' AND id=?", (rid,)).fetchone()
            if not persisted:
                missing.append(rid)
                continue
            run = json.loads(persisted[0])
            refs = [{"criterion": ref.get("criterionId"), "observation": ref.get("observationId")}
                    for ref in (run.get("feedback") or {}).get("verification", [])]
            row = dict(run_id=rid, state=run["state"], outcome=run.get("outcome"),
                       updated=run.get("updatedAt"), verification_refs=refs,
                       source="browser-ai Recorder")
            signature = digest(encode(row).encode())
            if watch.get(rid, {}).get("signature") != signature or rid in finished:
                rows.append(dict(row, observed_at=observed_at))
            watch[rid] = dict(state=row["state"], signature=signature)
    return rows, {"checked": len(pending), "missing": missing}


def baseline_rows(path):
    baseline = json.loads(path.read_text(encoding="utf-8-sig"))
    observed = timestamp(baseline["recorded_hkt"])
    return [dict(run_id=r["run"], observed_at=observed, state=r["state"],
                 outcome=r.get("outcome"), updated=r.get("updated"),
                 verification_refs=r["verification_refs"], source=baseline["source"])
            for r in baseline["runs"] if not r.get("error") and r.get("state")]


def local_db(directory):
    directory.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(directory / "collector.sqlite", timeout=90)
    db.execute("CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT NOT NULL)")
    db.execute("BEGIN IMMEDIATE")
    return db


def read_key(db, key, default=None):
    row = db.execute("SELECT v FROM kv WHERE k=?", (key,)).fetchone()
    return json.loads(row[0]) if row else default


def save_key(db, key, value):
    db.execute("INSERT OR REPLACE INTO kv VALUES (?,?)", (key, encode(value)))


def collect(args):
    with closing(local_db(args.state_dir)) as db, db:
        batch = read_key(db, "pending")
        if batch is None:
            since = timestamp(args.since)
            if not args.sessions.is_dir():
                raise FileNotFoundError(args.sessions)
            state = read_key(db, "cursor", dict(files={}, watch={}, baseline=None))
            identity = [args.host, str(args.sessions.resolve()), since]
            if state.setdefault("identity", identity) != identity:
                raise ValueError("use a separate state directory for another source or bootstrap date")
            events = []
            active = 0
            for path in sorted(args.sessions.rglob("session.v4.jsonl.zstd")):
                stat = path.stat()
                if stat.st_mtime_ns // 1_000_000 < since:
                    continue
                active += 1
                key = str(path.relative_to(args.sessions))
                previous = state["files"].get(key, {})
                backfill = previous.get("browser_capture_version") != BROWSER_CAPTURE_VERSION
                stamp = [stat.st_size, stat.st_mtime_ns]
                if not backfill and previous.get("stamp") == stamp:
                    continue
                # A rewritten file can replay native rows. Oracle checks their identity.
                seq = previous.get("seq", -1) if stat.st_size >= previous.get("size", 0) else -1
                # On migration, the legacy cursor covers native events only. Track
                # the acknowledged complete prefix for newly recognized routes.
                start = previous.get("backfill_seq", -1) if backfill and seq >= 0 else seq
                additions, high, complete = scan(path, start, since)
                # Older cursors include skipped routes, so include those below the old sequence.
                events.extend(e for e in additions if e["seq"] > seq or e.get("browser_source"))
                state["files"][key] = dict(
                    stamp=stamp if complete else None, size=stat.st_size, seq=max(seq, high),
                    browser_capture_version=BROWSER_CAPTURE_VERSION if complete else previous.get("browser_capture_version"),
                )
                if backfill and not complete:
                    state["files"][key]["backfill_seq"] = high
            finished = {e["run_id"] for e in events if e["run_id"] and
                        (e["tool"] == "run_finish" or e["run_id"] not in state["watch"])}
            observations = []
            if args.baseline and args.baseline.exists():
                fingerprint = digest(args.baseline.read_bytes())
                if fingerprint != state["baseline"]:
                    observations = baseline_rows(args.baseline)
                    state["baseline"] = fingerprint
                    finished.update(r["run_id"] for r in observations)
            for rid in finished:
                state["watch"].setdefault(rid, {"state": "unobserved"})
            captured = now_ms()
            live, coverage = recorder_observations(args.recorder, state["watch"], finished, captured)
            data = dict(schema=1, host=args.host, harness="dsh", captured_at=captured,
                        since=since, active_source_files=active, recorder=coverage,
                        browser_capture_version=BROWSER_CAPTURE_VERSION,
                        events=events, observations=observations + live)
            batch = dict(packet=data, next_state=state)
            save_key(db, "pending", batch)
        wire = encode(batch["packet"]).encode()
        atomic_write(args.packet, wire)
    hkt = timezone(timedelta(hours=8))
    days = sorted({datetime.fromtimestamp(e["time"] / 1000, hkt).date().isoformat()
                   for e in batch["packet"]["events"]})
    return dict(sha256=digest(wire), events=len(batch["packet"]["events"]),
                observations=len(batch["packet"]["observations"]), event_days=days)


def ack(args):
    with closing(local_db(args.state_dir)) as db, db:
        pending = read_key(db, "pending")
        if pending is None:
            if read_key(db, "last_ack") != args.sha256:
                raise ValueError("no pending packet for this receipt")
        else:
            if digest(encode(pending["packet"]).encode()) != args.sha256:
                raise ValueError("receipt does not match the pending packet")
            save_key(db, "cursor", pending["next_state"])
            save_key(db, "last_ack", args.sha256)
            db.execute("DELETE FROM kv WHERE k='pending'")
    return {"sha256": args.sha256}


SCHEMA = """
CREATE TABLE IF NOT EXISTS packets (
 sha256 TEXT PRIMARY KEY, host TEXT, harness TEXT, captured INTEGER,
 received INTEGER, coverage TEXT);
CREATE TABLE IF NOT EXISTS events (
 host TEXT, harness TEXT, session TEXT, seq INTEGER, time INTEGER, kind TEXT,
 tool TEXT, call_id TEXT, data TEXT, PRIMARY KEY(host,harness,session,seq));
CREATE INDEX IF NOT EXISTS event_window ON events(host,harness,time);
CREATE INDEX IF NOT EXISTS call_lookup ON events(host,harness,session,call_id,kind);
CREATE TABLE IF NOT EXISTS observations (
 host TEXT, harness TEXT, run_id TEXT, observed INTEGER, source TEXT, data TEXT,
 PRIMARY KEY(host,harness,run_id,observed,source));
"""


HEARTBEAT_DB = Path.home() / ".local/share/yonclaw-eval-sync-v1/ledger.sqlite"
HEARTBEAT_SCHEMA = """CREATE TABLE IF NOT EXISTS ssh_heartbeats (
    host TEXT NOT NULL, received INTEGER NOT NULL, destination TEXT NOT NULL, source TEXT NOT NULL,
    PRIMARY KEY(host,source))"""


def record_ssh(db, host, source):
    connection = os.environ.get("SSH_CONNECTION", "").split()
    if len(connection) != 4:
        return None
    received = now_ms()
    db.execute(HEARTBEAT_SCHEMA)
    db.execute("""INSERT INTO ssh_heartbeats(host,received,destination,source) VALUES (?,?,?,?)
        ON CONFLICT(host,source) DO UPDATE SET received=excluded.received,
          destination=excluded.destination""",
               (host, received, connection[2], source))
    return {"host": host, "received": received, "destination": connection[2], "source": source}


def heartbeat(args):
    args.db.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(args.db, timeout=10)) as db, db:
        receipt = record_ssh(db, args.host, "heartbeat")
        if receipt is None:
            raise ValueError("heartbeat must be invoked through SSH")
        return receipt


def ingest(args):
    raw = args.packet.read_bytes()
    if digest(raw) != args.sha256:
        raise ValueError("packet hash mismatch")
    packet = json.loads(raw)
    if packet.get("schema") != 1 or packet.get("harness") != "dsh" or not packet.get("host"):
        raise ValueError("invalid packet")
    prefix = (packet["host"], packet["harness"])
    args.db.parent.mkdir(parents=True, exist_ok=True)
    counts = dict(sha256=args.sha256, events_inserted=0, observations_inserted=0)
    with closing(sqlite3.connect(args.db, timeout=60)) as db, db:
        db.executescript(SCHEMA)
        db.execute("BEGIN IMMEDIATE")
        record_ssh(db, packet["host"], "ingest")
        if db.execute("SELECT 1 FROM packets WHERE sha256=?", (args.sha256,)).fetchone():
            return counts
        for row in packet["events"]:
            pk = prefix + (row["session"], row["seq"])
            data = encode(row)
            cur = db.execute("INSERT OR IGNORE INTO events VALUES (?,?,?,?,?,?,?,?,?)",
                             pk + (row["time"], row["kind"], row["tool"], row["call_id"], data))
            if not cur.rowcount:
                old = db.execute("SELECT data FROM events WHERE host=? AND harness=? AND session=? AND seq=?", pk)
                previous = json.loads(old.fetchone()[0])
                if previous != row:
                    # Older collectors preserved the error code but omitted its native message.
                    before = previous.pop("error_message", None)
                    current = row.get("error_message")
                    if previous != {k: v for k, v in row.items() if k != "error_message"} or (
                            before and current and before != current):
                        raise ValueError(f"conflicting native event {pk}")
                    if current and not before:
                        db.execute("UPDATE events SET data=? WHERE host=? AND harness=? AND session=? AND seq=?",
                                   (data,) + pk)
            counts["events_inserted"] += cur.rowcount
        for row in packet["observations"]:
            pk = prefix + (row["run_id"], row["observed_at"], row["source"])
            data = encode(row)
            cur = db.execute("INSERT OR IGNORE INTO observations VALUES (?,?,?,?,?,?)", pk + (data,))
            if not cur.rowcount:
                old = db.execute("SELECT data FROM observations WHERE host=? AND harness=? AND run_id=? AND observed=? AND source=?", pk)
                if old.fetchone()[0] != data:
                    raise ValueError(f"conflicting Recorder observation {pk}")
            counts["observations_inserted"] += cur.rowcount
        coverage = {k: packet.get(k) for k in ("recorder", "active_source_files", "since")}
        if "browser_capture_version" in packet:
            coverage["browser_capture_version"] = packet["browser_capture_version"]
        db.execute("INSERT INTO packets VALUES (?,?,?,?,?,?)", (args.sha256,) + prefix +
                   (packet["captured_at"], now_ms(), encode(coverage)))
    return counts


def script_cache_eval(rows, start, end):
    """Count node visits once, using only structured, versioned MCP evidence."""
    visits = {}
    seen = set()
    groups = {}
    kind_order = {"lookup": 0, "guidance": 1, "execution": 2, "exploration": 2, "verification": 3}
    valid = (fact for fact in rows if isinstance(fact, dict)
             and isinstance(fact.get("observedAt"), int)
             and all(isinstance(fact.get(key), str) and fact[key] for key in ("eventId", "runId", "visitId"))
             and isinstance(fact.get("kind"), str) and fact["kind"] in kind_order)
    for fact in sorted(valid, key=lambda f: (f["observedAt"], kind_order[f["kind"]], f["eventId"])):
        if fact["eventId"] in seen:
            continue
        seen.add(fact["eventId"])
        key = (fact["runId"], fact["visitId"])
        visits.setdefault(key, []).append(fact)

    evidence = []
    for (run_id, visit_id), facts in visits.items():
        lookup = next((f for f in facts if f["kind"] == "lookup" and isinstance(f.get("matched"), bool)), None)
        if lookup is None or not start <= lookup["observedAt"] < end:
            continue
        edition, node, script, version = (str(lookup.get(k) or "") for k in ("edition", "node", "scriptId", "version"))
        matched = lookup["matched"] and bool(script and version)
        if lookup["matched"] and not matched:
            continue
        tags = ("edition", "node", "script_id", "version")
        key = (edition, node, script, version)
        group = groups.setdefault(key, {**dict(zip(tags, key)), **dict.fromkeys((
            "opportunities", "matched", "guided", "used", "verified", "explored", "attempts", "verification_unknown"), 0),
            "fallback_reasons": {}})
        guidance_ids = set()
        execution_ids = set()
        verified = False
        verification_seen = False
        explored = False
        reasons = set()
        for fact in facts[facts.index(lookup) + 1:]:
            kind = fact["kind"]
            same_version = matched and fact.get("scriptId") == script and fact.get("version") == version
            guidance_id = fact.get("guidanceId")
            execution_id = fact.get("executionId")
            if kind == "guidance" and same_version and isinstance(guidance_id, str) and guidance_id:
                guidance_ids.add(guidance_id)
            elif (kind == "execution" and same_version and isinstance(guidance_id, str) and guidance_id in guidance_ids
                    and isinstance(execution_id, str) and execution_id):
                execution_ids.add(execution_id)
            elif (kind == "verification" and isinstance(execution_id, str) and execution_id in execution_ids
                  and isinstance(fact.get("observationId"), str) and fact["observationId"]):
                if fact.get("outcome") in ("succeeded", "failed"):
                    verification_seen = True
                    verified |= fact["outcome"] == "succeeded"
            elif kind == "exploration" and matched and not execution_ids:
                explored = True
            reason = fact.get("fallbackReason")
            if kind in ("guidance", "execution", "exploration") and isinstance(reason, str) and reason:
                reasons.add(reason)

        metrics = dict(opportunities=1, matched=int(matched), guided=int(bool(guidance_ids)),
                       used=int(bool(execution_ids)), verified=int(verified), explored=int(explored),
                       attempts=len(execution_ids), verification_unknown=int(bool(execution_ids) and not verification_seen))
        for name, value in metrics.items():
            group[name] += value
        for reason in sorted(reasons):
            group["fallback_reasons"][reason] = group["fallback_reasons"].get(reason, 0) + 1
        evidence.append({**dict(zip(tags, key)), **metrics, "run_id": run_id, "visit_id": visit_id,
                         "lookup_event_id": lookup["eventId"], "guidance_ids": sorted(guidance_ids),
                         "execution_ids": sorted(execution_ids), "fallback_reasons": sorted(reasons)})
    return {"coverage": "observed" if evidence else "unknown", "visits": evidence,
            "groups": [groups[key] for key in sorted(groups)]}


def report(args):
    start, end = timestamp(args.start), timestamp(args.until)
    asof = timestamp(args.observed_as_of) if args.observed_as_of else now_ms()
    if start >= end:
        raise ValueError("empty or reversed event window")
    params = (args.host, "dsh", start, end)
    with closing(sqlite3.connect(args.db.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("BEGIN")
        activities = db.execute("""SELECT kind,tool,count(*) FROM events
            WHERE host=? AND harness=? AND time>=? AND time<? GROUP BY kind,tool""", params)
        tools = {}
        for kind, tool, count in activities:
            tools.setdefault(tool, {})[kind] = count
        errors = db.execute("""SELECT tool,coalesce(json_extract(data,'$.error_code'),'unspecified'),count(*)
            FROM events WHERE host=? AND harness=? AND time>=? AND time<? AND kind='tool/result'
            AND json_extract(data,'$.is_error')=1 GROUP BY 1,2 ORDER BY 1,2""", params)
        for tool, code, count in errors:
            tools[tool].setdefault("error_codes", {})[code] = count
        finish = list(db.execute("""SELECT e.data,r.data FROM events e LEFT JOIN events r
            ON r.rowid=(SELECT receipt.rowid FROM events receipt WHERE receipt.host=e.host
                AND receipt.harness=e.harness AND receipt.session=e.session AND receipt.call_id=e.call_id
                AND receipt.kind='tool/result' AND receipt.seq>e.seq AND receipt.time<=?
                ORDER BY receipt.seq LIMIT 1)
            WHERE e.host=? AND e.harness=? AND e.time>=? AND e.time<?
            AND e.kind='tool/call' AND e.tool='run_finish' ORDER BY e.time,e.seq""", (asof,) + params))
        run_ids = set()
        receipts = Counter()
        attempts = []
        for call_json, receipt in finish:
            call = json.loads(call_json)
            result = json.loads(receipt) if receipt else {}
            status = {True: "rejected", False: "returned"}.get(result.get("is_error"), "unconfirmed")
            receipts[status] += 1
            if call["run_id"]:
                run_ids.add(call["run_id"])
            attempts.append(dict(session=call["session"], seq=call["seq"], time=call["time"],
                                 call_id=call["call_id"], run_id=call["run_id"], requested=call["requested"],
                                 receipt=status, error_code=result.get("error_code"), result_seq=result.get("seq")))
        runs = {}
        for rid in sorted(run_ids):
            row = db.execute("""SELECT data FROM observations WHERE host=? AND harness='dsh'
                AND run_id=? AND observed<=? ORDER BY observed DESC,source LIMIT 1""", (args.host, rid, asof)).fetchone()
            runs[rid] = json.loads(row[0]) if row else {"state": "unobserved"}
        latest = db.execute("""SELECT captured,received,coverage FROM packets WHERE host=? AND harness='dsh'
            ORDER BY captured DESC LIMIT 1""", (args.host,)).fetchone()
        # A retained historical scan still covers its day after newer incremental packets arrive.
        intervals = db.execute("""SELECT json_extract(coverage,'$.since') AS first, max(captured)
            FROM packets WHERE host=? AND harness='dsh' AND json_type(coverage,'$.since')='integer'
            AND json_extract(coverage,'$.active_source_files')>0 GROUP BY first ORDER BY first""",
            (args.host,)).fetchall()
        cache_rows = db.execute("""SELECT json_extract(data,'$.script_cache_eval') FROM events
            WHERE host=? AND harness='dsh' AND kind='tool/result' AND time<=?
            AND json_type(data,'$.script_cache_eval')='array'""", (args.host, asof))
        cache_eval = script_cache_eval(
            (fact for (raw,) in cache_rows for fact in json.loads(raw)), start, end)
    intake = None
    window_coverage = "no_intake"
    if latest:
        coverage = json.loads(latest[2])
        intake = dict(captured=latest[0], received=latest[1], coverage=coverage)
        window_coverage = "outside_collection" if intervals else "unknown"
        covered_until = start
        for first, last in intervals:
            if first < end and last >= start:
                window_coverage = "partial"
                if first <= covered_until:
                    covered_until = max(covered_until, last)
                if covered_until >= end:
                    window_coverage = "within_collection"
                    break
    states = Counter(r["state"] for r in runs.values())
    return dict(host=args.host, harness="dsh", start=args.start, until=args.until, observed_as_of=asof,
                window_coverage=window_coverage,
                script_cache_eval=cache_eval,
                tools=tools, finish_attempts=len(finish), finish_rejected=receipts["rejected"],
                finish_unconfirmed=receipts["unconfirmed"], unique_runs=len(run_ids), states=states,
                attempts=attempts, runs=runs, latest_intake=intake)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    collect_cmd = sub.add_parser("collect")
    for opt in ("state-dir", "sessions", "recorder", "packet"):
        collect_cmd.add_argument("--" + opt, type=Path, required=True)
    collect_cmd.add_argument("--host", required=True)
    collect_cmd.add_argument("--since", required=True)
    collect_cmd.add_argument("--baseline", type=Path)
    heartbeat_cmd = sub.add_parser("heartbeat")
    heartbeat_cmd.add_argument("--host", required=True)
    heartbeat_cmd.add_argument("--db", type=Path, default=HEARTBEAT_DB)
    ingest_cmd = sub.add_parser("ingest")
    ingest_cmd.add_argument("--packet", type=Path, required=True)
    ingest_cmd.add_argument("--db", type=Path, required=True)
    ingest_cmd.add_argument("--sha256", required=True)
    ack_cmd = sub.add_parser("ack")
    ack_cmd.add_argument("--state-dir", type=Path, required=True)
    ack_cmd.add_argument("--sha256", required=True)
    view = sub.add_parser("report")
    view.add_argument("--db", type=Path, required=True)
    view.add_argument("--host", required=True)
    view.add_argument("--from", dest="start", required=True)
    view.add_argument("--until", required=True)
    view.add_argument("--observed-as-of")
    args = parser.parse_args()
    print(encode({"collect": collect, "heartbeat": heartbeat, "ingest": ingest, "ack": ack, "report": report}[args.command](args)))


if __name__ == "__main__":
    main()
