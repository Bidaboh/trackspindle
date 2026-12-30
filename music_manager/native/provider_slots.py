"""Reduce reservation contention within a process. PostgreSQL always awards slots."""
from collections import deque
from contextlib import contextmanager
from contextvars import ContextVar
from threading import Condition
from time import monotonic

from django.db import DatabaseError, connections, transaction

from . import musicbrainz_policy as mb, space, worker_runtime


class YieldSlot(worker_runtime.ScheduledWait):
    """Before the first request only, yield a fresh raw attempt with a durable checkpoint."""


_first = ContextVar('first_raw_lookup', default=False)
_condition = Condition()
_lines = {'musicbrainz': deque(), 'acoustid': deque()}


@contextmanager
def initial_lookup(enabled):
    token = _first.set(enabled)
    try:
        yield
    finally:
        _first.reset(token)


def take_first():
    first = _first.get()
    if first:
        _first.set(False)
    return first


def congested(config):
    with _condition:
        ahead = len(_lines['musicbrainz'])
    return ahead * mb.interval(config, config['MUSICBRAINZ_SERVER_URL']) >= 2


def capacity_available(config):
    # Only a scheduling hint. Another worker can take the ready job before us.
    # Never cancel an actual provider request, or an unfinished transaction.
    from . import queue
    if transaction.get_connection().in_atomic_block:
        return
    try:
        return queue.has_ready_work(config)
    except DatabaseError:
        # No hint is preferable to interrupting an otherwise healthy lookup.
        return False
    finally:
        space.release_worker_connection()


@contextmanager
def turn(provider):
    """Only the head polls the shared reservation row. Release before network I/O."""
    line = _lines[provider]
    token = object()
    with _condition:
        queued = bool(line)
        line.append(token)
    try:
        if queued:
            connections.close_all()
            label = 'MusicBrainz' if provider == 'musicbrainz' else 'AcoustID'
            with space.activity('Waiting for ' + label + ' pacing'):
                start = monotonic()
                with _condition:
                    _condition.wait_for(lambda: line[0] is token)
                if provider == 'musicbrainz':
                    mb.count('pace_seconds', monotonic() - start)
        yield queued
    finally:
        with _condition:
            line.remove(token)
            _condition.notify_all()
