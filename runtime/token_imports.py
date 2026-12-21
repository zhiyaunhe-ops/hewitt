"""Local usage adapters. Return only time buckets, model and token counters.

The common event is (HKT hour, model, total input, cache read, cache write,
total output). Neither the prompt nor a provider's user ID leaves its reader.
"""
from collections import Counter, defaultdict
from contextlib import closing
import csv
from datetime import datetime, timedelta, timezone
import json
import re
import sqlite3

HKT = timezone(timedelta(hours=8))

HARNESS_NAMES = {
    "codex": "Codex", "yoncode": "YonCode", "dsh": "DSH", "antigravity": "Antigravity",
    "claude": "Claude Code", "yonbuddy": "YonBuddy", "gemini": "Gemini CLI",
    "opencode": "OpenCode", "pi": "Pi", "openclaw": "OpenClaw", "cursor": "Cursor",
}
IMPORTS = ("gemini", "opencode", "pi", "openclaw", "cursor", "custom")
CURSOR_FIELDS = ("Date", "Model", "Input (w/o Cache Write)", "Input (w/ Cache Write)",
                 "Cache Read", "Output Tokens", "Total Tokens")


def valid_harness(name):
    return (isinstance(name, str) and re.fullmatch(r"[a-z][a-z0-9-]{0,35}", name)
            and name not in ("all", "custom", "constructor", "prototype"))


def _hour(stamp):
    if type(stamp) in (float, int):
        try:
            when = datetime.fromtimestamp(stamp / 1000 if stamp > 1e11 else stamp, HKT)
        except OSError as exc:
            raise ValueError("Invalid epoch timestamp") from exc
    elif isinstance(stamp, str):
        when = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        if when.tzinfo is None:
            raise ValueError("A usage timestamp needs a time zone")
    else:
        raise ValueError("Missing usage timestamp")
    return when.astimezone(HKT).isoformat()[:13]


def event(stamp, model, sent, cached, written, output, *, total=None, excludes_cache=False):
    if not all(type(v) is int and v >= 0 for v in (sent, cached, written, output)):
        raise ValueError("Token counters must be nonnegative integers")
    if excludes_cache:
        sent += cached + written
    if cached + written > sent or (total is not None and (type(total) is not int or total != sent + output)):
        raise ValueError("Inconsistent token counters")
    return _hour(stamp), model, sent, cached, written, output


def claude_event(row):
    message = row["message"]
    return _anthropic(row["timestamp"], message.get("model"), message["usage"])


def _anthropic(stamp, model, u):
    return event(stamp, model, u["input_tokens"],
                 u.get("cache_read_input_tokens", 0), u.get("cache_creation_input_tokens", 0),
                 u["output_tokens"], excludes_cache=True)


def script_event(row):
    """Adapters can forward just a provider's usage object, never a conversation."""
    stamp, model = row["timestamp"], row.get("model")
    fmt = row.get("format", "normalized")
    if fmt == "normalized":
        return event(stamp, model, row["input"], row["cached"], row["write"], row["output"])
    u = row["usage"]
    if fmt == "anthropic":
        return _anthropic(stamp, model, u)
    if fmt == "gemini":
        return event(stamp, model, u["promptTokenCount"] + u.get("toolUsePromptTokenCount", 0),
                     u.get("cachedContentTokenCount", 0), 0,
                     u["candidatesTokenCount"] + u.get("thoughtsTokenCount", 0), total=u["totalTokenCount"])
    if fmt in ("responses", "chat"):
        sent, out = ("input_tokens", "output_tokens") if fmt == "responses" else ("prompt_tokens", "completion_tokens")
        detail = u.get(sent + "_details") or {}
        cached = detail.get("cached_tokens", u.get("prompt_cache_hit_tokens", 0))
        return event(stamp, model, u[sent], cached, detail.get("cache_write_tokens", 0),
                     u[out], total=u.get("total_tokens"))
    raise ValueError("Unknown script usage format")


def _gemini(row):
    u = row["tokens"]
    return event(row["timestamp"], row.get("model"), u["input"] + u.get("tool", 0),
                 u["cached"], 0, u["output"] + u.get("thoughts", 0), total=u["total"])


