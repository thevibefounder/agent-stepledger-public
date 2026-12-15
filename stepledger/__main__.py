import argparse
import errno
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import stat
import subprocess
import sys
import unicodedata
from datetime import datetime, timezone

from . import handoff, worker

VERSION = 1  # JSON contract
DB_VERSION = 2
STATES = ('started', 'completed', 'blocked', 'cancelled')


class ArgumentParser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError(message)


def now():
    return datetime.now(timezone.utc).isoformat()


def text(value, name, required=True):
    if value is None and not required:
        return None
    if not isinstance(value, str) or not value.strip() or len(value) > 10000:
        raise ValueError('%s must be a nonempty string of at most 10000 characters' % name)
    return value


def root_for(project):
    configured = os.environ.get('STEPLEDGER_HOME')
    if configured is not None and (not configured or not Path(configured).expanduser().is_absolute()):
        raise ValueError('STEPLEDGER_HOME must be a nonempty absolute path')
    base = Path(configured).expanduser() if configured is not None else Path.home() / '.local' / 'share' / 'stepledger'
    return base /  hashlib.sha256(str(project).encode()).hexdigest()


def secure_directory(path, create=False):
    if create:
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        info = path.lstat()
    except FileNotFoundError:
        raise ValueError('project is not initialized; run init first')
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise ValueError('ledger directory must be a private, user-owned directory: %s' % path)


def connect(project, create=False, allow_old=False):
    os.umask(0o077)
    folder = root_for(project)
    db = folder / 'ledger.sqlite3'
    secure_directory(folder.parent, create=create)
    secure_directory(folder, create=create)
    flags = os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
    if create:
        flags |= os.O_CREAT
    try:
        fd = os.open(str(db), flags, 0o600)
    except FileNotFoundError:
        raise ValueError('project is not initialized; run init first')
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise ValueError('ledger database must be a private, user-owned regular file')
    finally:
        os.close(fd)
    conn = sqlite3.connect(str(db), timeout=30)
    conn.execute('PRAGMA busy_timeout=30000')
    conn.execute('PRAGMA synchronous=FULL')
    if sys.platform == 'darwin':
        conn.execute('PRAGMA fullfsync=ON')
    if create:
        conn.executescript('''CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS runs (run_id TEXT PRIMARY KEY, goal TEXT NOT NULL, owner TEXT NOT NULL, done TEXT NOT NULL, created_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS events (seq INTEGER PRIMARY KEY AUTOINCREMENT, event_id TEXT NOT NULL UNIQUE, run_id TEXT NOT NULL REFERENCES runs(run_id), step_id TEXT NOT NULL, payload TEXT NOT NULL, created_at TEXT NOT NULL);
        ''')
        conn.execute('INSERT OR IGNORE INTO meta VALUES (?, ?)', ('project', str(project)))
        conn.execute('INSERT OR IGNORE INTO meta VALUES (?, ?)', ('schema_version', str(DB_VERSION)))
        conn.commit()
    conn.execute('PRAGMA foreign_keys=ON')
    meta = dict(conn.execute('SELECT key, value FROM meta'))
    if meta.get('project') != str(project):
        raise ValueError('project identity does not match')
    schema = meta.get('schema_version')
    if schema != str(DB_VERSION) and not (allow_old and schema == '1'):
        raise ValueError('unsupported database schema; run migrate for version 1')
    if create and schema == str(DB_VERSION):
        conn.execute('CREATE INDEX IF NOT EXISTS events_run_step_seq ON events(run_id, step_id, seq DESC)')
        conn.execute('CREATE INDEX IF NOT EXISTS events_run_seq ON events(run_id, seq DESC)')
        conn.commit()
    return conn


