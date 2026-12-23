"""Disposable supervisor-only worker telemetry. Never stores command arguments or media tags."""
from contextlib import contextmanager
from collections import deque
from pathlib import Path
from .worker_scaling import Adaptive
import threading
import time

_lock = threading.RLock()
_local = threading.local()
_slots = {}
_active = {}
_NAMES = ('Alto', 'Bass', 'Coda', 'Dorian', 'Echo', 'Forte', 'Groove', 'Harmony',
          'Jazz', 'Key', 'Largo', 'Melody', 'Octave', 'Pulse', 'Rhythm', 'Tempo')


def display_name(name):
    try:
        slot = int(name.removeprefix('worker-'))
        if slot >= 0:
            return _NAMES[slot % len(_NAMES)] + (f' {slot // len(_NAMES) + 1}' if slot >= len(_NAMES) else '')
    except (ValueError, AttributeError):
        pass
    return 'Worker'


def slot_started(name):
    with _lock:
        _slots.setdefault(name, {'born': time.monotonic(), 'busy': 0., 'attempts': 0,
                                'completed': 0, 'succeeded': 0, 'failed': 0, 'waits': 0,
                                'online_since': None, 'online_seconds': 0.})
        row = _slots[name]
        if row['online_since'] is None:
            row['online_since'] = time.monotonic()


def slot_stopped(name):
    with _lock:
        row = _slots.get(name)
        if row and row['online_since'] is not None:
            row['online_seconds'] += time.monotonic() - row['online_since']
            row['online_since'] = None


@contextmanager
def attempt(name, job):
    key = str(job.pk)
    state = {'name': name, 'kind': job.kind, 'attempt': job.attempts, 'started': time.monotonic(),
             'stack': [], 'recent': deque(maxlen=8), 'outcome': None}
    with _lock:
        _active[key] = state
    _local.key = key
    try:
        yield
    finally:
        with _lock:
            row = _slots[name]
            row['busy'] += time.monotonic() - state['started']
            row['attempts'] += 1
            result = state['outcome']
            if result in ('succeeded','failed','review','blocked'):
                row['completed'] += 1
            if result == 'succeeded':
                row['succeeded'] += 1
            elif result == 'failed':
                row['failed'] += 1
            elif result == 'queued':
                row['waits'] += 1
            _active.pop(key, None)
        _local.key = None


def outcome(pk, state):
    # Only the committing worker's own current attempt can affect its counters.
    key = str(pk)
    if getattr(_local, 'key', None) == key:
        with _lock:
            if key in _active:
                _active[key]['outcome'] = state


def run(label, function, *args, result=None, **kwargs):
    """Wrap meaningful operations, using only static labels and safe summaries."""
    key = getattr(_local, 'key', None)
    if key is None:
        return function(*args, **kwargs)
    with _lock:
        entry = _active.get(key)
        if entry is None:
            # A worker-local claim is normally present until its context exits.
            stage = None
        else:
            stage = (label, time.monotonic())
            entry['stack'].append(stage)
    if stage is None:
        return function(*args, **kwargs)
    summary = 'Completed'
    try:
        value = function(*args, **kwargs)
        # Callbacks below are controlled application code, not free text.
        if result:
            try:
                summary = str(result(value))[:20]
            except Exception:
                summary = 'Completed'
        return value
    except Exception:
        summary = 'Failed'
        raise
    finally:
        with _lock:
            entry['stack'].pop()
            entry['recent'].append({'label': label, 'result': summary,
                                    'seconds': round(time.monotonic() - stage[1], 1)})


def decorate(label, result=None):
    from functools import wraps
    def wrapper(fn):
        @wraps(fn)
        def traced(*args, **kwargs):
            return run(label, fn, *args, result=result, **kwargs)
        return traced
    return wrapper


def long_attempt(pk):
    """Publication can monopolize a slot before there is a throughput sample."""
    with _lock:
        item = _active.get(str(pk))
        return bool(item and (item['kind'] == 'publish' or time.monotonic() - item['started'] >= 30))


def snapshot():
    now = time.monotonic()
    with _lock:
        active = {}
        busy = {}
        for key, item in _active.items():
            stage = item['stack'][-1] if item['stack'] else ('Processing job', item['started'])
            age = now - item['started']
            busy[item['name']] = age
            active[key] = {'attempt': item['attempt'], 'label': stage[0],
                'seconds': round(now - stage[1]), 'elapsed': round(age),
                'recent': list(reversed(item['recent']))}
        slots = {}
        for name, row in _slots.items():
            online = row['online_seconds'] + (now - row['online_since'] if row['online_since'] is not None else 0)
            seconds = row['busy'] + busy.get(name, 0)
            slots[name] = {k: row[k] for k in ('attempts','completed','succeeded','failed','waits')}
            slots[name].update(name=display_name(name), online=row['online_since'] is not None,
                busy_seconds=round(seconds), online_seconds=round(online),
                utilization=round(min(100, 100*seconds/online)) if online else 0)
        return {'tasks': active, 'slots': slots}


def pressure():
    """Cgroup v2 PSI only; never confuse host-wide measurements with this app."""
    readings = {}
    for name in ('cpu', 'io', 'memory'):
        try:
            line = next(line for line in Path('/sys/fs/cgroup', name+'.pressure').read_text().splitlines()
                        if line.startswith('some '))
            readings[name] = float(next(v.split('=')[1] for v in line.split() if v.startswith('avg10=')))
        except (OSError, ValueError, StopIteration):
            readings[name] = None
    return readings
