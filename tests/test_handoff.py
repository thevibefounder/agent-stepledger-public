import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from stepledger import worker

CLI = str(Path(__file__).resolve().parents[1] / 'bin' / 'stepledger')


class Handoff(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / 'checkout'
        self.root.mkdir()
        self.env = dict(os.environ, STEPLEDGER_HOME=str(Path(tmp.name) / 'data'))
        self.args = [CLI, '--project', str(self.root)]
        self.db = self.call('init')['database']
        self.start('one')

    def call(self, *args, data=None, error=False):
        p = subprocess.run(self.args + ['--json', *args], env=self.env, text=True,
                           input=json.dumps(data), capture_output=True, timeout=10)
        self.assertEqual(p.returncode, 2 if error else 0, p.stderr)
        return json.loads(p.stderr if error else p.stdout)

    def start(self, run):
        self.call('start', data=dict(run_id=run, owner='team', goal='review',
                                    definition_of_done='signed off'))

    def record(self, event='open', step='a', state='started', **extra):
        return self.call('record', data=dict(run_id='one', event_id=event, step_id=step,
                                             state=state, actor='worker', **extra))

    def report(self, command='resume'):
        return self.call(command, '--run', 'one')['handoff']

    def test_mixed_run_and_stale_evidence(self):
        self.assertEqual(self.report()['action'], 'empty')
        source = self.root / 'file.txt'
        source.write_text('before')
        self.record('done', 'old', 'completed', outcome='saved', revision='other',
                    evidence=[dict(kind='artifact', path='file.txt', description='source')])
        self.record('held', 'hold', 'blocked')
        self.record('cancel', 'stop', 'cancelled')
        self.record(next_action='ignored\n\x1b[2J')
        source.write_text('after')
        for command in ('resume', 'status', 'handoff'):
            r = self.report(command)
            self.assertEqual(r['completed'], ['old'])
            self.assertEqual(r['blocked'], ['hold'])
            self.assertEqual(r['cancelled'], ['stop'])
            self.assertEqual(r['unresolved'][0]['worker'], 'untracked')
            self.assertEqual(r['unresolved'][0]['outcome'], 'unknown')
            self.assertEqual(r['action'], 'inspect')
            self.assertFalse(r['automatic_retry'])
            self.assertEqual(r['recheck'], [dict(step_id='old', stale_paths=['file.txt'],
                                                 revision_changed_or_unavailable=True)])
        rendered = subprocess.check_output(self.args + ['handoff', '--run', 'one'],
                                           env=self.env, text=True)
        self.assertIn('stale file "file.txt"', rendered)
        self.assertNotIn('\x1b', rendered)
        self.record('closed', 'a', 'completed', outcome='done')
        self.assertEqual(self.report()['action'], 'recheck')
        self.assertEqual(self.report()['unresolved'], [])

    def test_uncertainty_and_process_reuse(self):
        binding = (123, 'a' * 64, 'time')
        for exc, expected in [(worker.Gone(), 'not_found'), (PermissionError(), 'unavailable'),
                              (OSError(), 'unavailable')]:
            with mock.patch.object(worker, 'identity', side_effect=exc):
                self.assertEqual(worker.observe(binding), expected)
        with mock.patch.object(worker, 'identity', return_value='b' * 64):
            self.assertEqual(worker.observe(binding), 'identity_changed')
        self.assertEqual(worker.observe(None), 'untracked')

    def test_binding_scope_and_retry(self):
        self.record()
        with sqlite3.connect(self.db) as conn, mock.patch.object(worker, 'parent_identity',
                return_value=(os.getppid(), 'a' * 64)):
            self.assertTrue(worker.bind(conn, 'one', 'open', lambda: 'now'))
            self.assertFalse(worker.bind(conn, 'one', 'open', lambda: 'later'))
            with self.assertRaises(ValueError):
                worker.bind(conn, 'wrong', 'open', lambda: 'now')
            self.assertEqual(worker.lookup(conn, 'open')[2], 'now')
            with mock.patch.object(worker, 'parent_identity', return_value=(os.getppid(), 'b' * 64)):
                with self.assertRaisesRegex(ValueError, 'already bound'):
                    worker.bind(conn, 'one', 'open', lambda: 'now')
            self.assertFalse(self.record()['created'])
            self.record('newer')
            self.assertEqual(self.report()['unresolved'][0]['worker'], 'untracked')
            self.assertEqual(self.report()['prior_workers'][0]['event_id'], 'open')
            with self.assertRaisesRegex(ValueError, 'latest'):
                worker.bind(conn, 'one', 'open', lambda: 'now')
            self.record('done', 'a', 'completed', outcome='verified')
            for event in ['newer', 'done']:
                with self.assertRaisesRegex(ValueError, 'latest'):
                    worker.bind(conn, 'one', event, lambda: 'now')
            self.assertEqual(self.report()['action'], 'review')
            self.assertEqual(self.report()['prior_workers'], [])

    def test_worker_disappears_between_clients(self):
        try:
            worker.identity(os.getpid())
        except worker.UNAVAILABLE:
            self.skipTest('kernel process identity unavailable')
        self.record()
        history = self.call('history', '--run', 'one')
        program = """import subprocess,sys,time,json
args=sys.argv[1:]+['--json','bind-worker','--run','one','--event','open']
for expected in [True,False]:
    result=json.loads(subprocess.check_output(args,text=True))
    assert result['created']==expected
print('ready',flush=True)
time.sleep(60)
"""
        proc = subprocess.Popen([sys.executable, '-c', program, *self.args],
                                stdout=subprocess.PIPE, env=self.env, text=True)
        try:
            self.assertEqual(proc.stdout.readline().strip(), 'ready')
            r = self.report()
            self.assertEqual(r['action'], 'wait')
            self.assertEqual(r['unresolved'][0]['worker'], 'live')
            self.assertNotIn('pid', r['unresolved'][0])
            self.assertNotIn('token', r['unresolved'][0])
            self.call('bind-worker', '--run', 'one', '--event', 'open', error=True)
        finally:
            proc.kill()
            proc.communicate(timeout=5)
        r = self.report()
        self.assertEqual(r['unresolved'][0]['worker'], 'not_found')
        self.assertEqual(r['unresolved'][0]['outcome'], 'unknown')
        self.assertFalse(r['automatic_retry'])
        self.assertEqual(self.call('history', '--run', 'one'), history)

    def test_failed_binding_and_read_only_recovery(self):
        self.record()
        before = Path(self.db).read_bytes()
        for cmd in ('resume', 'status', 'handoff'):
            self.assertEqual(self.report(cmd)['unresolved'][0]['worker'], 'untracked')
        self.call('bind-worker', '--run', 'other', '--event', 'open', error=True)
        self.assertEqual(Path(self.db).read_bytes(), before)
        with mock.patch.object(worker, 'identity', side_effect=PermissionError()):
            with self.assertRaisesRegex(ValueError, 'cannot verify'):
                worker.parent_identity()

    def test_earlier_worker_visible_across_block_and_restart(self):
        try:
            worker.identity(os.getpid())
        except worker.UNAVAILABLE:
            self.skipTest('kernel process identity unavailable')
        self.record()
        self.call('bind-worker', '--run', 'one', '--event', 'open')
        for state in ['blocked', 'started']:
            self.record('new-' + state, state=state)
            r = self.report()
            self.assertEqual(r['action'], 'inspect')
            self.assertEqual(len(r['prior_workers']), 1)
            self.assertEqual(r['prior_workers'][0]['worker'], 'live')
            self.assertEqual(r['prior_workers'][0]['event_id'], 'open')
            if state == 'started':
                self.assertEqual(r['unresolved'][0]['worker'], 'untracked')
        self.start('two')
        self.call('record', data=dict(run_id='two', event_id='two', step_id='a',
                                      state='started', actor='worker'))
        self.assertEqual(self.call('resume', '--run', 'two')['handoff']['prior_workers'], [])

    def test_linux_stat_parsing_and_boot_change(self):
        stat = b'82 (name ) space) S ' + b'0 ' * 18 + b'12345 0'
        with mock.patch.object(sys, 'platform', 'linux'), mock.patch.object(
                Path, 'read_text', return_value='0' * 32) as boot, mock.patch.object(
                os, 'readlink', side_effect=lambda name: str(os.getpid()) if name == '/proc/self' else 'pid:[7]'), mock.patch(
                'builtins.open', mock.mock_open(read_data=stat)), mock.patch.object(
                os, 'fstat', return_value=mock.Mock(st_uid=os.geteuid())):
            self.assertEqual(worker._linux(82)[-1], 12345)
            token = worker.identity(82)
            boot.return_value = '1' * 32
            self.assertEqual(worker.observe((82, token, 'time')), 'identity_changed')
