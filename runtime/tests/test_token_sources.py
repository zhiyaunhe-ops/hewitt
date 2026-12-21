import io
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from token_sources import SourceCache, ZSTD_MAGIC, discover_token_sources, main


def _make_yoncode_db(path: Path, sent=100, cached=20, output=5):
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path)
    db.executescript("""
        CREATE TABLE sessions(session_id, parent_session_id);
        CREATE TABLE egress_usage(session_id, op_seq, at, row_type, payload);
        INSERT INTO sessions VALUES ('s1', NULL);
    """)
    db.execute(
        'INSERT INTO egress_usage VALUES (?,?,?,?,?)',
        ('s1', 1, 1760000000000, 'S', json.dumps({'s': {'input': sent, 'cached': cached, 'output': output}})),
    )
    db.commit()
    db.close()


def _varint(value: int) -> bytes:
    out = bytearray()
    while True:
        byte = value & 127
        value >>= 7
        if value:
            out.append(byte | 128)
        else:
            out.append(byte)
            return bytes(out)


def _pb_varint(field: int, value: int) -> bytes:
    return _varint((field << 3) | 0) + _varint(value)


def _pb_bytes(field: int, payload: bytes) -> bytes:
    return _varint((field << 3) | 2) + _varint(len(payload)) + payload


def _make_antigravity_db(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path)
    db.executescript("""
        CREATE TABLE trajectory_meta(trajectory_id TEXT PRIMARY KEY);
        CREATE TABLE steps(idx INTEGER PRIMARY KEY, step_type INTEGER, metadata BLOB);
        CREATE TABLE gen_metadata(idx INTEGER PRIMARY KEY, data BLOB);
    """)
    gm_inner = _pb_varint(3, 1532) + _pb_bytes(19, b'gemini-4-neon') + _pb_bytes(21, b'Gemini 4 Neon (High)')
    db.execute('INSERT INTO gen_metadata VALUES (0, ?)', (_pb_bytes(1, gm_inner),))
    ts = _pb_bytes(1, _pb_varint(1, 1797572655))
    usage = (
        _pb_varint(1, 1532)
        + _pb_varint(2, 1000)
        + _pb_varint(3, 200)
        + _pb_varint(5, 4000)
        + _pb_bytes(7, b'req-ag-1')
    )
    meta = ts + _pb_bytes(9, usage) + _pb_varint(11, 1532)
    db.execute('INSERT INTO steps VALUES (0, 14, ?)', (ts,))
    db.execute('INSERT INTO steps VALUES (1, 15, ?)', (meta,))
    db.commit()
    db.close()


