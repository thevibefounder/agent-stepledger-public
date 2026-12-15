"""Explicit local journal maintenance. Never run as part of dispatch or resume."""
from contextlib import closing, contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import stat
import sys
import tempfile
import time

from .storage import DB_VERSION, connect, root_for, secure_directory

COMMANDS = ('backup', 'verify', 'restore', 'relocate', 'prune')


def commands(sub):
    backup = sub.add_parser('backup', help='save a consistent private SQLite snapshot')
    backup.add_argument('--to', required=True)
    for cmd in ('verify', 'restore'):
        p = sub.add_parser(cmd, help=cmd + ' an exact backup of this project')
        p.add_argument('--from', dest='source', required=True)
        p.add_argument('--sha256', required=True)
    move = sub.add_parser('relocate', allow_abbrev=False, help='adopt a journal after moving its checkout')
    move.add_argument('--from', dest='source', required=True, help='previous absolute project path')
    move.add_argument('--apply', action='store_true', help='create the new journal after preview')
    prune = sub.add_parser('prune', allow_abbrev=False, help='preview removal of old, fully terminal runs')
    prune.add_argument('--before', required=True, help='exclusive ISO 8601 timestamp with UTC offset')
    prune.add_argument('--apply', metavar='PLAN_SHA256')
    prune.add_argument('--backup', help='new private snapshot path, required with --apply')


def has_table(conn, name):
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone()


def check_id(conn, kind, key):
    if has_table(conn, 'retired_ids') and conn.execute(
            'SELECT 1 FROM retired_ids WHERE kind=? AND id=?', (kind, key)).fetchone():
        raise ValueError(kind + ' ID was retired by retention and cannot be reused')


def validate(conn, project):
    conn.execute('PRAGMA trusted_schema=OFF')
    meta = dict(conn.execute('SELECT key, value FROM meta'))
    if meta.get('project') != str(project) or meta.get('schema_version') != str(DB_VERSION):
        raise ValueError('backup project identity or database schema does not match')
    if conn.execute('PRAGMA integrity_check').fetchall() != [('ok',)] or conn.execute(
            'PRAGMA foreign_key_check').fetchone():
        raise ValueError('journal integrity check failed')
    conn.execute('SELECT run_id, goal, owner, done, created_at FROM runs LIMIT 0')
    conn.execute('SELECT seq, event_id, run_id, step_id, payload, created_at FROM events LIMIT 0')
    return dict(runs=conn.execute('SELECT count(*) FROM runs').fetchone()[0],
                events=conn.execute('SELECT count(*) FROM events').fetchone()[0])


def snapshot(source, target, project):
    # A separate reader can back up a journal while our writer holds BEGIN IMMEDIATE.
    deadline = time.monotonic() + 30

    def progress(status, remaining, total):
        if status in (5, 6) and time.monotonic() >= deadline:
            raise sqlite3.OperationalError('database is locked')

    with closing(sqlite3.connect(str(target))) as dest:
        source.backup(dest, progress=progress)
        dest.execute('PRAGMA journal_mode=DELETE')
        return validate(dest, project)


@contextmanager
def staging(directory):
    with tempfile.TemporaryDirectory(prefix='.stepledger-', dir=directory) as tmp:
        yield Path(tmp) / 'snapshot.sqlite3'


def sync_directory(directory):
    fd = os.open(str(directory), os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def publish(tmp, dest):
    # Both files are on the same filesystem. link never replaces a racing init.
    if any(os.path.lexists(str(dest) + s) for s in ('-wal', '-shm', '-journal')):
        raise ValueError('destination has SQLite sidecar files')
    h = hashlib.sha256()
    with tmp.open('rb') as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b''):
            h.update(chunk)
        os.fsync(f.fileno())
        try:
            os.link(tmp, dest)
        except FileExistsError:
            raise ValueError('destination already exists')
        sync_directory(dest.parent)
        # Flush the drive cache after publishing the directory entry. If
        # this fails, report an error before any retention deletes can run.
        if sys.platform == 'darwin':
            import fcntl
            fcntl.fcntl(f.fileno(), fcntl.F_FULLFSYNC)
    return h.hexdigest()


