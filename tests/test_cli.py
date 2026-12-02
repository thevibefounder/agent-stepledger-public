import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor

SOURCE = str(Path(__file__).resolve().parents[1])


class CLI(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.project = self.base / 'project'
        self.project.mkdir()
        self.env = dict(os.environ, STEPLEDGER_HOME=str(self.base / 'data'), PYTHONPATH=SOURCE)
        self.cli('init')
        self.cli('start', {'run_id': 'run', 'goal': 'Review', 'owner': 'relay', 'definition_of_done': 'Reviewed'})

    def cli(self, command, obj=None, project=None, run='run', ok=True):
        cmd = [sys.executable, '-m', 'stepledger', '--project', str(project or self.project), '--json', command]
        if command in ('history', 'status', 'resume'):
            cmd += ['--run', run]
        result = subprocess.run(cmd, input=json.dumps(obj) if obj is not None else None, text=True, capture_output=True, env=self.env, cwd=self.base)
        self.assertEqual(result.returncode == 0, ok, result.stderr)
        return json.loads(result.stdout if ok else result.stderr)

    def event(self, event_id, step='one', state='completed', **kwargs):
        return dict(event_id=event_id, run_id='run', step_id=step, actor='worker', state=state, outcome='done', **kwargs)

    def test_recovery_retry_and_stale_evidence(self):
        (self.project / 'checked.txt').write_text('first')
        event = self.event('one', evidence=[dict(kind='receipt', description='checked file', path='checked.txt')])
        self.assertTrue(self.cli('record', event)['created'])
        self.assertFalse(self.cli('record', event)['created'])
        self.cli('record', self.event('two', step='two', state='started'))
        resume = self.cli('resume')
        self.assertEqual([x['state'] for x in resume['steps']], ['completed', 'started'])
        self.assertFalse(resume['steps'][0]['evidence'][0]['stale'])
        (self.project / 'checked.txt').write_text('changed')
        self.assertTrue(self.cli('resume')['steps'][0]['evidence'][0]['stale'])
        self.assertEqual(len(self.cli('history')['events']), 2)
        self.cli('record', dict(event, outcome='different'), ok=False)

    def test_concurrent_writes_and_project_separation(self):
        def write(i):
            return self.cli('record', self.event('event-%d' % i, step='step-%d' % i))
        with ThreadPoolExecutor(max_workers=8) as pool:
            self.assertTrue(all(x['created'] for x in pool.map(write, range(20))))
        self.assertEqual(len(self.cli('history')['events']), 20)
        other = self.base / 'other'
        other.mkdir()
        self.cli('init', project=other)
        self.cli('history', project=other, ok=False)
        self.cli('start', {'run_id': 'run', 'goal': 'other', 'owner': 'relay', 'definition_of_done': 'done'}, project=other)
        self.assertEqual(self.cli('history', project=other)['events'], [])

    def test_invalid_input_and_dedup_race(self):
        self.cli('record', self.event('bad', evidence=[dict(kind='receipt', description='outside', path='../secret')]), ok=False)
        self.cli('record', dict(self.event('bad'), state='completed', outcome=''), ok=False)
        event = self.event('same')
        with ThreadPoolExecutor(max_workers=8) as pool:
            created = list(pool.map(lambda _: self.cli('record', event)['created'], range(8)))
        self.assertEqual(sum(created), 1)
        self.assertEqual(len(self.cli('history')['events']), 1)

    def test_errors_utf8_and_terminal_transitions(self):
        missing = subprocess.run([sys.executable, '-m', 'stepledger', '--project', str(self.project), '--json', 'resume'], capture_output=True, env=self.env, cwd=self.base)
        self.assertEqual(missing.returncode, 2)
        self.assertIn('error', json.loads(missing.stderr))
        invalid = subprocess.run([sys.executable, '-m', 'stepledger', '--project', str(self.project), '--json', 'record'], input=b'\xff', capture_output=True, env=self.env, cwd=self.base)
        self.assertEqual(invalid.returncode, 2)
        self.assertIn('error', json.loads(invalid.stderr))
        event = self.event('unicode-✓')
        event['outcome'] = 'สำเร็จ'
        env = dict(self.env, PYTHONIOENCODING='ascii')
        command = [sys.executable, '-m', 'stepledger', '--project', str(self.project), '--json', 'record']
        result = subprocess.run(command, input=json.dumps(event, ensure_ascii=False).encode(), capture_output=True, env=env, cwd=self.base)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)['event_id'], 'unicode-✓')
        self.cli('record', self.event('late', state='started'), ok=False)
        self.cli('record', self.event('late-block', state='blocked'), ok=False)
        self.assertEqual(self.cli('resume')['steps'][0]['state'], 'completed')

    def test_retry_survives_deleted_evidence_and_corrupt_payload_is_json_error(self):
        import sqlite3
        (self.project / 'evidence').write_text('receipt')
        event = self.event('receipt', evidence=[dict(kind='receipt', description='receipt', path='evidence')])
        self.cli('record', event)
        (self.project / 'evidence').unlink()
        self.assertFalse(self.cli('record', event)['created'])
        db = self.cli('init')['database']
        with sqlite3.connect(db) as conn:
            conn.execute("UPDATE events SET payload='{}' WHERE event_id='receipt'")
        result = self.cli('history', ok=False)
        self.assertIn('error', result)

    def test_filesystem_guards_and_project_alias(self):
        home = dict(self.env, STEPLEDGER_HOME='relative')
        cmd = [sys.executable, '-m', 'stepledger', '--project', str(self.project), '--json', 'init']
        bad = subprocess.run(cmd, capture_output=True, env=home, cwd=self.base)
        self.assertEqual(bad.returncode, 2)
        self.assertIn('absolute', json.loads(bad.stderr)['error'])
        outside = self.base / 'outside'
        outside.write_text('outside')
        (self.project / 'link').symlink_to(outside)
        self.cli('record', self.event('link', evidence=[dict(kind='artifact', description='link', path='link')]), ok=False)
        os.mkfifo(self.project / 'fifo')
        self.cli('record', self.event('fifo', evidence=[dict(kind='artifact', description='fifo', path='fifo')]), ok=False)
        alias = self.project.with_name(self.project.name.upper())
        if alias.exists():
            self.assertEqual(self.cli('init', project=alias)['database'], self.cli('init')['database'])
        else:
            alias.mkdir()
            self.assertNotEqual(self.cli('init', project=alias)['database'], self.cli('init')['database'])

    def test_duplicate_json_and_closed_stdout_retry(self):
        cmd = [sys.executable, '-m', 'stepledger', '--project', str(self.project), '--json', 'record']
        duplicate = subprocess.run(cmd, input=b'{"event_id":"a","event_id":"b"}', capture_output=True, env=self.env, cwd=self.base)
        self.assertEqual(duplicate.returncode, 2)
        self.assertIn('duplicate', json.loads(duplicate.stderr)['error'])
        event = self.event('pipe')
        proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=self.env, cwd=self.base)
        proc.stdout.close()
        _, err = proc.communicate(json.dumps(event).encode())
        self.assertEqual(proc.returncode, 75, err)
        self.assertFalse(self.cli('record', event)['created'])

    def test_wrapper_ignores_conflicting_working_directory_package(self):
        bad = self.base / 'stepledger'
        bad.mkdir()
        (bad / '__init__.py').write_text('raise RuntimeError("wrong package imported")')
        wrapper = str(Path(SOURCE) / 'bin' / 'stepledger')
        result = subprocess.run([wrapper, '--project', str(self.project), '--json', 'resume', '--run', 'run'], cwd=self.base, env=self.env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)['run_id'], 'run')

    def test_symlinked_wrapper_uses_real_checkout(self):
        link_dir = self.base / 'hostile'
        (link_dir / 'bin').mkdir(parents=True)
        (link_dir / 'stepledger').mkdir()
        (link_dir / 'stepledger' / '__init__.py').write_text('raise RuntimeError("hijacked")')
        link = link_dir / 'bin' / 'stepledger'
        link.symlink_to(Path(SOURCE) / 'bin' / 'stepledger')
        result = subprocess.run([str(link), '--project', str(self.project), '--json', 'resume', '--run', 'run'], cwd=self.base, env=self.env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)['run_id'], 'run')

    def test_private_storage_and_error_categories(self):
        db = Path(self.cli('init')['database'])
        db.unlink()
        target = self.base / 'target'
        target.write_text('untouched')
        db.symlink_to(target)
        result = self.cli('history', ok=False)
        self.assertEqual(result['error_code'], 'storage_error')
        self.assertEqual(target.read_text(), 'untouched')
        db.unlink()
        db.parent.chmod(0o755)
        result = self.cli('init', ok=False)
        self.assertEqual(result['error_code'], 'invalid_input')
        db.parent.chmod(0o700)
        cmd = [sys.executable, '-m', 'stepledger', '--project', str(self.project), '--json', 'start']
        huge = subprocess.run(cmd, input=b' ' * (1024 * 1024 + 1), capture_output=True, env=self.env, cwd=self.base)
        self.assertEqual(huge.returncode, 2)
        self.assertEqual(json.loads(huge.stderr)['error_code'], 'invalid_input')

    def make_version_one(self, malformed=False):
        import sqlite3
        self.cli('record', self.event('old'))
        db = self.cli('init')['database']
        with sqlite3.connect(db) as conn:
            conn.execute('DROP INDEX events_run_step_seq')
            conn.execute('DROP INDEX events_run_seq')
            conn.execute('ALTER TABLE events RENAME TO events_v2')
            conn.execute('CREATE TABLE events (seq INTEGER PRIMARY KEY AUTOINCREMENT, event_id TEXT NOT NULL UNIQUE, run_id TEXT NOT NULL REFERENCES runs(run_id), payload TEXT NOT NULL, created_at TEXT NOT NULL)')
            conn.execute('INSERT INTO events SELECT seq,event_id,run_id,payload,created_at FROM events_v2')
            conn.execute('DROP TABLE events_v2')
            conn.execute("UPDATE meta SET value='1' WHERE key='schema_version'")
            if malformed:
                conn.execute("UPDATE events SET payload='{}'")
        return db

    def test_schema_migration_preserves_history_and_retries(self):
        import sqlite3
        db = self.make_version_one()
        self.assertIn('migrate', self.cli('resume', ok=False)['error'])
        self.assertTrue(self.cli('migrate')['migrated'])
        self.assertFalse(self.cli('migrate')['migrated'])
        self.assertEqual(self.cli('resume')['steps'][0]['event_id'], 'old')
        self.assertFalse(self.cli('record', self.event('old'))['created'])
        self.cli('record', self.event('new', step='two'))
        self.assertEqual(len(self.cli('history')['events']), 2)
        with sqlite3.connect(db) as conn:
            self.assertEqual(conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0], '2')
            plan = conn.execute('EXPLAIN QUERY PLAN SELECT payload FROM events WHERE run_id=? AND step_id=? ORDER BY seq DESC LIMIT 1', ('run', 'one')).fetchall()
            self.assertTrue(any('events_run_step_seq' in row[-1] for row in plan))

    def test_failed_migration_rolls_back_schema(self):
        import sqlite3
        db = self.make_version_one(malformed=True)
        self.assertIn('malformed event', self.cli('migrate', ok=False)['error'])
        with sqlite3.connect(db) as conn:
            self.assertEqual(conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0], '1')
            self.assertNotIn('step_id', [row[1] for row in conn.execute('PRAGMA table_info(events)')])

    def test_killed_writer_recovers_previous_committed_events(self):
        db = self.cli('init')['database']
        self.cli('record', self.event('before'))
        program = """import sqlite3,sys,time
conn=sqlite3.connect(sys.argv[1]); conn.execute('BEGIN IMMEDIATE')
conn.execute('INSERT INTO events(event_id,run_id,step_id,payload,created_at) VALUES (?,?,?,?,?)', ('aborted','run','pending','{}','now'))
print('ready',flush=True); time.sleep(60)
"""
        proc = subprocess.Popen([sys.executable, '-c', program, db], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            self.assertEqual(proc.stdout.readline().strip(), 'ready')
        finally:
            proc.kill()
            proc.communicate(timeout=5)
        self.assertEqual([e['event_id'] for e in self.cli('history')['events']], ['before'])
        self.cli('record', self.event('after', step='next'))
        self.assertEqual(len(self.cli('history')['events']), 2)

    def test_dead_worker_leaves_unknown_step_without_redispatch(self):
        wrapper = str(Path(SOURCE) / 'bin' / 'stepledger')
        program = """import json,subprocess,sys,time
exe,project,marker=sys.argv[1:]
event={'event_id':'worker-start','run_id':'run','step_id':'review','actor':'worker','state':'started'}
subprocess.run([exe,'--project',project,'--json','record'],input=json.dumps(event),text=True,capture_output=True,check=True)
open(marker,'a').write('dispatch\\n')
print('ready',flush=True)
time.sleep(60)
"""
        marker = self.base / 'dispatches'
        proc = subprocess.Popen([sys.executable, '-c', program, wrapper, str(self.project), str(marker)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=self.env, text=True)
        try:
            self.assertEqual(proc.stdout.readline().strip(), 'ready')
        finally:
            proc.kill()
            proc.communicate(timeout=5)
        with ThreadPoolExecutor(max_workers=2) as pool:
            views = list(pool.map(lambda _: self.cli('resume'), range(2)))
        for view in views:
            self.assertEqual(view['steps'][0]['state'], 'started')
            self.assertIn('unknown outcome', view['note'])
        self.assertEqual(marker.read_text().splitlines(), ['dispatch'])
        self.assertEqual(len(self.cli('history')['events']), 1)


if __name__ == '__main__':
    unittest.main()
