"""Billion Context: day settlements and live context are different quantities."""

from contextlib import closing
from datetime import datetime
from http.client import HTTPConnection, HTTPException
import json
import os
from pathlib import Path
import re
import sqlite3


def resident_home():
    root = os.environ.get("LOCALAPPDATA")
    return Path(root) / "billion-context" / "yoncode-resident" if root else None


def stores():
    xdg = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share")
    dsh = Path(os.environ.get("BILI_SESSIONS_DIR") or xdg / "billion-context/sessions")
    home = resident_home()
    return {"yoncode": home / "store/index.db" if home else None, "dsh": dsh / "index.db"}


# F is a fold, S a usage settlement, M a restart marker. A fork copies the
# parent's prefix verbatim; only omit rows that actually match that prefix.
USAGE = """
    SELECT u.session_id, u.at, u.row_type,
           json_extract(u.payload, '$.s.input', '$.s.cached', '$.s.output')
    FROM (SELECT DISTINCT session_id FROM egress_usage) ids
    JOIN egress_usage u ON u.session_id=ids.session_id
    LEFT JOIN sessions s ON s.session_id=u.session_id
    WHERE u.at >= ? AND u.at < ? AND u.row_type IN ('S','F')
      AND (s.parent_session_id IS NULL OR NOT EXISTS (
        SELECT 1 FROM egress_usage p
        WHERE p.session_id=s.parent_session_id AND p.op_seq=u.op_seq
          AND p.at=u.at AND p.row_type=u.row_type AND p.payload=u.payload))
"""


def _count(n):
    return type(n) is int and n >= 0


def usage_day(path, start_ms, stop_ms):
    """Read the event stream, never messages, prompts or credential fields."""
    if not path or not path.is_file():
        return {"state": "missing"}
    hours = [dict(input=0, output=0, cached=0, cache_input=0, samples=0,
                  cache_samples=0, output_samples=0, folds=0) for _ in range(24)]
    sessions = set()
    invalid = 0
    latest = None
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
        for session, at, kind, fields in db.execute(USAGE, (start_ms, stop_ms)):
            hour = hours[(at - start_ms) // 3_600_000]
            if kind == "F":
                hour["folds"] += 1
                continue
            sent, cached, output = json.loads(fields)
            if not _count(sent):
                invalid += 1
                continue
            sessions.add(session)
            latest = max(at, latest or 0)
            hour["samples"] += 1
            hour["input"] += sent
            if _count(output):
                hour["output_samples"] += 1
                hour["output"] += output
            if _count(cached) and cached <= sent:
                hour["cache_samples"] += 1
                hour["cache_input"] += sent
                hour["cached"] += cached
    total = {key: sum(h[key] for h in hours) for key in hours[0]}
    return {"state": "ok" if total["samples"] else "empty", "hours": hours, "total": total,
            "sessions": len(sessions), "last_ms": latest, "invalid": invalid}


def daily_usage(start_ms, stop_ms):
    lanes = {}
    for lane, path in stores().items():
        try:
            reading = usage_day(path, start_ms, stop_ms)
        except (OSError, sqlite3.Error, ValueError):
            lanes[lane] = {"state": "unavailable"}
            continue
        lanes[lane] = reading
        if reading["state"] != "ok":
            continue
        # Compare the same elapsed HKT window and source. A missing
        # baseline must not hide a valid settlement or imply 0% growth.
        try:
            before = usage_day(path, start_ms - 86_400_000, stop_ms - 86_400_000)
        except (OSError, sqlite3.Error, ValueError):
            continue
        if before["state"] == "ok" and not before["invalid"]:
            total = before["total"]
            if total["output_samples"] == total["samples"]:
                reading["previous_tokens"] = total["input"] + total["output"]
    return lanes


def _get(port, endpoint):
    # No environment proxy, redirects, arbitrary host, path or browser-supplied port.
    with closing(HTTPConnection("127.0.0.1", port, timeout=1.5)) as conn:
        conn.request("GET", "/__bili/" + endpoint)
        response = conn.getresponse()
        if response.status != 200:
            raise OSError("unavailable")
        data = json.loads(response.read(4_000_000))
        if not isinstance(data, dict):
            raise ValueError("invalid proxy response")
        return data


def _instance(record):
    port = record.get("port")
    identity = record.get("instanceId")
    if type(port) is not int or not 0 < port < 65536 or not identity:
        raise ValueError("invalid registration")
    health = _get(port, "health")
    if health.get("ok") is not True or identity != health.get("instanceId") or (
            "pid" in record and record["pid"] != health.get("pid")):
        raise ValueError("registration mismatch")
    rows = _get(port, "stats").get("sessions")
    if not isinstance(rows, list):
        raise ValueError("missing session statistics")
    result = []
    for row in rows:
        context, window = row.get("contextTokens"), row.get("contextWindow")
        source = row.get("contextTokensSource")
        result.append({
            "tokens": context if _count(context) and source != "unavailable" else None,
            "window": window if _count(window) and window else None,
            "estimate": source == "estimate",
            "blocks": row.get("blocks") if _count(row.get("blocks")) else None,
            "requests": row.get("requests") if _count(row.get("requests")) else None,
        })
    return result


def _lane(records, lane):
    sessions = []
    online = set()
    errors = 0
    for path in records:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if lane == "dsh" and data.get("lane") != "dsh":
                continue
            if data.get("port") in online:
                continue
            sessions.extend(_instance(data))
            online.add(data["port"])
        except (OSError, HTTPException, ValueError, TypeError, AttributeError):
            errors += 1
    sessions.sort(key=lambda row: row["tokens"] or 0, reverse=True)
    return {"instances": len(online), "unreachable": errors, "sessions": sessions}


def _memory(home):
    log = home / "resident.log"
    try:
        with log.open("rb") as stream:
            stream.seek(max(0, stream.seek(0, 2) - 4096))
            lines = stream.read().decode("utf-8", errors="replace").splitlines()
    except OSError:
        return None
    for line in reversed(lines):
        match = re.search(r"sample pid=\d+ private_mib=(\d+) available_mib=(\d+) commit_free_mib=(\d+)", line)
        if match:
            try:
                sampled = datetime.strptime(line[:19], "%Y-%m-%d %H:%M:%S").timestamp()
            except ValueError:
                return None
            private, available, commit = map(int, match.groups())
            return {"sampled_at": sampled, "private_mib": private, "available_mib": available,
                    "commit_free_mib": commit}
    return None


def live_context():
    xdg = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
    home = resident_home()
    resident = home / "instance.json" if home else None
    return {
        "yoncode": _lane([resident] if resident and resident.is_file() else [], "yoncode"),
        "dsh": _lane((xdg / "billion-context/instances").glob("*.json"), "dsh"),
        "memory": _memory(home) if home else None,
    }
