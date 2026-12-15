from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

CLI = Path(__file__).resolve().parents[1] / 'bin' / 'stepledger'


class Maintenance(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.home = self.base / 'data'
        self.root = self.base / 'source'
        self.root.mkdir(mode=0o700)
        self.file = self.base / 'saved.sqlite3'
        self.db = Path(self.call('init')['database'])
        self.start('job')

    def call(self, *args, project=None, home=None, data=None, error=False):
        p = subprocess.run([sys.executable, '-m', 'stepledger', '--json',
                            '--project', project or self.root, *args],
                           env=dict(os.environ, STEPLEDGER_HOME=str(home or self.home),
                                    PYTHONPATH=str(CLI.parents[1])),
                           cwd=self.base, capture_output=True, text=True,
                           input=json.dumps(data), timeout=12)
        if error:
            self.assertIn(p.returncode, (2, 3), p.stdout + p.stderr)
            return json.loads(p.stderr)['error']
        self.assertEqual(p.returncode, 0, p.stderr)
        return json.loads(p.stdout)

    def start(self, run, **kwargs):
        return self.call('start', data=dict(run_id=run, goal='Goal', owner='owner',
                                            definition_of_done='Done'), **kwargs)

    def record(self, event, state='completed', run='job', step='a', **kwargs):
        return self.call('record', data=dict(run_id=run, event_id=event, step_id=step,
                                             state=state, actor='worker', outcome='work'), **kwargs)

    def history(self, **kwargs):
        return self.call('history', '--run', 'job', **kwargs)['events']

    def backup(self):
        b = self.call('backup', '--to', self.file)['backup']
        self.assertEqual(b['sha256'], hashlib.sha256(self.file.read_bytes()).hexdigest())
        self.assertEqual(self.file.stat().st_mode & 0o777, 0o600)
        return ['--from', self.file, '--sha256', b['sha256']]

    def test_live_wal_backup_verify_and_restore(self):
        self.record('original', 'started')
        with sqlite3.connect(self.db) as conn:
            self.assertEqual(conn.execute('PRAGMA journal_mode=WAL').fetchone()[0], 'wal')
            self.record('later')
            conn.execute('BEGIN IMMEDIATE')
            conn.execute('DELETE FROM events')
            args = self.backup()
            conn.rollback()
        self.assertEqual(self.call('verify', *args)['events'], 2)
        self.call('restore', *args, error=True)
        home = self.base / 'clean'
        self.assertTrue(self.call('restore', *args, home=home)['restored'])
        self.assertEqual(self.history(), self.history(home=home))
        self.assertFalse(self.record('later', home=home)['created'])
        self.record('next', home=home)
        self.assertEqual(self.history(home=home)[-1]['sequence'], 3)

    def test_backup_collision_permissions_and_corruption(self):
        args = self.backup()
        self.call('backup', '--to', self.file, error=True)
        self.call('backup', '--to', self.root / 'leak', error=True)
        self.call('backup', '--to', self.home / 'leak', error=True)
        self.call('backup', '--to', 'local', error=True)
        self.call('backup', '--to', self.base / 'other.sqlite3-wal', error=True)
        for protected in (self.home, self.root):
            inside = protected / 'nested'
            inside.mkdir(mode=0o700)
            alias = protected.with_name(protected.name.upper())
            if not alias.is_dir():
                alias.symlink_to(protected, target_is_directory=True)
            self.call('backup', '--to', alias / 'nested' / 'leak', error=True)
            self.assertFalse((inside / 'leak').exists())
        link = self.base / 'link'
        link.symlink_to(self.file)
        self.call('backup', '--to', link, error=True)
        self.call('restore', '--from', link, '--sha256', args[-1], error=True)
        self.file.chmod(0o644)
        self.call('verify', *args, error=True)
        self.file.chmod(0o600)
        self.assertTrue(self.call('verify', *args)['verified'])
        other = self.base / 'other'
        other.mkdir()
        self.assertIn('identity', self.call('restore', *args, project=other, error=True))
        self.file.write_bytes(b'broken')
        target = self.base / 'newhome'
        self.assertIn('SHA-256', self.call('restore', *args, home=target, error=True))
        args[-1] = hashlib.sha256(b'broken').hexdigest()
        self.call('restore', *args, home=target, error=True)
        self.assertFalse(list(target.rglob('ledger.sqlite3')))

    def test_relocation_preserves_history_retries_and_relative_evidence(self):
        self.record('start', 'started')
        (self.root / 'result').write_text('original')
        self.call('record', data=dict(run_id='job', event_id='finish', step_id='a', actor='worker',
                  state='completed', outcome='ok', evidence=[
                      dict(kind='artifact', description='proof', path='result')]))
        history = self.history()
        old = self.root
        new = self.base / 'moved'
        args = ['relocate', '--from', old]
        old.rename(new)
        self.root = new
        self.call(*args, '--app', error=True)
        self.assertFalse(self.call(*args)['relocated'])
        self.call('history', '--run', 'job', error=True)
        self.assertTrue(self.call(*args, '--apply')['relocated'])
        self.assertTrue(self.db.exists())
        self.assertEqual(self.history(), history)
        self.assertFalse(self.record('start', 'started')['created'])
        self.assertFalse(self.call('resume', '--run', 'job')['last_event']['evidence'][0]['stale'])
        (new / 'result').write_text('changed')
        self.assertTrue(self.call('resume', '--run', 'job')['handoff']['recheck'])
        self.call(*args, '--apply', error=True)
        self.assertEqual(self.history(), history)
        self.root = self.base / 'third'
        new.rename(self.root)
        self.call('relocate', '--from', new, '--apply')
        self.assertEqual(self.history(), history)

    def test_relocation_refuses_existing_source_and_destination(self):
        new = self.base / 'other'
        new.mkdir()
        self.call('relocate', '--from', self.root, '--apply', project=new, error=True)
        self.call('init', project=new)
        self.root.rename(self.base / 'renamed')
        self.call('relocate', '--from', self.root, '--apply', project=new, error=True)
        self.assertTrue(self.start('job', project=new)['created'])

    def test_concurrent_restore_has_one_winner(self):
        self.record('one')
        args = self.backup()
        target = self.base / 'restored'
        def restore(_):
            return subprocess.run([CLI, '--project', self.root, '--json', 'restore', *args],
                                  env=dict(os.environ, STEPLEDGER_HOME=str(target)),
                                  capture_output=True, timeout=15).returncode
        with ThreadPoolExecutor(2) as pool:
            self.assertEqual(sorted(pool.map(restore, range(2))), [0, 2])
        self.assertEqual(self.history(home=target), self.history())

    def cutoff(self):
        return ['prune', '--before', datetime.now(timezone.utc).isoformat()]

    def test_retention_is_explicit_whole_run_and_keeps_id_reservations(self):
        self.record('first', 'started')
        self.record('done')
        for name in ['open', 'held', 'cancel', 'empty', 'recent']:
            self.start(name)
        self.record('pending', 'started', run='open')
        self.record('other', run='open', step='b')
        self.record('hold', 'blocked', run='held')
        self.record('cancelled', 'cancelled', run='cancel')
        before = self.cutoff()
        self.record('new', run='recent')
        preview = self.call(*before)
        self.assertEqual(preview['run_ids'], ['cancel', 'job'])
        self.assertEqual(preview['events'], 3)
        self.assertFalse(preview['applied'])
        self.assertEqual(len(self.history()), 2)
        token = preview['plan_sha256']
        self.call(*before, '--apply', token, error=True)
        self.call(*before, '--backup', self.file, error=True)
        self.call(*before, '--apply', token, '--backup', self.root / 'bad', error=True)
        self.assertEqual(len(self.history()), 2)
        reply = self.call(*before, '--apply', token, '--backup', self.file)
        self.assertTrue(reply['applied'])
        self.assertEqual(self.call(*before)['run_ids'], [])
        empty = self.call(*before)['plan_sha256']
        skip = self.base / 'empty-plan'
        self.assertFalse(self.call(*before, '--apply', empty, '--backup', skip)['applied'])
        self.assertFalse(skip.exists())
        retry = dict(run_id='job', event_id='done', step_id='a', state='completed',
                     actor='worker', outcome='work', evidence=[
                         dict(kind='artifact', description='file', path='absent')])
        self.assertIn('retired', self.call('record', data=retry, error=True))
        self.assertIn('retired', self.start('job', error=True))
        self.assertIn('retired', self.record('done', run='empty', error=True))
        self.call('history', '--run', 'job', error=True)
        for name in ['open', 'held', 'empty', 'recent']:
            self.call('resume', '--run', name)
        self.record('new-id', run='empty')
        recovered = self.base / 'before'
        self.call('restore', '--from', self.file, '--sha256', reply['backup']['sha256'], home=recovered)
        self.assertEqual(len(self.history(home=recovered)), 2)
        self.assertEqual(self.call('history', '--run', 'empty')['events'][0]['sequence'], 8)

    def test_changed_plan_and_future_cutoff_refused(self):
        self.record('done')
        self.call('prune', '--before', '2099-01-01T00:00:00Z', error=True)
        self.call('prune', '--before', '2020-01-01', error=True)
        before = self.cutoff()
        token = self.call(*before)['plan_sha256']
        self.record('pending', 'started', step='b')
        self.call(*before, '--apply', token, '--backup', self.file, error=True)
        self.assertFalse(self.file.exists())
        self.assertEqual(len(self.history()), 2)

    def test_failed_snapshot_flush_preserves_all_runs(self):
        self.record('done')
        args = self.cutoff()
        token = self.call(*args)['plan_sha256']
        # Fail the last flush during publication, after the link succeeds.
        fault = ('import fcntl; fcntl.fcntl = fail' if sys.platform == 'darwin'
                 else 'import stepledger.maintenance as m; m.sync_directory = fail')
        script = """import runpy
def fail(*args):
    raise OSError("snapshot flush failed")
""" + fault + """
runpy.run_module('stepledger', run_name='__main__')
"""
        res = subprocess.run([sys.executable, '-c', script, '--project', self.root, '--json',
                              *args, '--apply', token, '--backup', self.file],
                             env=dict(os.environ, STEPLEDGER_HOME=str(self.home),
                                      PYTHONPATH=str(CLI.parents[1])),
                             cwd=self.base, capture_output=True, text=True, timeout=12)
        self.assertEqual(res.returncode, 3, res.stderr)
        self.assertIn('snapshot flush failed', json.loads(res.stderr)['error'])
        self.assertTrue(self.file.exists())
        self.assertEqual(self.call(*args)['plan_sha256'], token)
        self.assertEqual(self.history()[0]['event_id'], 'done')

    def test_retention_rolls_back_on_delete_failure(self):
        self.record('done')
        before = self.cutoff()
        token = self.call(*before)['plan_sha256']
        with sqlite3.connect(self.db) as conn:
            conn.execute("""CREATE TRIGGER fail BEFORE DELETE ON runs
                            BEGIN SELECT RAISE(ABORT, 'failure'); END""")
        self.call(*before, '--apply', token, '--backup', self.file, error=True)
        self.assertEqual(self.history()[0]['event_id'], 'done')
        self.assertFalse(self.record('done')['created'])
        self.assertEqual(self.call(*before)['plan_sha256'], token)

    def test_binding_survives_move_and_backup_retention_reclaims_it(self):
        self.record('open', 'started')
        # A historical binding may belong to an unavailable OS or a past boot.
        with sqlite3.connect(self.db) as conn:
            conn.execute('''CREATE TABLE worker_bindings (event_id TEXT PRIMARY KEY REFERENCES
                events(event_id), pid INTEGER NOT NULL, token TEXT NOT NULL, bound_at TEXT NOT NULL)''')
            conn.execute("INSERT INTO worker_bindings VALUES ('open',1,?,'original')", ('a'*64,))
        prev = self.root
        self.root = self.base / 'second'
        prev.rename(self.root)
        reply = self.call('relocate', '--from', prev, '--apply')
        current = self.call('handoff', '--run', 'job')['handoff']['unresolved'][0]
        self.assertEqual(current['bound_at'], 'original')
        self.assertEqual(current['outcome'], 'unknown')
        self.assertEqual(self.call(*self.cutoff())['run_ids'], [])
        self.record('closed')
        args = self.cutoff()
        token = self.call(*args)['plan_sha256']
        self.call(*args, '--apply', token, '--backup', self.file)
        with sqlite3.connect(reply['database']) as conn:
            self.assertEqual(conn.execute('SELECT count(*) FROM worker_bindings').fetchone()[0], 0)
            # Older clients bypass the Python ID check but cannot resurrect pruned runs.
            with self.assertRaisesRegex(sqlite3.IntegrityError, 'retired run'):
                conn.execute("INSERT INTO runs VALUES ('job','g','o','d','t')")
        with sqlite3.connect(self.file) as conn:
            self.assertEqual(conn.execute('SELECT bound_at FROM worker_bindings').fetchall(), [('original',)])

    def test_backup_failure_and_plan_replay_never_prune_twice(self):
        self.record('done')
        args = self.cutoff()
        token = self.call(*args)['plan_sha256']
        self.file.write_text('do not overwrite')
        self.call(*args, '--apply', token, '--backup', self.file, error=True)
        self.assertEqual(self.file.read_text(), 'do not overwrite')
        self.assertEqual(len(self.history()), 1)
        snapshot = self.base / 'good'
        self.call(*args, '--apply', token, '--backup', snapshot)
        self.call(*args, '--apply', token, '--backup', self.base / 'bad', error=True)
        self.assertFalse((self.base / 'bad').exists())
        self.start('new')
        self.record('new-event', run='new')
        newer = self.call('history', '--run', 'new')['events']
        self.assertEqual(newer[0]['sequence'], 2)
