"""Personal AI bills and observed token usage. No inference of payments from logs."""
from collections import defaultdict
from contextlib import closing, contextmanager
from datetime import date, datetime, timedelta
from decimal import Decimal
import json
from pathlib import Path
import re
import sqlite3

from hud_costs import priced_row, rollup
from token_imports import HARNESS_NAMES, HKT, valid_harness


CURRENCIES = ("CNY", "USD", "THB", "HKD", "SGD", "EUR", "GBP", "CAD", "AUD")


def _day(value):
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        raise ValueError("请填写完整日期，格式为 YYYY-MM-DD。")
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise ValueError("请检查日期是否有效。") from None


def _bill(args):
    label = args.get("label")
    if not isinstance(label, str) or not 1 <= len(label.strip()) <= 64:
        raise ValueError("请填写账单名称，最多 64 个字。")
    kind = args.get("kind")
    if kind not in ("api", "plan") or args.get("currency") not in CURRENCIES:
        raise ValueError("请选择账单类型和币种。")
    amount = args.get("amount")
    if not isinstance(amount, str) or not re.fullmatch(r"[0-9]{1,10}(?:\.[0-9]{1,2})?", amount):
        raise ValueError("实付金额须为非负数字，最多两位小数。")
    sources = args.get("harnesses")
    if not isinstance(sources, list) or not sources or not all(valid_harness(v) for v in sources):
        raise ValueError("请至少选择一个关联的执行端。")
    paid, start, end = (_day(args.get(k)) for k in ("paid_on", "start", "through"))
    if paid > datetime.now(HKT).date():
        raise ValueError("只能登记已支付的账单，付款日不能晚于今天。")
    if end < start:
        raise ValueError("服务结束日不能早于开始日。")
    voided = args.get("voided", False)
    if type(voided) is not bool:
        raise ValueError("账单状态无效。")
    return {"label": label.strip(), "kind": kind, "currency": args["currency"],
            "cents": int(Decimal(amount) * 100), "harnesses": sorted(set(sources)),
            "paid_on": paid.isoformat(), "start": start.isoformat(), "through": end.isoformat(),
            "voided": voided}