class TokenSourceDiscoveryTests(unittest.TestCase):
    def test_discovers_all_sources_from_arbitrary_folder_names(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            yon_db = root / 'renamed-bc' / 'nested-worker' / 'custom.db'
            _make_yoncode_db(yon_db)

            ag_db = root / 'moved-ag-profile' / 'chats' / 'conv-1.db'
            _make_antigravity_db(ag_db)

            dsh_file = root / 'alt-dsh' / 'workspace-a' / 'stream.jsonl.zstd'
            dsh_file.parent.mkdir(parents=True)
            dsh_file.write_bytes(ZSTD_MAGIC + b'\x00' * 16)

            codex_file = root / 'custom-codex' / '2026' / 'rollout-1.jsonl'
            codex_file.parent.mkdir(parents=True)
            codex_file.write_text(json.dumps({'type': 'session_meta', 'payload': {'id': 'c1'}}) + '\n', encoding='utf-8')

            yb_file = root / 'yonyou-bridge' / 'sessions' / 'rollout-2.jsonl'
            yb_file.parent.mkdir(parents=True)
            yb_file.write_text(json.dumps({'type': 'session_meta', 'payload': {'id': 'y1'}}) + '\n', encoding='utf-8')

            claude_file = root / 'claude-logs' / 'proj' / 'abc.jsonl'
            claude_file.parent.mkdir(parents=True)
            claude_file.write_text(
                json.dumps({'type': 'assistant', 'sessionId': 's1', 'message': {'usage': {'cache_read_input_tokens': 10}}}) + '\n',
                encoding='utf-8',
            )

            # Unrelated SQLite and backup directories must be ignored.
            other_db = root / 'misc' / 'unrelated.db'
            other_db.parent.mkdir(parents=True)
            con = sqlite3.connect(other_db)
            con.execute('CREATE TABLE notes(id INT)')
            con.commit()
            con.close()

            backup_db = root / 'renamed-bc.backup-20261201' / 'store' / 'index.db'
            _make_yoncode_db(backup_db)

            found = discover_token_sources([root], include_defaults=False)
            self.assertEqual(found['yoncode'], [yon_db])
            self.assertEqual(found['antigravity'], [ag_db])
            self.assertEqual(found['dsh'], [dsh_file])
            self.assertEqual(found['codex'], [codex_file])
            self.assertEqual(found['yonbuddy'], [yb_file])
            self.assertEqual(found['claude'], [claude_file])

    def test_native_and_portable_scans_match_at_pruning_boundaries(self):
        import token_sources
        if not token_sources._installed_scanner():
            self.skipTest('Install the Windows source scanner to test native traversal')
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            for name in ('项目 A', 'backup', 'old.backup-2026', '.venv-test', 'node_modules',
                         'active/sub', 'active/sub/too-deep'):
                path = root / name / 'run.JSONL'
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text('{"type":"session_meta"}\\n', encoding='utf8')
            native = discover_token_sources([root], include_defaults=False, max_depth=2)
            with patch.object(token_sources, '_installed_scanner', return_value=None):
                portable = discover_token_sources([root], include_defaults=False, max_depth=2)
            self.assertEqual(native, portable)
            self.assertEqual(len(native['codex']), 2)

    def test_env_var_roots_and_cache(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            ag_db = root / 'anywhere' / 'conv.db'
            _make_antigravity_db(ag_db)
            cache = SourceCache(roots=[root], sources=('antigravity',), ttl=60.0, include_defaults=False)
            self.assertEqual(cache.get('antigravity'), [ag_db])
            # New file appears after force refresh.
            ag_db2 = root / 'anywhere' / 'conv2.db'
            _make_antigravity_db(ag_db2)
            self.assertEqual(cache.get('antigravity'), [ag_db])
            self.assertEqual(cache.get('antigravity', force=True), [ag_db, ag_db2])

    def test_dsh_proxy_is_not_also_a_yoncode_store(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            _make_yoncode_db(root / "proxy/index.db")
            _make_yoncode_db(root / "real/index.db")
            with patch.dict(os.environ, BILI_SESSIONS_DIR=str(root / "proxy")):
                found = discover_token_sources([root], include_defaults=False)
            self.assertEqual(found["yoncode"], [root / "real/index.db"])

    def test_cli_json_and_summary(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            _make_yoncode_db(root / 'any-yon' / 'index.db', sent=120, cached=20, output=10)
            _make_antigravity_db(root / 'any-ag' / 'c1.db')
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = main(['--root', str(root), '--no-defaults', '--source', 'yoncode', 'antigravity', '--summary', '--json'])
            self.assertEqual(rc, 0)
            data = json.loads(buf.getvalue())
            self.assertEqual(len(data['sources']['yoncode']), 1)
            self.assertEqual(len(data['sources']['antigravity']), 1)
            self.assertEqual(data['summary']['yoncode']['tokens'], 130)
            self.assertEqual(data['summary']['antigravity']['tokens'], 5200)
            self.assertEqual(data['summary']['antigravity']['input'], 5000)
            self.assertEqual(data['summary']['antigravity']['cached'], 4000)
            self.assertEqual(data['summary']['antigravity']['output'], 200)
            self.assertIn('USD', data['summary']['antigravity']['estimated_cost'])


if __name__ == '__main__':
    unittest.main()
