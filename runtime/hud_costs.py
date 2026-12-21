"""Hourly API equivalents. Inputs include cache reads and writes; outputs include reasoning."""
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime
from decimal import Decimal
import sqlite3

from token_imports import HKT
from token_sources import discover_token_sources

# Published holiday ranges (inclusive); weekends always receive idle pricing.
HOLIDAYS = {
    2026: ((101,103), (215,223), (404,406), (501,505), (619,621), (925,927), (1001,1007)),
    2027: ((101,103), (205,213), (403,405), (501,505), (609,609), (915,915), (1001,1007)),
}

# https://api-docs.deepseek.com/zh-cn/quick_start/pricing
# https://developers.openai.com/api/docs/pricing
# https://ai.google.dev/gemini-api/docs/pricing
# https://docs.anthropic.com/en/docs/about-claude/pricing
# Units per million tokens: regular input, cache read, cache write, output.
PRICES = {
    'deepseek-flash': ('CNY', 'deepseek', (2, .04, 2, 8)),
    'deepseek-v4-pro': ('CNY', 'deepseek', (9, .30, 9, 27)),
    'gpt-6.3-astra': ('USD', 'astra', (8, .4, 10, 40)),
    'gpt-6.2-astra': ('USD', 'astra', (8, .4, 10, 40)),
    'gpt-6.2-sol': ('USD', 'sol', (2, .1, 2.5, 10)),
    'gpt-6.1-sol': ('USD', 'sol', (2, .1, 2.5, 10)),
    'gpt-6-sol': ('USD', 'sol', (2, .2, 2.5, 10)),
    'gpt-6.1-terra': ('USD', 'terra', (1, .05, 1.25, 5)),
    'gpt-6-luna': ('USD', 'luna', (.1, .01, .125, .5)),
    'gpt-5.5': ('USD', 'gpt', (5, .5, 5, 30)),
    'gpt-5.4': ('USD', 'gpt', (2.5, .25, 2.5, 15)),
    'gemini-4-carbon': ('USD', 'gemini', (4, .2, 4, 20)),
    'gemini-4-neon': ('USD', 'gemini', (3, .15, 3, 15)),
    'gemini-4-hydrogen': ('USD', 'gemini', (1.5, .075, 1.5, 7.5)),
    'claude-opus-5-5': ('USD', 'opus', (4, .2, 5, 20)),
    'claude-sonnet-5-5': ('USD', 'sonnet', (2, .1, 2.5, 10)),
    'claude-sonnet-5': ('USD', 'sonnet', (2, .2, 2.5, 10)),
    'claude-opus-4-8': ('USD', 'opus', (5, .5, 6.25, 25)),
    'claude-opus-4-7': ('USD', 'opus', (5, .5, 6.25, 25)),
    'claude-opus-4-6': ('USD', 'opus', (5, .5, 6.25, 25)),
    'claude-opus-4-5': ('USD', 'opus', (5, .5, 6.25, 25)),
    'claude-sonnet-4-6': ('USD', 'sonnet', (3, .3, 3.75, 15)),
    'claude-sonnet-4-5': ('USD', 'sonnet', (3, .3, 3.75, 15)),
    'claude-haiku-4-5': ('USD', 'haiku', (1, .1, 1.25, 5)),
}

MODEL_PREFIXES = tuple(name for name in PRICES if name.startswith(('gemini-', 'claude-')))


def normalize_model(model):
    if not isinstance(model, str) or not model:
        return 'unknown'
    name = model.strip().lower().split('[', 1)[0].rsplit('/', 1)[-1]
    if name.startswith('claude-'):
        name = name.replace('.', '-')
    if name in ('deepseek-v4-flash', 'deepseek-v4.1-flash', 'deepseek-v4.1-flash-1214',
                'deepseek-v4-flash-vision-exp'):
        return 'deepseek-flash'
    if name in PRICES:
        return name
    for prefix in MODEL_PREFIXES:
        if name.startswith(prefix + '-'):
            suffix = name[len(prefix)+1:]
            if suffix in ('xhigh', 'high', 'medium', 'low', 'tiered-xhigh', 'thinking', 'preview'):
                return prefix
            if len(suffix) == 8 and suffix.isdigit():
                return prefix
    return 'unknown'


def peak(hour):
    d = datetime.fromisoformat(hour)
    return (d.weekday() < 5 and (9 <= d.hour < 12 or 14 <= d.hour < 18)
            and not any(a <= d.month*100+d.day <= b for a, b in HOLIDAYS.get(d.year, ())))


def api_equivalent(row):
    """Standard token prices, not a charge. Cache hits/writes are subsets."""
    if row['rates'] is None:
        return None
    counts = (row['input'] - row['cached'] - row['write'], row['cached'], row['write'], row['output'])
    return sum(n * Decimal(str(rate)) for n, rate in zip(counts, row['rates'])) / 1_000_000


