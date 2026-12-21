from datetime import datetime
from collections import defaultdict
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from hud_activity import buckets, hewitt_minutes, count_turns, yoncode_turns


class ActivityTests(unittest.TestCase):
    def test_hourly_union_and_midnight(self):
        now = datetime.fromisoformat('2026-12-16T00:05:00+08:00')
        start = int(now.timestamp() // 60) - 5
        result = buckets({'codex': {start-1, start, start+1},
                          'dsh': {start, start+3}, 'hewitt': {start+3}}, now)
        self.assertEqual(result['hours']['2026-12-16T00']['all'], 3)
        self.assertEqual(result['days']['2026-12-15']['all'], 1)
        self.assertEqual(result['hours']['2026-12-16T00']['dsh'], 2)
        self.assertEqual(result['first']['codex'], '2026-12-15T23')

    def test_claim_identity_progress_and_distinct_hourly_counts(self):
        with tempfile.TemporaryDirectory() as folder:
            self.store = self
            self.db = Path(folder) / 'test.db'
            con = sqlite3.connect(self.db)
            con.execute('CREATE TABLE events(seq INTEGER PRIMARY KEY,item_id TEXT,action TEXT,at REAL,data TEXT)')
            start = datetime.fromisoformat('2026-11-23T12:00:00+08:00').timestamp()
            for i, (action, elapsed, data) in enumerate([
                ('claimed',0,{'worker':'Astra'}), ('checkpoint',65,{}),
                ('claimed',125,{'worker':'Native Sol / Medium'}),
                ('claimed',185,{'worker':'Astra / Dots'}),
                ('claimed',245,{'worker':'Sol / Codex'}),
                ('claimed',90,{'worker':'DSH / YonCode'}), ('claimed',3610,{'worker':'YonCode'}),
                ('progress_observed',3700,{'last_progress_at':start + 3610}),
                ('progress_observed',3900,{'last_progress_at':start + 3610})]):
                con.execute('INSERT INTO events VALUES(?,?,?,?,?)',(i,'x',action,start+elapsed,json.dumps(data)))
            con.commit()
            con.close()
            models = defaultdict(lambda: defaultdict(set))
            minutes = hewitt_minutes(self.db, models)
            base = int(start // 60)
            self.assertEqual(dict(minutes), {
                'yoncode': {base+1, base+60}, 'dots': {base+3},
                'codex': {base, base+1, base+2, base+4},
            })
            self.assertEqual(models['codex']['astra'], {base,base+1})
            self.assertEqual(models['codex']['sol'], {base+2,base+4})
            self.assertEqual(models['dots']['astra'], {base+3})
            self.assertEqual(models['yoncode']['deepseek'], minutes['yoncode'])

    def test_turns_are_additive_and_dispatch_is_not_a_turn(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'test.db'
            con = sqlite3.connect(path)
            con.execute('CREATE TABLE events(seq INTEGER PRIMARY KEY,item_id TEXT,action TEXT,at REAL,data TEXT)')
            con.execute('CREATE TABLE attempts(id TEXT,provider TEXT,provider_session_id TEXT,started REAL,detail TEXT)')
            stamp = datetime.fromisoformat('2026-11-23T12:05:00+08:00').timestamp()
            for key, detail in [('a', {'provider_invoked': True}), ('b', {'turn_returned_at': stamp+10}),
                                ('c', {'provider_invoked': False}), ('d', {})]:
                con.execute('INSERT INTO attempts VALUES(?,?,?,?,?)',(key,'yoncode','session',stamp,json.dumps(detail)))
            for key in ('a','a','c'):
                con.execute("INSERT INTO events(item_id,action,at,data) VALUES('i','progress_observed',?,?)",
                            (stamp,json.dumps({'request_id':key})))
            con.execute("INSERT INTO events(item_id,action,at,data) VALUES('i','claimed',?,'{}')",(stamp,))
            con.commit()
            con.close()
            self.assertFalse(hewitt_minutes(path))
            turns = yoncode_turns(path)
            self.assertEqual(set(turns), {'a','b'})
            result = count_turns(turns.values(),datetime.fromtimestamp(stamp))
            self.assertEqual(result['hours']['2026-11-23T12'], {'all':2, 'deepseek':2})


if __name__ == '__main__':
    unittest.main()
