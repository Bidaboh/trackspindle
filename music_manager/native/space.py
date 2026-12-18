"""Advisory free-space guard, independent of filesystem type or topology."""
from contextlib import contextmanager
import threading
import logging
from django.db import DatabaseError
import time
from collections import deque
import math
import shutil
import tempfile
from pathlib import Path

class InsufficientSpace(RuntimeError):
    pass

def pcm_bytes(technical):
    duration=technical.get('duration_ms') or float(technical.get('duration') or 0)*1000
    if not duration or not technical.get('channels') or not technical.get('sample_rate'):
        return 0
    return math.ceil(duration/1000*int(technical['channels'])*int(technical['sample_rate'])*4)

def require(path,needed,config):
    reserve=config['MIN_FREE_SPACE_MIB']*1024*1024
    # No filesystem identification. This is an advisory estimate; ordinary
    # write errors are still handled if concurrent writers consume capacity.
    if shutil.disk_usage(path).free < reserve+needed:
        raise InsufficientSpace(f'Not enough free space at {path}: estimated {needed:,} bytes plus {reserve:,} byte reserve required')

# One supervisor owns all media workers. Local condition coordinates slots and
# scratch limits; a disposable PostgreSQL row mirrors estimates for browser
# admission. Separate logical budgets do not assume mount topology.
_lock = threading.Condition()
_reserved = {'media': 0, 'scratch': 0, 'backup': 0}


class ScratchLimitExceeded(InsufficientSpace):
    """An individual request cannot fit the configured scratch budget."""


_context = threading.local()
_activity = {}
_build_queue = deque()
_builds = 0
_limits = None
_revision = 0
_shared = False
# Only mirror writers take this mutex. Never wait for it while holding _lock.
_mirror_lock = threading.Lock()
_mirror_pending = False
MIB = 1024 * 1024


def activate_shared():
    global _shared
    from . import storage_budget
    storage_budget.reset()
    _shared = True


def configure(config):
    """Called at supervisor heartbeat. Never evict work already admitted."""
    global _limits, _revision
    limits = (config['MAX_CONCURRENT_CONVERSIONS'], config['MAX_SCRATCH_MIB'] * MIB)
    with _lock:
        if limits != _limits:
            _limits = limits
            _revision += 1
            _lock.notify_all()


@contextmanager
def worker(job):
    _context.claim = (str(job.pk), job.attempts)
    try:
        yield
    finally:
        with _lock:
            _activity.pop(str(job.pk), None)
        del _context.claim


@contextmanager
def activity(label):
    """Only public labels and attempt numbers cross the process boundary."""
    claim = getattr(_context, 'claim', None)
    if not claim:
        yield
        return
    key, attempt = claim
    with _lock:
        previous = _activity.get(key)
        _activity[key] = {'attempt': attempt, 'label': label}
    try:
        yield
    finally:
        with _lock:
            if previous:
                _activity[key] = previous
            else:
                _activity.pop(key, None)


def release_worker_connection():
    """Keep idle pool slots available to active workers and the supervisor."""
    if getattr(_context, 'claim', None):
        from django.db import connection
        if connection.connection is not None and not connection.in_atomic_block and connection.get_autocommit():
            connection.close()


def totals():
    with _lock:
        return dict(_reserved)


def _flush_release():
    """Only decreases can be deferred. Admissions publish before allowing writes."""
    global _mirror_pending
    if not _mirror_lock.acquire(blocking=False):
        return
    try:
        with _lock:
            if not _mirror_pending:
                return
            totals_now = dict(_reserved)
        from . import storage_budget
        try:
            storage_budget.supervisor(totals_now)
        except DatabaseError:
            # Leave the higher estimate in place for the next heartbeat. A failed
            # release must not turn completed media work into a retry.
            logging.getLogger(__name__).warning('Storage reservation release pending database retry')
            return
        with _lock:
            _mirror_pending = totals_now != _reserved
    finally:
        _mirror_lock.release()


def snapshot():
    if _shared:
        _flush_release()
    with _lock:
        limit, scratch = _limits or (0, 0)
        return {**_reserved, 'builds': _builds, 'build_limit': limit,
                'build_queue': len(_build_queue), 'scratch_limit': scratch,
                'activity': dict(_activity), 'mirror_pending': _mirror_pending}


