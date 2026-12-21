"""Offline functional checks for DSH SSH arrivals."""
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / 'dsh_sync.py'


class HeartbeatTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.db = self.root / 'ledger.sqlite'
        self.env = os.environ.copy()
        self.env.pop('SSH_CONNECTION', None)

    def run_cli(self, *args, ssh=None):
        env = self.env.copy()
        if ssh is not None:
            env['SSH_CONNECTION'] = ssh
        return subprocess.run([sys.executable, str(SCRIPT), *map(str, args)], env=env,
                              capture_output=True, text=True)

    def rows(self):
        with closing(sqlite3.connect(self.db)) as con:
            return con.execute('SELECT host,received,destination,source FROM ssh_heartbeats').fetchall()

    def packet(self, host):
        packet = self.root / f'{host}.json'
        raw = json.dumps(dict(schema=1, host=host, harness='dsh', captured_at=123,
                              events=[], observations=[])).encode()
        packet.write_bytes(raw)
        return packet, hashlib.sha256(raw).hexdigest()

    def test_independent_heartbeat_uses_ssh_environment_and_updates_host(self):
        before = int(time.time() * 1000)
        for ssh in ('192.0.2.1 1234 198.51.100.1 22', '192.0.2.2 1235 198.51.100.2 22'):
            result = self.run_cli('heartbeat', '--host', 'MY_BEN', '--db', self.db, ssh=ssh)
            self.assertEqual(0, result.returncode, result.stderr)
        rows = self.rows()
        self.assertEqual(1, len(rows))
        host, received, destination, source = rows[0]
        self.assertEqual(('MY_BEN', '198.51.100.2', 'heartbeat'), (host, destination, source))
        self.assertLessEqual(before, received)
        self.assertLessEqual(received, int(time.time() * 1000))

    def test_heartbeat_and_ingest_keep_separate_arrivals_for_same_host(self):
        packet, digest = self.packet('MY_BEN')
        commands = [
            (('heartbeat', '--host', 'MY_BEN', '--db', self.db), '198.51.100.1'),
            (('ingest', '--packet', packet, '--db', self.db, '--sha256', digest), '198.51.100.2'),
            (('heartbeat', '--host', 'MY_BEN', '--db', self.db), '198.51.100.3'),
            (('ingest', '--packet', packet, '--db', self.db, '--sha256', digest), '198.51.100.4'),
        ]
        for args, destination in commands:
            result = self.run_cli(*args, ssh=f'192.0.2.1 1234 {destination} 22')
            self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual({('MY_BEN', 'heartbeat', '198.51.100.3'),
                          ('MY_BEN', 'ingest', '198.51.100.4')},
                         {(host, source, destination)
                          for host, _, destination, source in self.rows()})

    def test_independent_heartbeat_without_ssh_fails(self):
        result = self.run_cli('heartbeat', '--host', 'MY_BEN', '--db', self.db)
        self.assertNotEqual(0, result.returncode)

    def test_ingest_records_packet_host_over_ssh_and_supports_local_ingest(self):
        packet, digest = self.packet('remote-host')
        result = self.run_cli('ingest', '--packet', packet, '--db', self.db, '--sha256', digest,
                              ssh='192.0.2.1 1234 198.51.100.1 22')
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual(('remote-host', '198.51.100.1', 'ingest'),
                         (self.rows()[0][0], self.rows()[0][2], self.rows()[0][3]))
        packet, digest = self.packet('local-host')
        result = self.run_cli('ingest', '--packet', packet, '--db', self.db, '--sha256', digest)
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual(['remote-host'], [row[0] for row in self.rows()])
        with closing(sqlite3.connect(self.db)) as con:
            self.assertEqual(2, con.execute('SELECT count(*) FROM packets').fetchone()[0])


if __name__ == '__main__':
    unittest.main()
