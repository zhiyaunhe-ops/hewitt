"""Independent, read-only HUD projections. Never hold a ledger read while waiting for GitHub."""

from collections import Counter, OrderedDict, defaultdict
from contextlib import closing
from datetime import datetime
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import threading
import time

from evaluation_service import HKT
from hud_usage import daily_usage, live_context


REPOS = {"hewitt": "hewitt", "billion": "billion-context", "browser": "browser-ai-mcp"}
OWNER = "zhiyaunhe-ops"

# Fixed repositories and fields. In particular, never forward PR bodies,
# comments, local git remotes, raw CLI errors or a caller-supplied query.
PULLS_QUERY = """
query {
  viewer { login }
  hewitt: repository(owner:"zhiyaunhe-ops", name:"hewitt") { ...Changes }
  browser: repository(owner:"zhiyaunhe-ops", name:"browser-ai-mcp") { ...Changes }
  billion: repository(owner:"zhiyaunhe-ops", name:"billion-context") { ...Changes }
}
fragment Changes on Repository {
  pullRequests(first:100, orderBy:{field:UPDATED_AT, direction:DESC}) {
    totalCount
    nodes {
      number title state isDraft baseRefName createdAt updatedAt closedAt mergedAt reviewDecision
      commits(last:1) { nodes { commit { statusCheckRollup { state } } } }
    }
  }
}
"""


