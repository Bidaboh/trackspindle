"""Read-only UI guidance. Eligibility, evidence and scheduling stay with the owners."""
from typing import NamedTuple

from .models import Attempt


class Guide(NamedTuple):
    tone: str
    label: str
    title: str
    impact: str
    advice: str
    target: str = 'history'


PROTECTED = {'better_version_exists', 'equal_lossy_quality', 'existing_playback_version', 'adopted_version_protected'}
ACCESS = 'Check the source and destination permissions with the installation administrator before retrying.'
UNKNOWN = 'The recorded state does not establish which file changes finished.'
HISTORY = 'Inspect attempts and file operations before deciding whether to retry.'
FAILURES = {
    'Identification error': ('Identification stopped on an internal error', 'Check the diagnostic export. Retry after the software issue is corrected.', 'history'),
    'Permission denied': ('File access was denied', ACCESS, 'operations'),
    'Missing file': ('A required file was unavailable', 'Check the recorded source and current catalog observation before retrying.', 'source'),
    'Scratch space limit': ('The temporary workspace limit was reached', 'Inspect worker resource limits. Repeating with the same limit may fail again.', 'workers'),
    'Provider delay': ('Processing stopped after a provider delay', 'Check the provider timing before requesting another attempt.', 'provider'),
    'Timeout': ('An operation timed out', 'Inspect the latest attempt and check availability before retrying.', 'history'),
    'Connection error': ('A connection failed', 'Check the recorded service and its availability before retrying.', 'history'),
}


def guidance(job, outcome, *, conflict=False, pending=False, malformed=False):
    if conflict:
        return Guide('warning', 'Conflict', 'A destination needs inspection',
                     'The final state is unresolved. Earlier stages may have finished.',
                     'Inspect the operation and current destination before retrying. Do not remove files based on this warning.', 'operations')
    if pending and job.state in ('failed', 'blocked') and not outcome:
        return Guide('warning', 'Outstanding operation', 'A file operation remains open',
                     UNKNOWN, 'Inspect the outstanding operation before retrying.', 'operations')
    if outcome:
        tone, label = 'warning', 'Attention required'
        if outcome.focus == 'move_review':
            label = 'Publication move review'
        elif job.step in PROTECTED:
            tone, label = 'success', 'Quality protection' if job.step == 'better_version_exists' else 'Source protected'
        elif job.step == 'partial_retention':
            label = 'Partial completion'
        elif job.state == 'review':
            label = 'Decision required'
        elif outcome.tone == 'info':
            tone, label = 'info', 'Recorded outcome'
        return Guide(tone, label, outcome.title, outcome.explanation, outcome.advice,
                     outcome.focus or 'history')
    if job.state == 'queued' and getattr(job, 'wait_seconds', 0):
        if (job.error or '').startswith('MusicBrainz requested a delay.'):
            return Guide('info', 'Provider delay', 'Waiting for MusicBrainz',
                         'The job remains queued until at least the scheduled time.',
                         'Allow the scheduled retry. Other processing limits may also delay pickup.', 'provider')
        return Guide('info', 'Waiting', 'The job is still queued',
                     'The time shown is the earliest time this job can become eligible. It does not guarantee a start.',
                     'Wait for scheduling. Processing must also be enabled and a worker available.', 'workers')
    if job.state not in ('failed', 'blocked'):
        return None
    if malformed:
        return Guide('warning', 'Inspect audio', 'The decoder reported an audio problem',
                     'A read or decoder issue is possible. A playable excerpt does not prove the whole file is intact.',
                     'Check the original and the recorded audio evidence before retrying.', 'source')
    if (job.error or '').startswith(('[Errno 1] Operation not permitted:', '[Errno 13] Permission denied:')):
        return Guide('warning', 'Access required', 'File access was denied', UNKNOWN, ACCESS, 'operations')
    if job.state == 'failed':
        # One indexed (job, number) lookup on a single failed job, never per list row.
        category = Attempt.objects.filter(job_id=job.pk, number=job.attempts, outcome='failed').values_list(
            'failure_category', flat=True).first()
        if category in FAILURES:
            title, advice, target = FAILURES[category]
            return Guide('danger', 'Failed', title, UNKNOWN, advice, target)
    return Guide('secondary', 'Check evidence', 'Processing ' + job.state,
                 'The last saved step alone cannot establish the cause or final file state.', HISTORY)


def summary(job, guide, *, staff):
    """Copy only fixed labels and numeric attempt counts. Never copy exception text."""
    if not guide or job.state not in ('queued', 'blocked', 'failed', 'review', 'succeeded'):
        return ''
    advice = guide.advice if staff or job.state == 'queued' or guide.tone == 'success' else (
        'Inspect the recorded evidence. Ask an administrator about any changes or retry.')
    return '\n'.join(('TrackSpindle', 'Area: Processing Details', 'State: ' + job.state,
                      'Category: ' + guide.label, 'Outcome: ' + guide.title,
                      'Attempts: ' + str(int(job.attempts)), 'Next step: ' + advice))


def recurring(data):
    """Historical counts only. Never inspect raw provider data or scan attempts here."""
    from django.utils.dateparse import parse_datetime

    from .queue import MOVE_HOLDS
    known = set(FAILURES) | {'Other I/O error', 'Invalid value', 'Other exception', 'Unclassified'}
    known.update('Album move ' + code for code in MOVE_HOLDS)
    groups = data.get('failures')
    if not isinstance(groups, list):
        return None
    pairs = [(row['label'], row['count']) for row in groups
             if isinstance(row, dict) and isinstance(row.get('label'), str)
             and row['label'] in known and type(row.get('count')) is int and row['count'] >= 2]
    if pairs:
        try:
            stamp = parse_datetime(data.get('attempt_counted_at', ''))
        except (ValueError, TypeError, OverflowError):
            stamp = None
        return {'groups': pairs, 'stamp': stamp}


def visible_groups(jobs):
    """Link to the first job in each displayed group, keeping the Queue return scope."""
    groups = {}
    for job in jobs:
        if job.state == 'blocked' and job.protected_outcome:
            label = 'Protected versions'
        elif job.state == 'queued' and getattr(job, 'wait_seconds', 0):
            label = 'Scheduled or delayed'
        else:
            label = {'failed': 'Failed', 'blocked': 'Blocked', 'review': 'Review'}.get(job.state)
        if label:
            group = groups.setdefault(label, {'label': label, 'first': job.pk, 'count': 0})
            group['count'] += 1
    return list(groups.values())
