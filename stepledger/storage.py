"""Shared project identity, private storage and schema checks."""
import hashlib
import os
from pathlib import Path
import sqlite3
import stat
import sys

DB_VERSION = 2


def root_for(project):
    configured = os.environ.get('STEPLEDGER_HOME')
    if configured is not None and (not configured or not Path(configured).expanduser().is_absolute()):
        raise ValueError('STEPLEDGER_HOME must be a nonempty absolute path')
    base = Path(configured).expanduser() if configured is not None else Path.home() / '.local' / 'share' / 'stepledger'
    return base / hashlib.sha256(str(project).encode()).hexdigest()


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
