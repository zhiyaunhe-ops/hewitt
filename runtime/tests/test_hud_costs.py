import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from codex_turns import CodexTurns
from hud_activity import AgentActivity, antigravity_minutes
from hud_costs import YonUsage, normalize_model, peak, summarize


class UsageTests(unittest.TestCase):
    def test_time_bands_and_holidays(self):
        self.assertEqual([h for h in range(24) if peak(f'2026-12-16T{h:02}')],
                         [9, 10, 11, 14, 15, 16, 17])
        for day in ('2026-12-13', '2026-10-01', '2027-01-01'):
            self.assertFalse(peak(day+'T10'))
        rows = list(summarize('yoncode', [(f'2026-12-16T{h}', 'deepseek-flash', 100, 80, 0, 2)
                                          for h in (11, 12)]))
        self.assertEqual(rows[0]['rates'], (2, .04, 2, 8))
        self.assertEqual(rows[1]['rates'], [1, .02, 1, 4])

    def test_only_new_settlements(self):
        with tempfile.TemporaryDirectory() as folder:
            usage = YonUsage()
            usage.path = Path(folder)/'test.db'
            db = sqlite3.connect(usage.path)
            db.executescript("""
                CREATE TABLE sessions(session_id,parent_session_id);
                CREATE TABLE egress_usage(session_id,op_seq,at,row_type,payload);
                INSERT INTO sessions VALUES ('a',NULL),('b','a');
            """)
            for session, seq, kind in [('a',1,'S'),('b',1,'S'),('b',2,'F'),('b',3,'S')]:
                db.execute('INSERT INTO egress_usage VALUES (?,?,1760000000000,?,?)',
                           (session,seq,kind,json.dumps({'s':dict(input=100,cached=60,output=4)})))
            db.commit()
            db.close()
            row, = usage.read()
            self.assertEqual((row['input'], row['cached'], row['output'], row['calls']), (200,120,8,2))

    def test_reads_every_yoncode_session_store(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            for name, sent in (('a', 100), ('b', 50)):
                store = root / 'billion-context' / 'yoncode-sessions' / name / 'store'
                store.mkdir(parents=True)
                db = sqlite3.connect(store / 'index.db')
                db.executescript("""
                    CREATE TABLE sessions(session_id,parent_session_id);
                    CREATE TABLE egress_usage(session_id,op_seq,at,row_type,payload);
                    INSERT INTO sessions VALUES ('s',NULL);
                """)
                db.execute('INSERT INTO egress_usage VALUES (?,?,?,?,?)',
                           ('s', 1, 1760000000000, 'S', json.dumps({'s': {'input': sent, 'cached': 0, 'output': 1}})))
                db.commit()
                db.close()
            with patch.dict(os.environ, LOCALAPPDATA=str(root)), patch.object(Path, "home", return_value=root):
                row, = YonUsage().read()
            self.assertEqual((row['input'], row['output'], row['calls']), (150, 2, 2))

    def test_yoncode_mixed_models_per_receipt_and_invalid_stores(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            valid = root / "settled.db"
            db = sqlite3.connect(valid)
            db.executescript("""
                CREATE TABLE sessions(session_id,parent_session_id);
                CREATE TABLE egress_usage(session_id,op_seq,at,row_type,payload);
                INSERT INTO sessions VALUES ('a',NULL);
            """)
            for i, (model, sent, cached) in enumerate([
                ("deepseek/deepseek-flash", 100, 10), ("gpt-6.2-sol", 272000, 10),
                ("gpt-6.2-sol", 272001, 100000), ("gpt-6.2-sol", 100, 110),
                (None, 20, 10),
            ]):
                db.execute("INSERT INTO egress_usage VALUES ('a',?,1760000000000,'S',?)",
                           (i,json.dumps(dict(model=model, s=dict(input=sent,cached=cached,output=5)))))
            db.execute("INSERT INTO egress_usage VALUES ('a',9,1760000000000,'S','not JSON')")
            db.commit()
            db.close()
            usage = YonUsage()
            rows = usage.read([root / "missing.db", valid])
            self.assertEqual(usage.skipped, 3)
            self.assertEqual({r["currency"] for r in rows}, {"CNY","USD",None})
            self.assertEqual({r["band"] for r in rows if r["currency"]=="USD"}, {"standard", "long"})
            self.assertEqual(sum(r["calls"] for r in rows), 4)
            self.assertIsNone(next(r for r in rows if r["model"]=="unknown")["amount"])

    def test_distinct_responses_and_per_request_tier(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            events = [('session_meta',dict(id='x')), ('turn_context',dict(turn_id='t',model='gpt-6.2-sol'))]
            for n in (272000,272001):
                events.append(('token_usage_record',dict(response_id=str(n),turn_id='t',
                    usage=dict(input_tokens=n, cached_input_tokens=600,output_tokens=11,reasoning_output_tokens=9))))
            for filename in ('a','b'):
                (root/(filename+'.jsonl')).write_text(''.join(
                    json.dumps(dict(type=k,payload=p,timestamp='2026-12-16T01:00:00Z'))+'\n' for k,p in events))
            usage = {}
            CodexTurns([root]).daily(usage=usage)
            standard, long = summarize('codex', usage.values())
            self.assertEqual(standard['rates'], (2,.1,2.5,10))
            self.assertEqual(long['rates'], [4,.2,5,15])
            self.assertEqual(long['hour'], '2026-12-16T09')
            self.assertEqual(long['output'], 11)

    def test_antigravity_models_and_pricing(self):
        self.assertEqual(normalize_model('gemini-4-neon-xhigh'), 'gemini-4-neon')
        self.assertEqual(normalize_model('gemini-4-hydrogen-tiered-xhigh'), 'gemini-4-hydrogen')
        self.assertEqual(normalize_model('gemini-4-carbon-high'), 'gemini-4-carbon')
        self.assertEqual(normalize_model('claude-opus-5-5-medium'), 'claude-opus-5-5')
        self.assertEqual(normalize_model('deepseek-v4.1-flash[1m]'), 'deepseek-flash')
        rows = list(summarize('antigravity', [
            ('2026-12-18T14', 'gemini-4-neon-xhigh', 50000, 40000, 0, 1000),
            ('2026-12-18T14', 'gemini-4-hydrogen-tiered-xhigh', 20000, 15000, 0, 500),
            ('2026-12-18T14', 'claude-opus-5-5-medium', 10000, 8000, 0, 200),
        ]))
        by_model = {r['model']: r for r in rows}
        self.assertEqual(by_model['gemini-4-neon']['rates'], (3, .15, 3, 15))
        self.assertEqual(by_model['gemini-4-neon']['family'], 'gemini')
        self.assertEqual(by_model['gemini-4-hydrogen']['rates'], (1.5, .075, 1.5, 7.5))
        self.assertEqual(by_model['claude-opus-5-5']['rates'], (4, .2, 5, 20))
        self.assertEqual(by_model['claude-opus-5-5']['family'], 'opus')

    def test_antigravity_db_extracts_usage_models_and_checkpoint(self):
        def varint(n):
            out = bytearray()
            while True:
                b = n & 127
                n >>= 7
                if n:
                    out.append(b | 128)
                else:
                    out.append(b)
                    return bytes(out)

        def pb_v(f, n):
            return varint((f << 3) | 0) + varint(n)

        def pb_b(f, b):
            return varint((f << 3) | 2) + varint(len(b)) + b

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            db_path = root / 'any-folder' / 'conv-1.db'
            db_path.parent.mkdir(parents=True)
            db = sqlite3.connect(db_path)
            db.executescript("""
                CREATE TABLE steps(idx INTEGER PRIMARY KEY, step_type INTEGER, metadata BLOB);
                CREATE TABLE gen_metadata(idx INTEGER PRIMARY KEY, data BLOB);
            """)
            gm1 = pb_b(1, pb_v(3, 1532) + pb_b(19, b'gemini-4-neon') + pb_b(21, b'Gemini 4 Neon (High)'))
            gm2 = pb_b(1, pb_v(3, 1401) + pb_b(19, b'claude-opus-5-5-medium'))
            db.execute('INSERT INTO gen_metadata VALUES (0, ?)', (gm1,))
            db.execute('INSERT INTO gen_metadata VALUES (1, ?)', (gm2,))

            ts = pb_b(1, pb_v(1, 1797572655))  # 2026-12-18T13:44:15+08:00
            u1 = pb_v(1, 1532) + pb_v(2, 1200) + pb_v(3, 300) + pb_v(5, 8800) + pb_b(7, b'req-1')
            u2 = pb_v(1, 1401) + pb_v(2, 500) + pb_v(3, 100) + pb_v(5, 9500) + pb_b(7, b'req-2')
            db.execute('INSERT INTO steps VALUES (0, 14, ?)', (ts,))
            db.execute('INSERT INTO steps VALUES (1, 15, ?)', (ts + pb_b(9, u1) + pb_v(11, 1532),))
            # CHECKPOINT step (step_type=23) carries model enum in field 9.1 only.
            db.execute('INSERT INTO steps VALUES (2, 23, ?)', (ts + pb_b(9, u2),))
            db.commit()
            db.close()

            minutes, turns, usage = antigravity_minutes(db_path)
            self.assertIn('gemini', minutes)
            self.assertIn('opus', minutes)
            self.assertEqual(turns[('conv-1', 0)][1], 'gemini')
            self.assertEqual(set(usage), {'req-1', 'req-2'})
            # Input includes cached reads: 1200 + 8800 = 10000
            self.assertEqual(usage['req-1'][1:], ('gemini-4-neon', 10000, 8800, 0, 300))
            self.assertEqual(usage['req-2'][1:], ('claude-opus-5-5-medium', 10000, 9500, 0, 100))

            # End-to-end AgentActivity dynamically discovers both antigravity and yoncode.
            tasks_db = root / 'tasks.sqlite3'
            tcon = sqlite3.connect(tasks_db)
            tcon.execute('CREATE TABLE events(seq INTEGER PRIMARY KEY,item_id TEXT,action TEXT,at REAL,data TEXT)')
            tcon.commit()
            tcon.close()
            activity = AgentActivity(tasks_db, CodexTurns([]), [], search_roots=[root], include_defaults=False)
            result = activity.read()
            ag_rows = [r for r in result['usage'] if r['source'] == 'antigravity']
            self.assertEqual({r['model'] for r in ag_rows}, {'gemini-4-neon', 'claude-opus-5-5'})
            self.assertEqual(sum(r['input'] + r['output'] for r in ag_rows), 20400)

    def test_yon_usage_discovers_arbitrary_moved_folder(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            moved = root / 'completely-different-dir' / 'nested' / 'usage.db'
            moved.parent.mkdir(parents=True)
            db = sqlite3.connect(moved)
            db.executescript("""
                CREATE TABLE sessions(session_id,parent_session_id);
                CREATE TABLE egress_usage(session_id,op_seq,at,row_type,payload);
                INSERT INTO sessions VALUES ('s',NULL);
            """)
            db.execute('INSERT INTO egress_usage VALUES (?,?,?,?,?)',
                       ('s', 1, 1760000000000, 'S', json.dumps({'s': {'input': 300, 'cached': 100, 'output': 20}})))
            db.commit()
            db.close()
            row, = YonUsage(search_roots=[root]).read()
            self.assertEqual((row['input'], row['cached'], row['output'], row['calls']), (300, 100, 20, 1))


if __name__ == '__main__':
    unittest.main()
