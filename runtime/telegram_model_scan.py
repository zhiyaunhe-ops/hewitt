"""Record daily changes to the selectable models on the Oracle Codex account."""
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
import subprocess


def main():
    proc = subprocess.run(['/usr/local/bin/codex', 'debug', 'models'], capture_output=True,
                          text=True, check=True, timeout=90)
    catalog = json.loads(proc.stdout)['models']
    cache = json.loads((Path.home() / '.codex/models_cache.json').read_text())
    now = datetime.now(timezone.utc)
    fetched = datetime.fromisoformat(cache['fetched_at'].replace('Z', '+00:00'))
    if now - fetched > timedelta(hours=1):
        raise RuntimeError('No recent account catalog refresh was confirmed')
    models = sorted({m['slug'] for m in catalog if m.get('visibility') == 'list'})
    if not models or set(models) != {m['slug'] for m in cache['models'] if m.get('visibility') == 'list'}:
        raise RuntimeError('Account catalog is empty or differs from the refreshed cache')
    path = Path.home() / '.local/state/yonclaw-telegram/catalog.sqlite3'
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with sqlite3.connect(path) as db:
        db.execute("""CREATE TABLE IF NOT EXISTS scans(
            checked TEXT PRIMARY KEY, fetched TEXT NOT NULL, models TEXT NOT NULL,
            added TEXT NOT NULL, removed TEXT NOT NULL)""")
        previous = db.execute('SELECT models FROM scans ORDER BY checked DESC LIMIT 1').fetchone()
        old = set(json.loads(previous[0])) if previous else set(models)
        added, removed = sorted(set(models) - old), sorted(old - set(models))
        db.execute('INSERT INTO scans VALUES(?,?,?,?,?)',
                   (now.isoformat(), cache['fetched_at'], json.dumps(models), json.dumps(added), json.dumps(removed)))
    print(json.dumps(dict(count=len(models), baseline=previous is None, added=added, removed=removed)))


if __name__ == '__main__':
    main()
