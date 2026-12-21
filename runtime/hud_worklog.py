"""A private, derived work journal. It cannot accept or transition a Hewitt item."""
from collections import defaultdict
from contextlib import closing, contextmanager
import csv
from datetime import date, datetime, timedelta
from io import StringIO
import json
import os
from pathlib import Path
import sqlite3
from threading import Lock
import time

from codex_worklog import read_session, solution_index, work_session
from token_imports import HKT


def _stamp(ms):
    return datetime.fromtimestamp(ms/1000, HKT).isoformat(timespec="seconds") if ms is not None else None


def _window(day):
    midnight = datetime.fromisoformat(day).replace(tzinfo=HKT)
    start = int(midnight.timestamp())*1000
    return start, start+86_400_000


def _duration(spans, start=0, end=None):
    """Union intervals within a session, never the idle gaps between turns."""
    cursor = start
    total = 0
    for left, right in sorted(spans):
        if end is not None:
            right = min(right, end)
        left = max(cursor, left)
        if right > left:
            total += right - left
            cursor = right
    return total


def _effective(session, choice):
    turns = session["turns"]
    if choice == "exclude":
        return None
    if choice == "auto":
        return solution_index(session)
    return next((i for i,t in enumerate(turns) if t["turn"] == choice and t["state"] == "complete"), None)


def _issue(session, choice):
    turns = session["turns"]
    solved = _effective(session, choice)
    resolved_at = None
    if solved is not None:
        resolution = turns[solved]
        resolved_at = max((b for a,b,k,_ in resolution["stages"] if k == "solve"), default=resolution["end"])
    solving, checking, extra = [], [], []
    events = []
    for i, t in enumerate(turns):
        after = solved is not None and i > solved
        solve, check = [], []
        for a,b,stage,_ in t["stages"]:
            if stage == "check":
                check.append((a,b))
            else:
                solve.append((a,b))
        checking.extend(check)
        (extra if after else solving).extend(solve)
        events.append({
            "id":t["turn"], "start":_stamp(t["start"]), "end":_stamp(t["end"]),
            "state":t["state"], "outcome":t["result"], "reopen":t["reopen"],
            "solution":i == solved, "follow_up":after, "work_ms":_duration(solve) or None,
            "check_ms":_duration(check) or None, "mentions_check":t["mentions_check"],
            "phases":[{"at":_stamp(a), "phase":stage, "reason":reason, "duration_ms":b-a}
                      for a,b,stage,reason in t["stages"]],
        })
    return {"id":session["id"], "title":session["title"], "match":session["match"],
            "retained":session.get("retained", False), "choice":choice,
            "solved_at":_stamp(resolved_at), "started_at":events[0]["start"],
            "solve_ms":(_duration(solving) or None) if solved is not None else None,
            "check_ms":_duration(checking) or None, "follow_up_ms":_duration(extra) or None,
            "outcome":("手动计入" if choice != "auto" else turns[solved]["result"]) if solved is not None else "",
            "events":events, "checking":checking, "solving":solving, "extra":extra}


def _average(values):
    timed = [n for n in values if n is not None]
    return {"mean_ms":round(sum(timed)/len(timed)) if timed else None,
            "samples":len(timed), "total_ms":sum(timed) if timed else None}


def daily(snapshot, choices, day):
    """Resolution is a one-time event. Verification effort belongs to the day it happened."""
    today = datetime.now(HKT).date().isoformat()
    start,end = _window(day)
    counts = defaultdict(int)
    active = []
    for session in snapshot["sessions"].values():
        item = _issue(session, choices.get(session["id"], "auto"))
        resolution_day = (item["solved_at"] or "")[:10]
        if resolution_day:
            counts[resolution_day] += 1
        checks, working, extra = item.pop("checking"), item.pop("solving"), item.pop("extra")
        check = _duration(checks, start, end)
        work = _duration(working, start, end)
        follow = _duration(extra, start, end)
        local = [e for e in item["events"] if day in (e["start"][:10], (e["end"] or "")[:10])]
        if not (local or work or check or follow):
            continue
        item["today_check_ms"] = check or None
        item["today_work_ms"] = work or None
        item["today_follow_up_ms"] = follow or None
        item["today_total_ms"] = _duration(checks + working + extra, start, end) or None
        if item["choice"] == "exclude":
            state = "excluded"
        elif resolution_day == day:
            state = "solved"
        elif check:
            state = "checking"
        elif resolution_day and resolution_day < day:
            state = "follow_up"
        else:
            state = "recorded"
        item["status"] = state
        active.append(item)
    active.sort(key=lambda r:(r["status"] == "solved", r["solved_at"] or r["started_at"]), reverse=True)
    solved = [r for r in active if r["status"] == "solved"]
    track = [r for r in active if r["status"] != "excluded"]
    dates = [(date.fromisoformat(day)-timedelta(days=i)).isoformat() for i in range(6,-1,-1)]
    first = snapshot["first_day"]
    return {"date":day, "today":today, "sampled_at":snapshot["sampled_at"],
            "skipped":snapshot["skipped"], "source_available":snapshot["source_available"],
            "retained":sum(s.get("retained",False) for s in snapshot["sessions"].values()),
            "last_solved":max((d for d in counts if d < day),default=None),
            "trend":[{"date":d,"solved":counts[d] if first and d >= first else None} for d in dates],
            "summary":{"solved":len(solved), "sessions":len(track),
                       "active":_average(r["today_total_ms"] for r in track),
                       "solve":_average(r["solve_ms"] for r in solved),
                       "check":_average(r["today_check_ms"] for r in track),
                       "follow_up":_average(r["today_follow_up_ms"] for r in track)},
            "rows":active}