def _wait_for_capacity(ticket, scratch):
    limit, budget = _limits or (0, 0)
    if budget and scratch > budget:
        raise ScratchLimitExceeded(
            f'This track needs about {(scratch+MIB-1)//MIB} MiB of scratch space. '
            f'MAX_SCRATCH_MIB is {budget//MIB}. Adjust the limit in Settings, then retry.')
    if ticket and (_build_queue[0] is not ticket or (limit and _builds >= limit)):
        return 'Waiting for a publication conversion slot'
    if scratch and budget and scratch + _reserved['scratch'] > budget:
        return 'Waiting for other workers to release scratch space'
    return ''


def _admit(config, path, estimates, ticket):
    global _builds, _revision, _mirror_pending
    combined = config and config.get('COMBINE_STORAGE_ESTIMATES')
    deadline = None
    while True:
        with _lock:
            reason = _wait_for_capacity(ticket, estimates['scratch'])
            if reason:
                with activity(reason):
                    _lock.wait()
                continue
            revision = _revision
            local = dict(_reserved)
        outstanding = dict(local)
        shared = None
        if _shared:
            from . import storage_budget
            shared = storage_budget.read()
            outstanding['backup'] += storage_budget.upload_bytes(shared)
        # A slow disk or network share must not block heartbeat snapshots
        # or releases. Retry if commitments change during the free-space read.
        problem = None
        for kind, amount in estimates.items():
            if not amount:
                continue
            target = Path(tempfile.gettempdir()) if kind == 'scratch' else path
            own = sum(estimates.values()) if combined else amount
            others = sum(outstanding.values()) if combined else outstanding[kind]
            try:
                require(target, own + others, config)
            except InsufficientSpace as exc:
                if others:
                    # An intrinsically too-large request cannot benefit from waiting.
                    require(target, own, config)
                problem = exc
                break
        with _lock:
            if revision != _revision:
                continue
            if problem:
                if not others:
                    raise problem
                if deadline is None:
                    deadline = time.monotonic() + 30
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise problem
                with activity('Waiting for free space for ' + kind):
                    _lock.wait(timeout=min(remaining, 5))
                continue
        # Serialize mirror writes without holding the worker condition across
        # pool checkout or row locks. Releases and configuration remain live.
        with _mirror_lock:
            with _lock:
                if revision != _revision:
                    continue
            proposed = {k: local[k] + amount for k, amount in estimates.items()}
            if shared is not None:
                try:
                    accepted = storage_budget.supervisor(proposed, shared['revision'])
                except Exception:
                    # The database may have committed before the connection failed.
                    with _lock:
                        _mirror_pending = True
                    raise
                if not accepted:
                    continue
            with _lock:
                if revision != _revision:
                    # A release or limit change raced the write. The mirror
                    # overestimates until another admission or heartbeat.
                    _mirror_pending = _shared
                    continue
                if ticket:
                    _build_queue.popleft()
                    _builds += 1
                _reserved.update(proposed)
                _mirror_pending = False
                _revision += 1
                _lock.notify_all()
                return


@contextmanager
def reserve(config, *, path=None, media=0, scratch=0, backup=0, build=False):
    global _builds, _revision, _mirror_pending
    estimates = dict(media=media, scratch=scratch, backup=backup)
    if not build and not any(estimates.values()):
        yield
        return
    release_worker_connection()
    ticket = object() if build else None
    if ticket:
        with _lock:
            _build_queue.append(ticket)
    admitted = False
    try:
        _admit(config, path, estimates, ticket)
        admitted = True
        if build:
            with activity('Building and verifying a publication track'):
                yield
        else:
            yield
    finally:
        with _lock:
            if admitted:
                for kind, amount in estimates.items():
                    _reserved[kind] -= amount
                if ticket:
                    _builds -= 1
                _revision += 1
                _mirror_pending = _shared
            elif ticket:
                _build_queue.remove(ticket)
            _lock.notify_all()
        if admitted and _shared:
            _flush_release()


def conversion(path, asset, config, artwork_bytes):
    pcm = pcm_bytes(asset.technical)
    estimate = max(pcm, asset.size)
    return reserve(config, path=path, media=estimate + artwork_bytes + 2*MIB,
                   scratch=2*pcm + estimate + MIB, build=True)


def pool_status():
    """Process-local Psycopg counters. Never expose DSNs, SQL or connection objects."""
    from django.db import connection
    pool = getattr(connection, 'pool', None)
    if pool is None or not hasattr(pool, 'get_stats'):
        return {}
    stats = pool.get_stats()
    return {'size': stats.get('pool_size', 0), 'available': stats.get('pool_available', 0),
            'maximum': stats.get('pool_max', 0), 'waiting': stats.get('requests_waiting', 0),
            'queued': stats.get('requests_queued', 0), 'errors': stats.get('requests_errors', 0),
            'connect_errors': stats.get('connections_errors', 0)}