def migrate(conn):
    with conn:
        conn.execute('BEGIN IMMEDIATE')
        schema = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0]
        if schema == str(DB_VERSION):
            return False
        if schema != '1':
            raise ValueError('unsupported database schema')
        conn.execute('ALTER TABLE events ADD COLUMN step_id TEXT')
        for seq, payload in conn.execute('SELECT seq, payload FROM events'):
            try:
                step_id = text(json.loads(payload)['input']['step_id'], 'step_id')
            except (KeyError, TypeError, ValueError) as exc:
                raise ValueError('cannot migrate malformed event sequence %s: %s' % (seq, exc))
            conn.execute('UPDATE events SET step_id=? WHERE seq=?', (step_id, seq))
        conn.execute('CREATE INDEX events_run_step_seq ON events(run_id, step_id, seq DESC)')
        conn.execute('CREATE INDEX events_run_seq ON events(run_id, seq DESC)')
        conn.execute("UPDATE meta SET value=? WHERE key='schema_version'", (str(DB_VERSION),))
    return True


def git_revision(project):
    try:
        p = subprocess.run(['git', '-C', str(project), 'rev-parse', 'HEAD'], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=5, env={k: v for k, v in os.environ.items() if not k.startswith('GIT_')})
        return p.stdout.strip() if p.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired):
        return None


def fingerprint(project, name):
    path = (project / name).resolve()
    if not path.is_relative_to(project):
        raise ValueError('evidence path must resolve inside the project')
    flags = os.O_RDONLY | getattr(os, 'O_NONBLOCK', 0) | getattr(os, 'O_NOFOLLOW', 0)
    fd = os.open(str(path), flags)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise ValueError('evidence path is not a regular file: %s' % name)
    h = hashlib.sha256()
    with os.fdopen(fd, 'rb') as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b''):
            h.update(chunk)
    return h.hexdigest()


def unique_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('duplicate JSON field: ' + key)
        result[key] = value
    return result


def input_json():
    try:
        data = sys.stdin.buffer.read(1024 * 1024 + 1)
        if len(data) > 1024 * 1024:
            raise ValueError('input exceeds the 1 MiB limit')
        obj = json.loads(data.decode('utf-8'), object_pairs_hook=unique_keys)
    except (ValueError, OSError) as e:
        raise ValueError('invalid JSON input: %s' % e)
    if not isinstance(obj, dict):
        raise ValueError('input must be a JSON object')
    return obj


def allowed(obj, fields):
    extra = set(obj) - set(fields)
    if extra:
        raise ValueError('unknown fields: ' + ', '.join(sorted(extra)))


def canonical_project(value):
    resolved = Path(value).expanduser().resolve()
    current = Path(resolved.anchor)
    for part in resolved.parts[1:]:
        candidate = current / part
        try:
            entries = os.listdir(current)
            if part not in entries:
                for entry in entries:
                    if unicodedata.normalize('NFD', entry).casefold() == unicodedata.normalize('NFD', part).casefold() and os.path.samefile(current / entry, candidate):
                        candidate = current / entry
                        break
        except OSError:
            pass
        current = candidate
    return current