def backup(conn, project, name):
    path = Path(name).expanduser()
    if not path.is_absolute() or not path.name:
        raise ValueError('use an absolute backup file path')
    if path.name.lower().endswith(('-wal', '-shm', '-journal')):
        raise ValueError('do not use a SQLite sidecar name for a backup')
    secure_directory(path.parent)
    path = path.parent.resolve() / path.name
    # On case-insensitive or normalizing filesystems, even a resolved spelling
    # can differ from the canonical checkout. Compare directory identities.
    ledger_home = root_for(project).parent
    for ancestor in path.parents:
        if ancestor.samefile(project) or ancestor.samefile(ledger_home):
            raise ValueError('keep backups outside the project and ledger home')
    with staging(path.parent) as tmp:
        counts = snapshot(conn, tmp, project)
        return dict(path=str(path), sha256=publish(tmp, path), **counts)


def install(tmp, project):
    folder = root_for(project)
    secure_directory(folder.parent, create=True)
    secure_directory(folder, create=True)
    sync_directory(folder.parent)
    db = folder / 'ledger.sqlite3'
    return dict(database=str(db), sha256=publish(tmp, db))


def restore(project, args):
    path = Path(args.source).expanduser()
    if not path.is_absolute():
        raise ValueError('use an absolute backup path')
    secure_directory(path.parent)
    # Read the exact bytes once into a private location. Never open a caller's
    # live database with SQLite or allow adjacent WAL/journal files to affect it.
    directory = None
    if args.command == 'restore':
        directory = root_for(project).parent
        secure_directory(directory, create=True)
    with staging(directory) as tmp:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, 'rb') as src, tmp.open('xb') as dest:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
                raise ValueError('backup must be a private, user-owned regular file')
            shutil.copyfileobj(src, dest)
        h = hashlib.sha256()
        with tmp.open('rb') as f:
            for chunk in iter(lambda: f.read(1024 * 1024), b''):
                h.update(chunk)
        if h.hexdigest() != args.sha256:
            raise ValueError('backup SHA-256 mismatch')
        with closing(sqlite3.connect(tmp.as_uri() + '?mode=ro&immutable=1', uri=True)) as source:
            counts = validate(source, project)
        result = dict(verified=True, restored=False, sha256=h.hexdigest(), **counts)
        if args.command == 'restore':
            result.update(install(tmp, project), restored=True)
        return result


def relocate(project, args):
    old = Path(args.source).expanduser()
    if not old.is_absolute() or '..' in old.parts or old == project:
        raise ValueError('use the previous absolute project path')
    try:
        old.lstat()
    except FileNotFoundError:
        pass
    else:
        raise ValueError('the old checkout must already have been moved')
    folder = root_for(project)
    if os.path.lexists(folder):
        secure_directory(folder)
        if os.path.lexists(folder / 'ledger.sqlite3'):
            raise ValueError('destination journal already exists')
    with closing(connect(old)) as conn, conn:
        conn.execute('BEGIN IMMEDIATE' if args.apply else 'BEGIN')
        result = dict(previous_project=str(old), relocated=False, **validate(conn, old))
        if args.apply:
            with staging(folder.parent) as tmp, closing(connect(old)) as reader:
                snapshot(reader, tmp, old)
                with closing(sqlite3.connect(str(tmp))) as dest:
                    dest.execute("UPDATE meta SET value=? WHERE key='project'", (str(project),))
                    dest.commit()
                    validate(dest, project)
                result.update(install(tmp, project), relocated=True)
        return result


def timestamp(value):
    if not isinstance(value, str) or 'T' not in value:
        raise ValueError('expected an ISO 8601 timestamp with timezone')
    try:
        dt = datetime.fromisoformat(value[:-1] + '+00:00' if value.endswith('Z') else value)
        if dt.tzinfo is not None:
            return dt.astimezone(timezone.utc)
    except (TypeError, ValueError, OverflowError, AttributeError):
        pass
    raise ValueError('expected an ISO 8601 timestamp with timezone')


