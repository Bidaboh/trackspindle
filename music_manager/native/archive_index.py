"""Private directory inventory. Only the serialized maintenance writer publishes generations."""
import hashlib
import logging
import os
import re
import uuid

from django.db import DatabaseError, transaction

from . import backups
from .models import ArchiveEntry, Control, MaintenanceEvent, Statistics

KEY = 'archive_index'
PAIR = re.compile(r'([a-f0-9]{32})\.(json|dump)')
STAGE = re.compile(r'\.(?:mm-backup-|upgrade-)[A-Za-z0-9_-]+(?:\.dump)?')


def scope(config):
    return hashlib.sha256(os.fsencode(config['BACKUP_DIRECTORY_PATH'])).hexdigest()


def current(config):
    return Statistics.objects.filter(pk=KEY, data__scope=scope(config)).first()


@transaction.atomic
def request(actor=None):
    Control.objects.select_for_update().get(pk=1)
    if backups.busy():
        return False
    MaintenanceEvent.objects.create(kind='archive_scan', state='queued',
        details={'actor': actor, 'phase': 'Waiting to scan stored backups'})
    return True


def entry(generation, name, data=None, problem=''):
    if data is None:
        return ArchiveEntry(generation=generation, name=name, available=False, details={'problem': problem})
    details = {key: data.get(key) for key in ('id', 'schema', 'size', 'created_at')}
    return ArchiveEntry(generation=generation, name=name, available=True,
                        created=data['created_at'][:64], details=details)


def record(config, data, event):
    """A cache error must not turn a successfully stored pair into a failed import."""
    try:
        marker = current(config)
        if marker:
            row = entry(marker.data['generation'], data['id'], data)
            ArchiveEntry.objects.update_or_create(generation=row.generation, name=row.name,
                defaults={'created': row.created, 'details': row.details, 'available': True})
            return
    except DatabaseError:
        logging.getLogger(__name__).exception('Cannot update the backup directory index')
    event.details['index_warning'] = 'Backup stored. Rescan the directory to refresh the index.'


def inspect(config, folder, name, generation):
    if STAGE.fullmatch(name):
        return entry(generation, name, problem='Temporary file left in backup storage')
    match = PAIR.fullmatch(name)
    if not match:
        return
    identifier, suffix = match.groups()
    if suffix == 'dump':
        if not os.path.lexists(folder / (identifier + '.json')):
            return entry(generation, identifier, problem='Missing signed manifest')
        return
    if not os.path.lexists(folder / (identifier + '.dump')):
        return entry(generation, identifier, problem='Missing archive')
    try:
        _, data = backups.verify(config, identifier, full=False)
    except (OSError, ValueError):
        return entry(generation, identifier, problem='Check permissions, signature, manifest and archive size')
    return entry(generation, identifier, data)


def scan(config, event, stop):
    folder = backups.root(config)
    generation = uuid.uuid4()
    batch = []
    count = issues = 0
    with os.scandir(folder) as files:
        for item in files:
            if stop.is_set():
                return False
            row = inspect(config, folder, item.name, generation)
            if row is None:
                continue
            batch.append(row)
            count += 1
            issues += int(not row.available)
            if len(batch) >= 200:
                ArchiveEntry.objects.bulk_create(batch)
                batch.clear()
                event.details.update(phase='Inspecting stored archives', examined=count, issues=issues)
                event.save(update_fields=['details', 'updated_at'])
    if batch:
        ArchiveEntry.objects.bulk_create(batch)
    Statistics.objects.update_or_create(pk=KEY, defaults={'data': {
        'scope': scope(config), 'generation': str(generation)}})
    event.details.update(phase='Inventory complete', examined=count, issues=issues)
    # Only superseded cache rows are disposable. Never remove files or event history.
    old = ArchiveEntry.objects.exclude(generation=generation)
    while not stop.is_set():
        ids = list(old.values_list('pk', flat=True)[:1000])
        if not ids:
            break
        ArchiveEntry.objects.filter(pk__in=ids).delete()
    return True