class CostBook:
    """Private confirmed bills and a single replaceable preview of observed counts."""

    def __init__(self, ledger):
        self.path = Path(ledger).with_suffix(".hud-costs.sqlite3")

    @contextmanager
    def _write(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS charges(id TEXT PRIMARY KEY, version INTEGER, body TEXT)")
            yield db

    def remember(self, snapshot):
        # Keep only hourly counters, not task activity, sessions, prices or payment data.
        rows = [[r[k] for k in ("source", "hour", "model", "band", "input", "cached", "write", "output", "calls")]
                for r in snapshot["usage"]]
        with self._write() as db:
            db.execute("CREATE TABLE IF NOT EXISTS usage_preview(id INTEGER PRIMARY KEY, sampled REAL, counts TEXT)")
            db.execute("""INSERT INTO usage_preview VALUES(1,?,?)
                       ON CONFLICT(id) DO UPDATE SET sampled=excluded.sampled,counts=excluded.counts
                       WHERE excluded.sampled > usage_preview.sampled""",
                       (snapshot["sampled_at"], json.dumps(rows, separators=(",", ":"))))

    def preview(self):
        if not self.path.exists():
            return None
        with closing(sqlite3.connect(self.path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='usage_preview'").fetchone():
                return None
            last = db.execute("SELECT sampled,counts FROM usage_preview WHERE id=1").fetchone()
        if not last:
            return None
        rows = [priced_row(source, hour, model, band == "long",
                           dict(input=sent, cached=cached, write=written, output=output, calls=calls))
                for source, hour, model, band, sent, cached, written, output, calls in json.loads(last[1])]
        return {"sampled_at": last[0], "usage": rows, "errors": {}, "preview": True}

    def entries(self):
        if not self.path.exists():
            return []
        with closing(sqlite3.connect(self.path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            rows = [dict(id=key, version=version, **json.loads(body)) for key, version, body in
                    db.execute("SELECT id,version,body FROM charges")]
        return sorted(rows, key=lambda r: (r["paid_on"], r["id"]), reverse=True)

    def save(self, args):
        key, version = args.get("id"), args.get("version", 0)
        if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z0-9._:-]{1,100}", key):
            raise ValueError("请提供稳定的账单编号。")
        if type(version) is not int or version < 0:
            raise ValueError("账单版本无效。")
        bill = _bill(args)
        with self._write() as db:
            db.execute("BEGIN IMMEDIATE")
            current = db.execute("SELECT version,body FROM charges WHERE id=?", (key,)).fetchone()
            if current and json.loads(current[1]) == bill:
                return dict(id=key, version=current[0], **bill)
            if (current[0] if current else 0) != version:
                raise ValueError("账单已更新，请刷新后重新打开。")
            db.execute("""INSERT INTO charges VALUES(?,?,?)
                       ON CONFLICT(id) DO UPDATE SET version=excluded.version, body=excluded.body""",
                       (key, version + 1, json.dumps(bill, ensure_ascii=False)))
        return dict(id=key, version=version + 1, **bill)


def _allocation(entry, start, through):
    """Subtract rounded cumulative cents so adjacent slices exactly sum to the bill."""
    first, last = _day(entry["start"]), _day(entry["through"])
    if through < first or start > last:
        return None
    days = (last - first).days + 1

    def cumulative(n):
        return (entry["cents"] * n + days // 2) // days

    return cumulative((min(through, last) - first).days + 1) - cumulative((max(first, start) - first).days)


def bills(entries, start, through):
    paid, allocated = {}, {}
    rows = []

    def add(table, row, cents):
        bucket = table.setdefault(row["currency"], {"total": 0})
        kind = row["kind"]
        bucket[kind] = bucket.get(kind, 0) + cents
        bucket["total"] += cents

    for entry in entries:
        in_cash = not entry["voided"] and start <= _day(entry["paid_on"]) <= through
        allocation = None if entry["voided"] else _allocation(entry, start, through)
        if in_cash:
            add(paid, entry, entry["cents"])
        if allocation is not None:
            add(allocated, entry, allocation)
        rows.append(dict(entry, in_cash=in_cash, allocated_cents=allocation))
    return {"paid": paid, "allocated": allocated, "entries": rows}


def _related_tokens(billing, samples):
    """Per currency, count each harness-day once even for overlapping bills."""
    links = defaultdict(lambda: defaultdict(list))
    for entry in billing["entries"]:
        if entry["allocated_cents"] is not None:
            for name in entry["harnesses"]:
                links[entry["currency"]][name].append((entry["start"], entry["through"]))
    for currency, sources in links.items():
        tokens = sum(r["input"] + r["output"] for r in samples
                     if any(a <= r["hour"][:10] <= b for a, b in sources.get(r["source"], ())))
        billing["allocated"][currency]["related_tokens"] = tokens


def _period(query, today, entries, usage):
    if "start" in query or "through" in query:
        start, end = _day(query.get("start")), _day(query.get("through"))
        if start > end or end > today:
            raise ValueError("请按先后顺序选择日期，最晚到今天。")
        return start, end
    period = query.get("period", "month")
    if period == "today":
        return today, today
    if period == "week":
        return today - timedelta(days=6), today
    if period == "month":
        return today.replace(day=1), today
    if period == "last_month":
        end = today.replace(day=1) - timedelta(days=1)
        return end.replace(day=1), end
    if period == "all":
        dates = [today.isoformat()]
        dates.extend(min(e["start"], e["paid_on"]) for e in entries if not e["voided"])
        dates.extend(r["hour"][:10] for r in usage)
        return _day(min(dates)), today
    raise ValueError("请选择统计周期。")


def _by_harness(rows):
    grouped = defaultdict(list)
    for row in rows:
        grouped[row["source"]].append(row)
    results = []
    for source, samples in grouped.items():
        breakdown = defaultdict(list)
        for row in samples:
            breakdown[row["model"], row["band"]].append(row)
        totals = rollup(samples)
        tiers = []
        for (model, band), parts in breakdown.items():
            values = rollup(parts)
            rates, currency = parts[0]["rates"], parts[0]["currency"]
            tiers.append({"model": model, "band": band, "rates": rates, "currency": currency,
                          "amount": values["estimated_cost"].get(currency),
                          **{k: values[k] for k in ("tokens", "calls", "cached", "write", "input", "output")}})
        results.append(dict(totals, source=source, tiers=sorted(tiers, key=lambda t: -t["tokens"])))
    return sorted(results, key=lambda r: -r["tokens"])


def report(book, agents, query, *, cache_allowed=None):
    """A cached read keeps billing and date filters usable during the first scan."""
    refresh = query.get("refresh")
    if refresh in ("1", "force"):
        snapshot = agents.read(force=refresh == "force")
    else:
        snapshot = agents.latest or book.preview()
    today = datetime.now(HKT).date()
    entries = book.entries()
    rows = snapshot["usage"] if snapshot else []
    start, end = _period(query, today, entries, rows)
    result = {"today": today.isoformat(), "start": start.isoformat(), "through": end.isoformat(),
              "billing": bills(entries, start, end), "currencies": CURRENCIES, "harnesses": dict(HARNESS_NAMES),
              "usage": None}
    for entry in entries:
        for source in entry["harnesses"]:
            result["harnesses"].setdefault(source, source)
    if snapshot is None:
        return result
    days = defaultdict(int)
    chosen = []
    for row in rows:
        result["harnesses"].setdefault(row["source"], row["source"])
        day = row["hour"][:10]
        if result["start"] <= day <= result["through"]:
            chosen.append(row)
            days[day] += row["input"] + row["output"]
    _related_tokens(result["billing"], chosen)
    result["usage"] = dict(rollup(chosen), by_harness=_by_harness(chosen), days=days,
                           sampled_at=snapshot["sampled_at"], preview=snapshot.get("preview", False),
                           errors=snapshot["errors"])
    if refresh in ("1", "force") and cache_allowed and not snapshot["errors"]:
        try:
            if cache_allowed():
                book.remember(snapshot)
        except sqlite3.Error:
            result["cache_warning"] = "用量已更新，未能保存下次启动的预览。"
    return result
