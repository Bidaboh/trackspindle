"""Private directory inventory. Only the serialized maintenance writer publishes generations."""
import hashlib
import logging
import os
import re
import uuid

from django.db import DatabaseError, connections, transaction

from . import archive_io, backups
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
    from .restore_dispatch import staff_allowed
    Control.objects.select_for_update().get(pk=1)
    if (actor is not None and not staff_allowed(actor)) or backups.busy():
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
        # A fresh installation can start without a backup directory. Its
        # first writer creates the folder, then a real scan must establish
        # the complete index (the new pair might not be the only one).
        with transaction.atomic():
            Control.objects.select_for_update().get(pk=1)
            if not MaintenanceEvent.objects.filter(kind='archive_scan',state__in=['queued','running']).exists():
                MaintenanceEvent.objects.create(kind='archive_scan',state='queued',
                    details={'phase':'Waiting to scan stored backups','after_storage':event.pk})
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
    # The claim and settings snapshot have committed. Even resolving roots
    # and advancing scandir can block on slow storage.
    connections.close_all()
    folder = backups.root(config)
    generation = uuid.uuid4()
    batch = []
    count = issues = 0
    with archive_io.private_directory(folder) as parent, os.scandir(parent) as files:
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
                try:
                    ArchiveEntry.objects.bulk_create(batch)
                    event.details.update(phase='Inspecting stored archives', examined=count, issues=issues)
                    event.save(update_fields=['details', 'updated_at'])
                finally:
                    connections.close_all()
                batch.clear()
        with archive_io.private_directory(folder) as current_folder:
            if not os.path.samestat(os.fstat(parent), os.fstat(current_folder)):
                raise ValueError('Backup directory changed during the scan. Rescan the directory.')
    if batch:
        ArchiveEntry.objects.bulk_create(batch)
    with transaction.atomic():
        if event.details.get('actor') is not None:
            backups.authorize_archive_write(event,config)
        Statistics.objects.update_or_create(pk=KEY, defaults={'data': {
            'scope': scope(config), 'generation': str(generation)}})
    connections.close_all()
    event.details.update(phase='Inventory complete', examined=count, issues=issues)
    # Only superseded cache rows are disposable. Never remove files or event history.
    old = ArchiveEntry.objects.exclude(generation=generation)
    while not stop.is_set():
        try:
            ids = list(old.values_list('pk', flat=True)[:1000])
            if not ids:
                break
            ArchiveEntry.objects.filter(pk__in=ids).delete()
        finally:
            connections.close_all()
    return True
