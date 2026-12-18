"""Disposable cross-process storage commitments, not physical disk quotas.

Only the supervisor owns worker estimates. Browser imports have one separately
fenced commitment. All mutations serialize on one existing PostgreSQL statistics
row; disk usage and file I/O stay outside the transaction.
"""
from time import monotonic

from django.db import connection, transaction
from .models import Statistics

KEY = 'storage_commitments'
KINDS = ('media', 'scratch', 'backup')


def empty():
    return {'revision': 0, 'supervisor': dict.fromkeys(KINDS, 0), 'upload': None}


def release_connection():
    if connection.connection is not None and not connection.in_atomic_block and connection.get_autocommit():
        connection.close()


def reset():
    # Called only after the supervisor lifetime lock and before any writers.
    Statistics.objects.update_or_create(pk=KEY, defaults={'data': empty()})


def read():
    try:
        return Statistics.objects.get(pk=KEY).data
    finally:
        release_connection()


def _change(change, expected=None):
    try:
        with transaction.atomic():
            row = Statistics.objects.select_for_update().get(pk=KEY)
            data = row.data
            if expected is not None and data['revision'] != expected:
                return False
            if change(data):
                data['revision'] += 1
                row.save(update_fields=['data', 'refreshed_at'])
            return True
    finally:
        release_connection()


def supervisor(totals, expected=None):
    def change(data):
        if data['supervisor'] == totals:
            return False
        data['supervisor'] = totals
        return True
    return _change(change, expected)


def upload_bytes(data):
    return (data.get('upload') or {}).get('remaining', 0)


def admit_upload(event, amount, expected):
    def change(data):
        if data['upload'] is not None:
            raise ValueError('Another browser upload is active')
        data['upload'] = {'event': event, 'remaining': amount}
        return True
    return _change(change, expected)


def resize_upload(event, amount):
    def change(data):
        current = data['upload']
        if not current or current['event'] != event:
            raise ValueError('Browser upload admission was interrupted')
        if amount > current['remaining'] or amount < 0:
            raise ValueError('Invalid browser upload storage commitment')
        if amount == current['remaining']:
            return False
        current['remaining'] = amount
        return True
    _change(change)


def release_upload(event):
    def change(data):
        if not data['upload'] or data['upload']['event'] != event:
            return False
        data['upload'] = None
        return True
    _change(change)


class BrowserReservation:
    """Reserve the remaining spool and stage bytes in the same private directory."""

    def __init__(self, event, folder, config, body_bytes):
        from .space import require
        self.event = event
        self.folder = folder
        self.config = config
        self.remaining = 2 * body_bytes
        deadline = monotonic() + 30
        while True:
            state = read()
            if state['upload'] is not None:
                raise ValueError('Another browser upload is active')
            require(folder, self.remaining + self.other(state), config)
            if admit_upload(event, self.remaining, state['revision']):
                break
            if monotonic() >= deadline:
                raise ValueError('Storage commitments are changing; retry the browser import')
        self.next_report = monotonic() + 3

    def other(self, state):
        totals = state['supervisor']
        return sum(totals.values()) if self.config.get('COMBINE_STORAGE_ESTIMATES') else totals['backup']

    def check(self):
        from .space import require
        state = read()
        if (state.get('upload') or {}).get('event') != self.event:
            raise ValueError('Browser upload admission was interrupted')
        require(self.folder, self.remaining + self.other(state), self.config)

    def resize(self, amount):
        if not 0 <= amount <= self.remaining:
            raise ValueError('Upload exceeds the admitted storage estimate')
        self.remaining = amount
        resize_upload(self.event, amount)
        self.next_report = monotonic() + 3

    def wrote(self, size):
        if not 0 <= size <= self.remaining:
            raise ValueError('Upload exceeds the admitted storage estimate')
        self.remaining -= size
        if monotonic() >= self.next_report:
            self.resize(self.remaining)
