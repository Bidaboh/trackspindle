"""Read-only projections for the staff database page. An index entry grants no authority."""
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from . import backups, database_storage
from .library_browse import library_page, page_size
from .models import ArchiveEntry

TABS = {'archives': 'Archives', 'import': 'Import', 'storage': 'Storage', 'history': 'History'}
SCHEMAS = {'': 'All schemas', 'current': 'Current', 'upgrade': 'Upgrade required',
           'unsupported': 'Unsupported'}
OPERATIONS = {'backup': 'Backup', 'backup_import': 'Browser import',
              'backup_import_local': 'Server import', 'archive_scan': 'Directory scan',
              'restore': 'Restore'}


def archive_time(value):
    try:
        date = parse_datetime(value)
        return date if date and timezone.is_aware(date) else None
    except (TypeError, ValueError, OverflowError):
        return None


def archive_list(request, rows):
    query = request.GET.get('q', '').strip().lower()[:32]
    schema = request.GET.get('schema', '')
    if schema not in SCHEMAS:
        schema = ''
    oldest = request.GET.get('order') == 'oldest'
    filters = dict(tab='archives', q=query, schema=schema,
                   order='oldest' if oldest else 'newest',
                   size=page_size(request.GET) if 'size' in request.GET else 25)
    entries = rows.filter(available=True)
    if query:
        entries = entries.filter(name__contains=query)
    if schema == 'current':
        entries = entries.filter(details__schema=backups.SCHEMA)
    elif schema == 'upgrade':
        entries = entries.filter(details__schema__in=[s for s in backups.SUPPORTED_SCHEMAS if s != backups.SCHEMA])
    elif schema == 'unsupported':
        entries = entries.exclude(details__schema__in=backups.SUPPORTED_SCHEMAS)
    order = ('created', '-name') if oldest else ('-created', 'name')
    result = library_page(request, entries, order, filters)
    for row in result['page']:
        version = row.details.get('schema')
        row.compatibility = ('current' if version == backups.SCHEMA else
                             'upgrade' if version in backups.SUPPORTED_SCHEMAS else 'unsupported')
        row.timestamp = archive_time(row.created)
    return dict(result, filters=filters, schemas=SCHEMAS)


def indexed(marker):
    if not marker:
        return ArchiveEntry.objects.none()
    return ArchiveEntry.objects.filter(generation=marker.data['generation'])


OUTCOMES = {'queued': 'Queued', 'running': 'Running', 'succeeded': 'Succeeded',
            'failed': 'Failed', 'interrupted': 'Interrupted'}


def operation_list(request, history):
    kind = request.GET.get('kind', '')
    state = request.GET.get('state', '')
    if kind in OPERATIONS:
        history = history.filter(kind=kind)
    else:
        kind = ''
    if state in OUTCOMES:
        history = history.filter(state=state)
    else:
        state = ''
    filters = dict(tab='history', kind=kind, state=state, size=page_size(request.GET))
    result = library_page(request, history, ('-pk',), filters)
    for event in result['page']:
        event.label = OPERATIONS[event.kind]
    return dict(result, filters=filters, operations=OPERATIONS, outcomes=OUTCOMES)


def export_summary(history):
    """Only successful export events measure dump size. Keep unknown samples visible."""
    exports = list(history.filter(kind='backup', state='succeeded').order_by('-pk')[:12])
    sizes = []
    for event in exports:
        data = event.details.get('backup')
        event.dump_size = database_storage.byte_count(data, 'size') if isinstance(data, dict) else None
        if event.dump_size:
            sizes.append(event.dump_size)
    attempt = history.filter(kind='backup').order_by('-pk').first()
    failure = history.filter(kind='backup', state__in=('failed', 'interrupted')).order_by('-pk').first()
    return dict(latest_success=exports[0] if exports else None, latest_attempt=attempt,
                latest_failure=failure, exports=exports[::-1], largest=max(sizes, default=0))