def main():
    parser = ArgumentParser(prog='stepledger')
    parser.add_argument('--project', default='.', help='project directory (default: current directory)')
    parser.add_argument('--json', action='store_true', help='machine-readable output')
    sub = parser.add_subparsers(dest='command', required=True)
    sub.add_parser('init')
    sub.add_parser('migrate', help='upgrade an existing database schema')
    sub.add_parser('start', help='read run details as JSON from stdin')
    sub.add_parser('record', help='read an event as JSON from stdin')
    bind = sub.add_parser('bind-worker', help='identify the calling worker for a started event')
    bind.add_argument('--run', required=True)
    bind.add_argument('--event', required=True)
    for name in ('status', 'resume', 'history', 'handoff'):
        p = sub.add_parser(name)
        p.add_argument('--run', required=True)
    args = parser.parse_args()
    project = canonical_project(args.project)
    if not project.is_dir():
        raise ValueError('project must be an existing directory')
    conn = connect(project, args.command == 'init', args.command == 'migrate')
    result = {'schema_version': VERSION, 'project': str(project)}
    if args.command == 'init':
        result['database'] = str(root_for(project) / 'ledger.sqlite3')
    elif args.command == 'migrate':
        result.update(database_version=DB_VERSION, migrated=migrate(conn))
    elif args.command == 'start':
        obj = input_json()
        allowed(obj, ('run_id', 'goal', 'owner', 'definition_of_done'))
        run_id = text(obj.get('run_id'), 'run_id')
        values = (text(obj.get('goal'), 'goal'), text(obj.get('owner'), 'owner'), text(obj.get('definition_of_done'), 'definition_of_done'))
        with conn:
            conn.execute('BEGIN IMMEDIATE')
            row = conn.execute('SELECT goal, owner, done FROM runs WHERE run_id=?', (run_id,)).fetchone()
            if row is None:
                conn.execute('INSERT INTO runs VALUES (?, ?, ?, ?, ?)', (run_id, *values, now()))
            elif row != values:
                raise ValueError('run_id already exists with different content')
        result.update(run_id=run_id, created=row is None)
    elif args.command == 'bind-worker':
        created = worker.bind(conn, text(args.run, 'run_id'), text(args.event, 'event_id'), now)
        result.update(run_id=args.run, event_id=args.event, created=created)
    elif args.command == 'record':
        obj = input_json()
        allowed(obj, ('event_id', 'run_id', 'step_id', 'actor', 'state', 'outcome', 'next_action', 'evidence', 'revision'))
        for field in ('event_id', 'run_id', 'step_id', 'actor', 'state'):
            text(obj.get(field), field)
        if obj['state'] not in STATES:
            raise ValueError('state must be one of: ' + ', '.join(STATES))
        for field in ('outcome', 'next_action', 'revision'):
            if field in obj:
                text(obj[field], field)
        if obj['state'] == 'completed':
            text(obj.get('outcome'), 'outcome')
        evidence = obj.get('evidence', [])
        if not isinstance(evidence, list) or len(evidence) > 100:
            raise ValueError('evidence must be an array of at most 100 entries')
        normalized = []
        for item in evidence:
            if not isinstance(item, dict):
                raise ValueError('each evidence entry must be an object')
            allowed(item, ('kind', 'description', 'path'))
            kind = text(item.get('kind'), 'evidence.kind')
            if kind not in ('report', 'receipt', 'artifact'):
                raise ValueError('evidence.kind must be report, receipt, or artifact')
            entry = {'kind': kind, 'description': text(item.get('description'), 'evidence.description')}
            if 'path' in item:
                entry['path'] = text(item['path'], 'evidence.path')
            normalized.append(entry)
        obj['evidence'] = normalized
        # Check retries before touching evidence: a successful prior write stays
        # replayable even if its evidence has since moved or changed.
        row = conn.execute('SELECT payload FROM events WHERE event_id=?', (obj['event_id'],)).fetchone()
        saved = None
        if row is None:
            saved = {'input': obj, 'revision': obj.get('revision') or git_revision(project), 'evidence': []}
            for item in normalized:
                entry = dict(item)
                if 'path' in entry:
                    entry['sha256'] = fingerprint(project, entry['path'])
                saved['evidence'].append(entry)
        with conn:
            conn.execute('BEGIN IMMEDIATE')
            row = conn.execute('SELECT payload FROM events WHERE event_id=?', (obj['event_id'],)).fetchone()
            if row is not None:
                old = json.loads(row[0])
                if old['input'] != obj:
                    raise ValueError('event_id already exists with different content')
                result.update(event_id=obj['event_id'], created=False)
            else:
                if conn.execute('SELECT 1 FROM runs WHERE run_id=?', (obj['run_id'],)).fetchone() is None:
                    raise ValueError('unknown run_id')
                if obj['state'] in ('started', 'blocked'):
                    row = conn.execute('SELECT payload FROM events WHERE run_id=? AND step_id=? ORDER BY seq DESC LIMIT 1', (obj['run_id'], obj['step_id'])).fetchone()
                    if row and json.loads(row[0])['input']['state'] in ('completed', 'cancelled'):
                        raise ValueError('cannot reopen a terminal step; use a new step_id for a new attempt')
                conn.execute('INSERT INTO events (event_id, run_id, step_id, payload, created_at) VALUES (?, ?, ?, ?, ?)', (obj['event_id'], obj['run_id'], obj['step_id'], json.dumps(saved, ensure_ascii=True), now()))
                result.update(event_id=obj['event_id'], created=True)
    else:
        conn.execute('BEGIN')
        run = conn.execute('SELECT goal, owner, done, created_at FROM runs WHERE run_id=?', (args.run,)).fetchone()
        if run is None:
            raise ValueError('unknown run_id')
        def decode(row):
            seq, event_id, payload, timestamp = row
            try:
                saved = json.loads(payload)
                event = dict(saved['input'])
                event.update(sequence=seq, recorded_at=timestamp, revision=saved['revision'], evidence=saved['evidence'])
                return event
            except (KeyError, TypeError, ValueError) as exc:
                raise ValueError('malformed stored event sequence %s: %s' % (seq, exc))

        result.update(run_id=args.run, run={'goal': run[0], 'owner': run[1], 'definition_of_done': run[2], 'created_at': run[3]})
        if args.command == 'history':
            rows = conn.execute('SELECT seq, event_id, payload, created_at FROM events WHERE run_id=? ORDER BY seq', (args.run,))
            result['events'] = [decode(row) for row in rows]
            conn.commit()
        else:
            rows = conn.execute("""SELECT seq, event_id, payload, created_at FROM events
                WHERE run_id=? AND seq IN (SELECT MAX(seq) FROM events WHERE run_id=? GROUP BY step_id)
                ORDER BY seq""", (args.run, args.run))
            steps = {event['step_id']: event for event in map(decode, rows)}
            last_row = conn.execute('SELECT seq, event_id, payload, created_at FROM events WHERE run_id=? ORDER BY seq DESC LIMIT 1', (args.run,)).fetchone()
            bindings = {}
            if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='worker_bindings'").fetchone():
                bindings = {e['event_id']: worker.lookup(conn, e['event_id'])
                            for e in steps.values() if e['state'] == 'started'}
            conn.commit()
            last_event = decode(last_row) if last_row else None
            if last_event and last_event['step_id'] in steps:
                last_event = steps[last_event['step_id']]
            current_revision = git_revision(project)
            for event in steps.values():
                for item in event['evidence']:
                    if 'path' in item:
                        try:
                            item['current_sha256'] = fingerprint(project, item['path'])
                            item['stale'] = item['current_sha256'] != item['sha256']
                        except (ValueError, OSError, RuntimeError):
                            item['current_sha256'] = None
                            item['stale'] = True
            result.update(current_revision=current_revision, steps=list(steps.values()), last_event=last_event)
            result['handoff'] = handoff.build(result['steps'], current_revision, bindings, now)
            result['note'] = 'A started step has an unknown outcome; check the worker or receipt before retrying.'
    conn.close()
    if args.command == 'handoff' and not args.json:
        print(handoff.render(result), flush=True)
    elif args.json:
        print(json.dumps(result, ensure_ascii=True), flush=True)
    else:
        print(json.dumps(result, ensure_ascii=True, indent=2), flush=True)


