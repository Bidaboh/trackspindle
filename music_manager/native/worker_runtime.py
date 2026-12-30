"""Disposable supervisor-only worker telemetry. Never stores command arguments or media tags."""
from contextlib import contextmanager
from collections import Counter, deque
from pathlib import Path
from .worker_scaling import Adaptive
import threading
import time

_lock = threading.RLock()
_local = threading.local()
_slots = {}
_active = {}
# Per-supervisor, bounded by these application labels, never by jobs or media.
_raw_seconds = Counter()
_raw_counts = Counter()
_raw_attempts = 0
_RAW_STAGES = {
    'Locate and check original source', 'Analyse original audio', 'Hash original audio file',
    'Read embedded tags', 'FFprobe: inspect stream', 'Inspect audio format and precision', 'Exact lossless PCM fingerprint',
    'FFmpeg: infer PCM precision', 'FLACCheck authenticity scan', 'FFmpeg / Chromaprint fingerprint',
    'Fingerprint audio sections', 'AcoustID recording lookup', 'Save audio evidence',
    'Compare acoustic fingerprints', 'Compare local recording evidence', 'Search catalog',
    'Collect album evidence', 'Search MusicBrainz placements', 'MusicBrainz request or cache lookup',
    'Retain eligible audio', 'Verify file contents', 'Provider pacing', 'Shared lookup wait',
    'Library lock wait', 'Prepare track metadata', 'Calculate AcoustID fingerprint',
    'Measure audio characteristics', 'Provider response',
}


@contextmanager
def timing(label):
    """Charge each interval to the innermost measured stage, even on errors."""
    current = getattr(_local, 'timing', None)
    if current is None or label not in _RAW_STAGES:
        yield
        return
    previous = current['label']
    now = time.monotonic()
    current['seconds'][previous] += now - current['since']
    current.update(label=label, since=now)
    try:
        yield
    finally:
        now = time.monotonic()
        current['seconds'][label] += now - current['since']
        current.update(label=previous, since=now)


def _report():
    total = sum(_raw_seconds.values())
    return [{'name': label, 'attempts': _raw_counts[label],
             'seconds': round(seconds, 3), 'mean': round(seconds / _raw_counts[label], 3),
             'percent': round(100 * seconds / total, 1) if total else 0}
            for label, seconds in _raw_seconds.most_common()]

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
    global _raw_attempts
    key = (str(job.pk), job.token)
    state = {'name': name, 'kind': job.kind, 'attempt': job.attempts, 'started': time.monotonic(),
             'stack': [], 'recent': deque(maxlen=8), 'outcome': None}
    with _lock:
        _active[key] = state
    _local.key = key
    timing_state = None
    if job.kind == 'raw':
        timing_state = dict(label='Other raw work', since=state['started'], seconds=Counter())
    _local.timing = timing_state
    try:
        yield
    finally:
        _local.timing = None
        finished = time.monotonic()
        with _lock:
            if timing_state is not None:
                seconds = timing_state['seconds']
                seconds[timing_state['label']] += finished - timing_state['since']
                _raw_seconds.update(seconds)
                _raw_counts.update(seconds.keys())
                _raw_attempts += 1
            row = _slots[name]
            row['busy'] += finished - state['started']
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
            if _active.get(key) is state:
                del _active[key]
        _local.key = None


def outcome(pk, token, state):
    # Only the committing worker's own current attempt can affect its counters.
    key = (str(pk), token)
    if getattr(_local, 'key', None) == key:
        with _lock:
            if key in _active:
                _active[key]['outcome'] = state


class ScheduledWait(Exception):
    """The worker can resume this operation from a checkpoint."""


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
        with timing(label):
            value = function(*args, **kwargs)
        # Callbacks below are controlled application code, not free text.
        if result:
            try:
                summary = str(result(value))[:20]
            except Exception:
                summary = 'Completed'
        return value
    except ScheduledWait:
        summary = 'Yielded'
        raise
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


def long_attempt(pk, token):
    """Publication can monopolize a slot before there is a throughput sample."""
    with _lock:
        item = _active.get((str(pk), token))
        return bool(item and item['outcome'] is None and (
            item['kind'] == 'publish' or time.monotonic() - item['started'] >= 30))


def snapshot():
    now = time.monotonic()
    with _lock:
        active = {}
        busy = {}
        for (job_id, _token), item in _active.items():
            stage = item['stack'][-1] if item['stack'] else ('Processing job', item['started'])
            age = now - item['started']
            busy[item['name']] = age
            # A committed attempt can still be unwinding while a retry runs.
            # Include its slot time without exposing its task or claim token.
            if item['outcome'] is not None or active.get(job_id, {}).get('attempt', 0) > item['attempt']:
                continue
            active[job_id] = {'attempt': item['attempt'], 'label': stage[0],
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
        return {'tasks': active, 'slots': slots, 'raw_stages': _report(), 'raw_attempts': _raw_attempts}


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