def pull_requests():
    result = subprocess.run(
        ["gh", "api", "graphql", "-f", "query=" + PULLS_QUERY],
        capture_output=True, timeout=15, encoding="utf-8", errors="replace",
        env={**os.environ, "GH_PROMPT_DISABLED": "1", "GH_NO_UPDATE_NOTIFIER": "1"},
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    # A GraphQL error for one repository may still return the other two.
    data = json.loads(result.stdout).get("data") or {}
    if (data.get("viewer") or {}).get("login") != OWNER:
        raise ValueError("GitHub account unavailable")
    projects = {}
    for key, repo in REPOS.items():
        pages = (data.get(key) or {}).get("pullRequests")
        if not pages:
            projects[key] = None
            continue
        rows = []
        for node in pages["nodes"]:
            commits = (node.get("commits") or {}).get("nodes") or []
            checks = (commits[0]["commit"].get("statusCheckRollup") or {}) if commits else {}
            rows.append({k: node.get(k) for k in ("number", "title", "state", "isDraft", "baseRefName",
                                                  "createdAt", "updatedAt", "closedAt", "mergedAt", "reviewDecision")}
                        | {"ci": checks.get("state")})
        projects[key] = {"repo": repo, "total": pages["totalCount"], "items": rows}
    return {"owner": OWNER, "projects": projects}


def _hkt_day(ms):
    return datetime.fromtimestamp(ms / 1000, HKT).date().isoformat()


def browser_days():
    """One scan per cache window; day selection never re-reads a gigabyte of recordings."""
    root = Path(os.environ.get("BROWSER_AI_DATA_DIR") or Path.home() / ".browser-ai")
    path = Path(os.environ.get("BROWSER_AI_RECORDER_DB") or root / "browser-ai.sqlite")
    days = defaultdict(lambda: {"states": Counter(), "verdicts": Counter(), "durations": []})
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
        db.execute("BEGIN")
        # Use the original execution, not each observation, receipt or recovery event.
        for (fields,) in db.execute("""
            SELECT json_extract(json,'$.startedAt','$.finishedAt','$.state')
            FROM entities WHERE kind='execution'
        """):
            start, end, state = json.loads(fields)
            row = days[_hkt_day(start)]
            row["states"][state if state in ("succeeded", "failed", "running", "queued") else "unknown"] += 1
            if end is not None and end >= start:
                row["durations"].append(end - start)
        for at, verdict in db.execute("""
            SELECT json_extract(json,'$.submittedAt'),json_extract(json,'$.verdict')
            FROM entities WHERE kind='evaluation'
        """):
            key = verdict if verdict in ("pass", "fail", "insufficient_evidence") else "other"
            days[_hkt_day(at)]["verdicts"][key] += 1
    for row in days.values():
        times = sorted(row.pop("durations"))
        row["timed"] = len(times)
        row["total"] = sum(row["states"].values())
        for p in (50, 95):
            row[f"p{p}_ms"] = times[(len(times) - 1) * p // 100] if times else None
    return dict(days)


def hewitt_day(evaluation, day):
    stats = evaluation.efficiency(day)
    if "summary" not in stats:
        raise ValueError("ledger read unavailable")
    summary = stats["summary"]
    return {key: summary[key] for key in ("completed_items", "accepted_items", "asserted_completions",
                                          "first_claim_accepted_items", "needs_verification_items")} | {
        "as_of": stats["as_of"],
        "lifetime": summary["time"]["lifetime_seconds"],
    }


def review_notes(output, day):
    path = output / day / "tool-reviews.json"
    if not path.is_file():
        return {}
    record = json.loads(path.read_text(encoding="utf-8-sig"))
    if record["date_hkt"] != day:
        raise ValueError("review date mismatch")
    notes = {}
    for tool, note in record["tools"].items():
        if tool not in REPOS:
            continue
        fields = {key: note[key] for key in ("finding", "next", "source")}
        if not all(isinstance(v, str) and 0 < len(v) <= 500 for v in fields.values()):
            raise ValueError("invalid review note")
        prs = note.get("prs", [])
        if not isinstance(prs, list) or not all(type(n) is int and n > 0 for n in prs):
            raise ValueError("invalid PR reference")
        notes[tool] = {**fields, "prs": prs}
    return notes


class HudInsights:
    """Page-driven reads with independent, bounded caches shared by all HUD clients."""

    def __init__(self, evaluation):
        self.evaluation = evaluation
        self.sources = {
            "usage": (60, self._usage),
            "context": (20, lambda day: live_context()),
            "browser": (300, lambda day: browser_days()),
            "hewitt": (120, lambda day: hewitt_day(evaluation, day)),
            "prs": (300, lambda day: pull_requests()),
            "review": (30, lambda day: review_notes(evaluation.output, day)),
            "report": (120, lambda day: evaluation.hud_report(day)),
        }
        self.locks = {name: threading.Lock() for name in self.sources}
        self.caches = {name: OrderedDict() for name in self.sources}

    @staticmethod
    def _usage(day):
        start = int(datetime.fromisoformat(day).replace(tzinfo=HKT).timestamp() * 1000)
        return daily_usage(start, min(start + 86_400_000, int(time.time() * 1000) + 1))

    def read(self, source, date=None):
        if source not in self.sources:
            raise ValueError("未知的 HUD 数据源。")
        today = datetime.now(HKT).date().isoformat()
        day = self.evaluation.day(date) if date is not None else today
        ttl, load = self.sources[source]
        key = "*" if source in ("context", "browser", "prs") else day
        cache = self.caches[source]
        with self.locks[source]:
            expires, previous = cache.get(key, (0, None))
            if time.monotonic() >= expires:
                try:
                    data = load(day)
                    previous = {"state": "ok", "as_of": time.time(), "data": data}
                except (OSError, sqlite3.Error, subprocess.SubprocessError, ValueError, TypeError, KeyError, AttributeError):
                    if previous and previous["as_of"] is not None:
                        previous = {**previous, "state": "stale"}
                    else:
                        previous = {"state": "unavailable", "as_of": None, "data": None}
                    ttl = min(ttl, 30)
                cache[key] = (time.monotonic() + ttl, previous)
                cache.move_to_end(key)
                if len(cache) > 8:
                    cache.popitem(last=False)
            result = {**previous, "source": source, "date": day, "today": today}
            if source == "browser" and previous["data"] is not None:
                result["data"] = previous["data"].get(day)
            return result