def classify_error(exc):
    if isinstance(exc, sqlite3.OperationalError):
        code = getattr(exc, 'sqlite_errorcode', None)
        if (code is not None and (code & 0xff) in (5, 6)) or str(exc) in ('database is locked', 'database table is locked'):
            return 75, 'storage_busy'
    if isinstance(exc, OSError):
        if exc.errno in (errno.EAGAIN, errno.EBUSY, errno.EINTR):
            return 75, 'storage_busy'
        return 3, 'storage_error'
    if isinstance(exc, sqlite3.Error):
        return 3, 'storage_error'
    if isinstance(exc, ValueError):
        return 2, 'invalid_input'
    return 1, 'internal_error'


def main_cli():
    try:
        main()
    except BrokenPipeError:
        # Avoid a second flush failure during interpreter shutdown.
        sys.stdout = open(os.devnull, 'w')
        # A commit may have happened before output failed. The caller must retry
        # the same ID to determine its result.
        sys.exit(75)
    except Exception as exc:
        exit_code, error_code = classify_error(exc)
        print(json.dumps({'schema_version': VERSION, 'error_code': error_code, 'error': str(exc)}, ensure_ascii=True), file=sys.stderr)
        sys.exit(exit_code)


if __name__ == '__main__':
    main_cli()