def rollup(rows):
    totals, models = Counter(), Counter()
    by_currency = defaultdict(Decimal)
    for row in rows:
        for key in ('input', 'output', 'cached', 'write', 'calls'):
            totals[key] += row[key]
        tokens = row['input'] + row['output']
        models[row['model']] += tokens
        if row['amount'] is None:
            totals['unpriced_tokens'] += tokens
        else:
            by_currency[row['currency']] += Decimal(str(row['amount']))
    return {**{k: totals[k] for k in ('input', 'output', 'cached', 'write', 'calls', 'unpriced_tokens')},
            'tokens': totals['input'] + totals['output'], 'models': dict(models),
            'estimated_cost': {k: float(v) for k, v in sorted(by_currency.items())}}


def summarize(source, records):
    groups = defaultdict(Counter)
    for hour, model, sent, cached, written, output in records:
        model = normalize_model(model)
        long = model.startswith('gpt-') and sent > 272000
        groups[hour, model, long].update(input=sent, cached=cached, write=written, output=output, calls=1)
    for (hour, model, long), counts in groups.items():
        yield priced_row(source, hour, model, long, counts)


def priced_row(source, hour, model, long, counts):
    currency, family, rates = PRICES.get(model, (None, 'unknown', None))
    band = 'standard'
    if currency == 'CNY':
        band = 'peak' if peak(hour) else 'idle'
        if band == 'idle':
            rates = [r/2 for r in rates]
    elif long:
        band = 'long'
        rates = [r * multiplier for r, multiplier in zip(rates, (2, 2, 2, 1.5))]
    row = dict(counts, hour=hour, source=source, model=model, family=family,
               currency=currency, band=band, rates=rates)
    row['amount'] = float(api_equivalent(row)) if rates else None
    return row


# Only settled upstream requests. Forked sessions can inherit a verbatim prefix.
USAGE = """
    WITH receipts AS (
        SELECT CAST(u.at / 3600000 AS INTEGER) AS hour,
               CASE WHEN json_valid(u.payload) THEN u.payload END AS payload
        FROM (SELECT DISTINCT session_id FROM egress_usage) ids
        JOIN egress_usage u ON u.session_id=ids.session_id
        LEFT JOIN sessions s ON s.session_id=u.session_id
        WHERE u.row_type='S' AND u.at <= ?
          AND (s.parent_session_id IS NULL OR NOT EXISTS (
            SELECT 1 FROM egress_usage p
            WHERE p.session_id=s.parent_session_id AND p.op_seq=u.op_seq
              AND p.at=u.at AND p.row_type=u.row_type AND p.payload=u.payload))
    ), counts AS MATERIALIZED (
        SELECT hour, json_extract(payload,'$.model') AS model,
               json_extract(payload,'$.s.input') AS sent,
               json_extract(payload,'$.s.cached') AS cached,
               json_extract(payload,'$.s.output') AS output
        FROM receipts
    )
    SELECT hour, model, sent > 272000,
           typeof(sent)='integer' AND typeof(cached)='integer' AND typeof(output)='integer'
             AND cached BETWEEN 0 AND sent AND output >= 0 AND hour >= 0 AS valid,
           sum(sent), sum(cached), sum(output), count(*)
    FROM counts GROUP BY 1,2,3,4
"""


class YonUsage:
    def __init__(self, *, search_roots=None, paths_provider=None):
        self.search_roots = tuple(search_roots) if search_roots is not None else None
        self.paths_provider = paths_provider
        self.path = None
        self.cache = {}
        self.skipped = 0

    def paths(self):
        if self.path is not None:
            return [self.path] if self.path.is_file() else []
        if self.paths_provider is not None:
            return [path for path in self.paths_provider() if path.is_file()]
        if self.search_roots is not None:
            return discover_token_sources(
                self.search_roots, sources=('yoncode',), include_defaults=False,
            )['yoncode']
        return discover_token_sources(sources=('yoncode',))['yoncode']

    def _store(self, path):
        groups = defaultdict(Counter)
        skipped = 0
        cutoff = int(datetime.now().timestamp()*1000)
        with closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro', uri=True, timeout=2)) as db:
            for stamp, model, long, valid, sent, cached, output, calls in db.execute(USAGE, (cutoff,)):
                if not valid:
                    skipped += calls
                    continue
                model = normalize_model(model)
                long = model.startswith('gpt-') and bool(long)
                groups[stamp, model, long].update(input=sent, cached=cached, write=0, output=output, calls=calls)
        return groups, skipped

    def read(self, paths=None):
        by_hour = defaultdict(Counter)
        current = {}
        self.skipped = 0
        for path in self.paths() if paths is None else paths:
            try:
                stat = path.stat()
                wal = path.with_name(path.name + '-wal')
                key = (path, stat.st_size, stat.st_mtime_ns, wal.stat().st_mtime_ns if wal.exists() else None)
                current[key] = self.cache[key] if key in self.cache else self._store(path)
            except (OSError, sqlite3.Error):
                self.skipped += 1
                continue
            groups, skipped = current[key]
            self.skipped += skipped
            for group, counts in groups.items():
                by_hour[group].update(counts)
        self.cache = current
        return [priced_row('yoncode', datetime.fromtimestamp(stamp*3600, HKT).isoformat()[:13],
                           model, long, counts)
                for (stamp, model, long), counts in sorted(by_hour.items())]