def _thread_names(roots):
    titles = {}
    for base in {root.parent for root in roots}:
        path = base / "session_index.jsonl"
        if not path.is_file():
            continue
        with path.open("rb") as stream:
            for line in stream:
                try:
                    row = json.loads(line)
                    titles[row["id"]] = row["thread_name"]
                except (ValueError, KeyError, TypeError):
                    continue
    return titles


class WorkLog:
    """Retain compact session facts across restarts and archival, not raw rollouts."""

    def __init__(self, ledger, roots=None):
        self.path = Path(ledger).with_suffix(".hud-worklog.sqlite3")
        if roots is None:
            home = Path(os.environ.get("CODEX_HOME") or Path.home()/".codex")
            roots = [home/"sessions", home/"archived_sessions"]
        self.roots = tuple(Path(r) for r in roots)
        self.lock = Lock()
        self.cache = {}
        self.latest = None

    @contextmanager
    def _write(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS journal(id INTEGER PRIMARY KEY, body TEXT)")
            db.execute("CREATE TABLE IF NOT EXISTS choices(session TEXT PRIMARY KEY, choice TEXT)")
            yield db

    def _saved(self):
        if not self.path.is_file():
            return None, {}
        with closing(sqlite3.connect(self.path.resolve().as_uri()+"?mode=ro", uri=True)) as db:
            row = db.execute("SELECT body FROM journal WHERE id=1").fetchone()
            choices = dict(db.execute("SELECT session,choice FROM choices"))
        return json.loads(row[0]) if row else None, choices

    def _collect(self, prior):
        roots = [root for root in self.roots if root.is_dir()]
        current, copies = {}, defaultdict(list)
        skipped = 0
        for root in roots:
            for path in root.rglob("*.jsonl"):
                try:
                    stat = path.stat()
                    key = (path, stat.st_mtime_ns, stat.st_size)
                    if key in current:
                        continue
                    current[key] = self.cache[key] if key in self.cache else read_session(path)
                    sample, errors = current[key]
                    skipped += errors
                    if sample:
                        copies[sample["id"]].append(sample)
                except (OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError):
                    skipped += 1
        self.cache = current
        titles = _thread_names(roots)
        sessions = {}
        for sid, group in copies.items():
            session = work_session(group, titles.get(sid), prior.get(sid))
            if session:
                sessions[sid] = session
        for sid, old in prior.items():
            if sid not in copies:
                sessions[sid] = dict(old, retained=True)
        first = min((t["start"] for s in sessions.values() for t in s["turns"]), default=None)
        return {"sampled_at":time.time(), "skipped":skipped, "source_available":bool(roots),
                "first_day":_stamp(first)[:10] if first else None, "sessions":sessions}

    def read(self, day, *, refresh=False, cache_allowed=None):
        requested = time.time()
        with self.lock:
            saved, choices = self._saved()
            snapshot = self.latest or saved
            warning = None
            if snapshot is None or (refresh and snapshot["sampled_at"] < requested):
                snapshot = self._collect(snapshot["sessions"] if snapshot else {})
                self.latest = snapshot
                if cache_allowed and cache_allowed():
                    with self._write() as db:
                        db.execute("""INSERT INTO journal VALUES(1,?)
                                   ON CONFLICT(id) DO UPDATE SET body=excluded.body""",
                                   (json.dumps(snapshot, ensure_ascii=False, separators=(",",":")),))
                else:
                    warning = "本次只读，新增记录只在当前进程可见。"
            report = daily(snapshot, choices, day)
            if warning:
                report["warning"] = warning
            return report

    def adjust(self, sid, choice, expected):
        """An optional personal counting correction, independent of task acceptance."""
        with self.lock:
            saved, _ = self._saved()
            session = (saved or {}).get("sessions", {}).get(sid)
            if not session:
                raise ValueError("没有找到这个会话的工作记录，请先刷新。")
            if choice not in ("exclude","auto") and not any(
                    t["turn"] == choice and t["state"] == "complete" for t in session["turns"]):
                raise ValueError("请选择已结束的有效轮次。")
            with self._write() as db:
                db.execute("BEGIN IMMEDIATE")
                row = db.execute("SELECT choice FROM choices WHERE session=?", (sid,)).fetchone()
                current = row[0] if row else "auto"
                if current != expected and current != choice:
                    raise ValueError("该会话的统计选择已变化，请刷新。")
                db.execute("""INSERT INTO choices VALUES(?,?)
                           ON CONFLICT(session) DO UPDATE SET choice=excluded.choice""",(sid,choice))
            return {"id":sid,"choice":choice}


def export_day(report):
    out = StringIO(newline="")
    writer = csv.writer(out)
    writer.writerow(("统计日（HKT）","会话","问题","当日记录","解决日期时间","解决耗时（秒）",
                     "当日验收（秒）","当日处理（秒）","当日跟进（秒）","当日总用时（秒）","项目依据","统计方式"))
    labels = {"solved":"已解决","checking":"验收活动","follow_up":"后续跟进","recorded":"仅留痕","excluded":"已排除"}
    for r in report["rows"]:
        title = r["title"]
        if title.startswith(("=", "+", "-", "@")):
            title = "'" + title
        writer.writerow((report["date"],r["id"],title,labels[r["status"]],r["solved_at"],
                         *[r[k]/1000 if r[k] is not None else "" for k in
                           ("solve_ms","today_check_ms","today_work_ms","today_follow_up_ms","today_total_ms")],
                         r["match"],"自动" if r["choice"] == "auto" else "已调整"))
    return out.getvalue().encode("utf-8-sig")
