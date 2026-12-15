"""Cooperative local worker identity. No signals, commands or process arguments."""
import ctypes
import errno
import hashlib
import json
import os
from pathlib import Path
import struct
import sys
from uuid import UUID


class Gone(Exception):
    """The kernel reported an absent or terminated process."""


def _darwin(pid):
    lib = ctypes.CDLL('/usr/lib/libSystem.B.dylib', use_errno=True)
    boot = ctypes.create_string_buffer(64)
    size = ctypes.c_size_t(len(boot))
    if lib.sysctlbyname(b'kern.bootsessionuuid', boot, ctypes.byref(size), None, 0):
        raise OSError(ctypes.get_errno(), 'boot identity unavailable')
    # sys/proc_info.h: PROC_PIDTBSDINFO (3), struct proc_bsdinfo.
    layout = struct.Struct('=12I48x6I2Q')
    buf = ctypes.create_string_buffer(layout.size)
    ctypes.set_errno(0)
    n = lib.proc_pidinfo(pid, 3, ctypes.c_uint64(0), buf, len(buf))
    if n == 0 and ctypes.get_errno() == errno.ESRCH:
        raise Gone
    if n != layout.size:
        raise OSError('process identity unavailable')
    info = layout.unpack(buf.raw)
    if info[3] != pid or info[5] != os.geteuid():
        raise OSError('unverifiable process')
    if info[1] == 5:  # SZOMB
        raise Gone
    if info[-2] == 0 or info[-1] >= 1000000:
        raise OSError('process start time unavailable')
    return UUID(boot.value.decode()), info[-2], info[-1]


def _linux(pid):
    boot = UUID(Path('/proc/sys/kernel/random/boot_id').read_text().strip())
    namespace = os.readlink('/proc/self/ns/pid')
    if int(os.readlink('/proc/self')) != os.getpid():
        raise OSError('procfs PID namespace mismatch')
    try:
        with open('/proc/%d/stat' % pid, 'rb') as stream:
            if os.fstat(stream.fileno()).st_uid != os.geteuid():
                raise OSError('unverifiable process')
            # comm can contain spaces, newlines and closing parentheses.
            fields = stream.read().rsplit(b')', 1)[1].split()
    except (FileNotFoundError, ProcessLookupError):
        raise Gone
    if fields[0] in (b'Z', b'X', b'x'):
        raise Gone
    return boot, namespace, int(fields[19])  # field 22, start time in ticks


def identity(pid):
    if type(pid) is not int or not 1 < pid < 2**31:
        raise OSError('invalid worker pid')
    if sys.platform == 'darwin':
        sample = _darwin(pid)
    elif sys.platform == 'linux':
        sample = _linux(pid)
    else:
        raise OSError('unsupported worker platform')
    return hashlib.sha256(repr((sys.platform, os.geteuid(), pid, sample)).encode()).hexdigest()


UNAVAILABLE = (OSError, ValueError, IndexError, AttributeError, struct.error)


def parent_identity():
    pid = os.getppid()
    try:
        token = identity(pid)
    except (Gone, *UNAVAILABLE):
        raise ValueError('cannot verify local worker identity')
    if pid != os.getppid():
        raise ValueError('worker exited during registration')
    return pid, token


def observe(binding):
    if binding is None:
        return 'untracked'
    pid, token, _ = binding
    if not isinstance(token, str) or len(token) != 64:
        return 'unavailable'
    try:
        current = identity(pid)
    except Gone:
        return 'not_found'
    except UNAVAILABLE:
        return 'unavailable'
    return 'live' if current == token else 'identity_changed'


def bind(conn, run_id, event_id, timestamp):
    """Only the exact latest start can receive a binding. Never replace one."""
    pid, token = parent_identity()
    with conn:
        conn.execute('BEGIN IMMEDIATE')
        row = conn.execute('''SELECT step_id, payload FROM events
            WHERE run_id=? AND event_id=? AND seq=(
              SELECT MAX(seq) FROM events AS latest
              WHERE latest.run_id=events.run_id AND latest.step_id=events.step_id)''',
                           (run_id, event_id)).fetchone()
        if not row or json_state(row[1]) != 'started':
            raise ValueError('bind-worker requires the latest started event for this step')
        conn.execute('''CREATE TABLE IF NOT EXISTS worker_bindings (
            event_id TEXT PRIMARY KEY REFERENCES events(event_id),
            pid INTEGER NOT NULL, token TEXT NOT NULL, bound_at TEXT NOT NULL)''')
        prior = lookup(conn, event_id)
        if prior:
            if prior[:2] != (pid, token):
                raise ValueError('event already bound to another worker')
            return False
        if pid != os.getppid():
            raise ValueError('worker exited during registration')
        conn.execute('INSERT INTO worker_bindings VALUES (?,?,?,?)',
                     (event_id, pid, token, timestamp()))
        return True


def json_state(payload):
    try:
        return json.loads(payload)['input']['state']
    except (TypeError, KeyError, ValueError):
        raise ValueError('malformed stored start event')


def lookup(conn, event_id):
    return conn.execute('SELECT pid, token, bound_at FROM worker_bindings WHERE event_id=?',
                        (event_id,)).fetchone()


def step_bindings(conn, run_id, events):
    # Only read the history of unresolved steps, via events_run_step_seq.
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='worker_bindings'").fetchone():
        return {}
    result = {}
    for event in events:
        if event['state'] in ('started', 'blocked'):
            rows = conn.execute('''SELECT e.event_id, b.pid, b.token, b.bound_at
                FROM events e JOIN worker_bindings b ON b.event_id=e.event_id
                WHERE e.run_id=? AND e.step_id=? ORDER BY e.seq''', (run_id, event['step_id']))
            result[event['step_id']] = {row[0]: row[1:] for row in rows}
    return result