def plan(conn, project, before):
    cutoff = timestamp(before)
    if cutoff > datetime.now(timezone.utc):
        raise ValueError('retention cutoff cannot be in the future')
    # A later event on another step never closes an earlier unfinished step.
    rows = conn.execute('''SELECT run_id, step_id, event_id, seq, payload, created_at
                           FROM events ORDER BY run_id, step_id, seq DESC''')
    eligible = {}
    previous = None
    for run, step, event, seq, payload, created in rows:
        if run not in eligible:
            eligible[run] = [0, hashlib.sha256()]
        if eligible[run] is None:
            continue
        try:
            obj = json.loads(payload)['input']
            if (obj['run_id'], obj['step_id'], obj['event_id']) != (run, step, event):
                raise ValueError('stored event identity mismatch')
            state = obj['state']
        except (TypeError, KeyError, ValueError):
            raise ValueError('malformed event in retention scan')
        if state not in ('completed', 'cancelled', 'blocked', 'started'):
            raise ValueError('unknown state in retention scan')
        if timestamp(created) >= cutoff or (
                previous != (run, step) and state not in ('completed', 'cancelled')):
            eligible[run] = None
            continue
        previous = (run, step)
        eligible[run][0] += 1
        eligible[run][1].update(json.dumps([seq, created, payload]).encode())
    candidates = [(run, value[0], value[1].hexdigest()) for run, value in eligible.items() if value]
    token = hashlib.sha256(json.dumps([str(project), cutoff.isoformat(), candidates]).encode()).hexdigest()
    return dict(before=cutoff.isoformat(), run_ids=[r for r, _, _ in candidates],
                events=sum(n for _, n, _ in candidates), plan_sha256=token, applied=False)


def retire(conn, ids):
    # Retain only opaque identifiers so even a pre-0.3 writer cannot replay
    # a forgotten run or event. DDL and deletions share one transaction.
    conn.execute('''CREATE TABLE IF NOT EXISTS retired_ids(
        kind TEXT NOT NULL, id TEXT NOT NULL, PRIMARY KEY(kind, id)) WITHOUT ROWID''')
    for table, kind in [('events', 'event'), ('runs', 'run')]:
        conn.execute(f'''CREATE TRIGGER IF NOT EXISTS prevent_retired_{kind}
            BEFORE INSERT ON {table} WHEN EXISTS (
                SELECT 1 FROM retired_ids WHERE kind='{kind}' AND id=NEW.{kind}_id)
            BEGIN SELECT RAISE(ABORT, 'retired {kind} ID'); END''')
    bindings = has_table(conn, 'worker_bindings')
    for run in ids:
        if bindings:
            conn.execute('''DELETE FROM worker_bindings WHERE event_id IN
                (SELECT event_id FROM events WHERE run_id=?)''', (run,))
        conn.execute("INSERT INTO retired_ids SELECT 'event', event_id FROM events WHERE run_id=?", (run,))
        conn.execute("INSERT INTO retired_ids VALUES ('run',?)", (run,))
        conn.execute('DELETE FROM events WHERE run_id=?', (run,))
        conn.execute('DELETE FROM runs WHERE run_id=?', (run,))


def execute(project, args):
    os.umask(0o077)
    if args.command in ('restore', 'verify'):
        return restore(project, args)
    if args.command == 'relocate':
        return relocate(project, args)
    with closing(connect(project)) as conn, conn:
        if args.command == 'backup':
            return dict(backup=backup(conn, project, args.to))
        if (args.apply is None) != (args.backup is None):
            raise ValueError('prune requires --apply PLAN_SHA256 and --backup PATH together')
        if args.apply is not None:
            conn.execute('PRAGMA secure_delete=ON')
        conn.execute('BEGIN IMMEDIATE' if args.apply is not None else 'BEGIN')
        result = plan(conn, project, args.before)
        if args.apply is not None:
            if result['plan_sha256'] != args.apply:
                raise ValueError('retention plan changed; preview again')
            if result['run_ids']:
                with closing(connect(project)) as reader:
                    result['backup'] = backup(reader, project, args.backup)
                retire(conn, result['run_ids'])
                validate(conn, project)
                result['applied'] = True
        return result