def _message(row):
    m = row["message"]
    u = m["usage"]
    return event(row.get("timestamp") or m["timestamp"], m.get("model"), u["input"],
                 u["cacheRead"], u["cacheWrite"], u["output"], total=u.get("totalTokens"),
                 excludes_cache=True)


def _opencode(path):
    # V1 stores the actual calls in step-finish parts. The parent message
    # may contain only the final step, and must never be added a second time.
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
        for ident, at, model, raw in db.execute("""
                SELECT p.id,p.time_created,json_extract(m.data,'$.modelID'),
                       json_extract(p.data,'$.tokens')
                FROM part p JOIN message m ON m.id=p.message_id
                WHERE json_valid(p.data) AND json_extract(p.data,'$.type')='step-finish'
                  AND json_extract(m.data,'$.role')='assistant'"""):
            yield {"id": ident, "timestamp": at, "model": model, "counts": raw}


def _opencode_usage(row):
    u = json.loads(row["counts"])
    return event(row["timestamp"], row["model"], u["input"], u["cache"]["read"],
                 u["cache"]["write"], u["output"] + u.get("reasoning", 0), excludes_cache=True)


def _cursor(row):
    def tokens(name):
        return int(row[name].replace(",", ""))
    return event(row["Date"], row["Model"], tokens("Input (w/o Cache Write)"),
                 tokens("Cache Read"), tokens("Input (w/ Cache Write)"), tokens("Output Tokens"),
                 total=tokens("Total Tokens"), excludes_cache=True)


def _entries(source, path):
    if source == "opencode":
        yield from _opencode(path)
        return
    with path.open(encoding="utf-8-sig", newline="") as stream:
        if source == "cursor":
            yield from csv.DictReader(stream)
        elif path.suffix.lower() == ".json":
            record = json.load(stream)
            yield {"sessionId": record["sessionId"]}
            yield from record["messages"]
        else:
            for line in stream:
                if not line.strip():
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    yield None
                    continue
                yield row
                if source == "gemini" and isinstance(row, dict):
                    batch = row.get("$set", row)
                    if isinstance(batch, dict) and isinstance(batch.get("messages"), list):
                        yield from batch["messages"]


def read_import(source, path):
    """Keep distinct calls; overlapping exports and replayed records count once."""
    samples, errors = defaultdict(dict), Counter()
    occurrences = Counter()
    session = None
    for row in _entries(source, path):
        try:
            if not isinstance(row, dict):
                raise ValueError("Invalid usage record")
            name = source
            if source == "custom":
                name = row["harness"]
                if not valid_harness(name) or name in HARNESS_NAMES:
                    raise ValueError("Custom usage needs its own harness ID")
                ident = row["request_id"]
                if not isinstance(ident, str):
                    raise ValueError("Invalid request ID")
                sample = script_event(row)
            elif source == "cursor":
                sample = _cursor(row)
                # Some exports lack a request ID. Retain multiple identical
                # rows in one file while de-duplicating a repeated export.
                signature = (row["Date"], sample, row.get("Kind"))
                occurrences[signature] += 1
                ident = row.get("Request ID") or (signature, occurrences[signature])
            elif source == "opencode":
                ident, sample = row["id"], _opencode_usage(row)
            elif source == "gemini":
                session = row.get("sessionId", session)
                if row.get("type") != "gemini" or not row.get("tokens"):
                    continue
                ident, sample = (session, row["id"]), _gemini(row)
            else:
                if row.get("type") == "session":
                    session = row.get("id")
                if row.get("type") != "message" or row["message"].get("role") != "assistant":
                    continue
                if "usage" not in row["message"]:
                    continue
                ident = row["message"].get("responseId") or (session, row["id"])
                sample = _message(row)
            if not isinstance(ident, (str, tuple)) or not ident or (isinstance(ident, str) and not ident.strip()):
                raise ValueError("Missing call identity")
            samples[name][ident] = sample
        except (ValueError, KeyError, AttributeError, TypeError, OverflowError):
            errors[source] += 1
    return dict(samples), errors
