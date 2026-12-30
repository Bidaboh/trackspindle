"""Staff System display projections. Only the mutation views grant permission."""
import shutil
import tempfile
import threading
import time

from django.db.models import Q
from django.utils import timezone
from . import bulk_cleanup
from .configuration import ROLES
from .processing_display import processing_status
from .artwork import open_installs
from .library_browse import library_page, page_size
from .models import Control, FileOperation, Job, MaintenanceEvent
from .pagination import page

TABS = ('capacity', 'storage', 'providers', 'library', 'recovery', 'cleanup', 'logs')
PATHS = {
    'hold': ('relative_path',),
    'archive': ('destination', 'details__archive', 'details__archived'),
    'stage': ('details__stage',),
    'metadata': ('details__relative', 'details__workspace', 'details__root'),
}


# Advisory web display only. Never use these results for write admission.
# A stalled mount can occupy at most one reader per role per web process.
# Readers take no database connections and never hold the lock across I/O.
_space_lock = threading.Lock()
_samples = {}
_checking = {}
_REFRESH_SECONDS = 30
_EXPIRE_SECONDS = 60


def _sample(role, configured):
    sample = {'path': configured or '', 'error': 'Unavailable'}
    try:
        path = configured if configured is not None else tempfile.gettempdir()
        sample['path'] = path
        info = shutil.disk_usage(path)
        sample = {'path': path, 'free': info.free, 'total': info.total}
    except (OSError, ValueError):
        pass
    finally:
        with _space_lock:
            _samples[role] = (configured, time.monotonic(), {**sample, 'at': timezone.now()})
            _checking.pop(role, None)


def capacity(config, reserve):
    """Sample only while System is in use. A changed path invalidates the old reading."""
    paths = {role: config[key] for role, key in ROLES.items()}
    paths.update({'Conversion scratch': None, 'Backups': config['BACKUP_DIRECTORY_PATH']})
    disks = []
    with _space_lock:
        now = time.monotonic()
        for role, path in paths.items():
            previous, completed, sample = _samples.get(role, (None, 0, None))
            age = now - completed if previous == path and sample else float('inf')
            if age >= _REFRESH_SECONDS and role not in _checking:
                _checking[role] = now
                try:
                    threading.Thread(target=_sample, args=(role, path),
                                     name='system-space', daemon=True).start()
                except RuntimeError:
                    _checking.pop(role, None)
                    _samples[role] = (path, now, {'path': path or '', 'at': timezone.now(),
                                                  'error': 'Unavailable'})
            if age < _EXPIRE_SECONDS:
                disks.append({'role': role, **sample, 'low': 'free' in sample and sample['free'] <= reserve})
            else:
                pending = role in _checking and now - _checking[role] < 10
                status = {'pending': True} if pending else {'error': 'No recent sample'}
                disks.append({'role': role, 'path': path or '', **status})
    return disks


def overview(request, config, workers, stale, disks, providers, storage):
    ops = FileOperation.objects.filter(state__in=['pending', 'conflict'])
    conflict = ops.filter(state='conflict').exists()
    outstanding = conflict or ops.exists()
    control = Control.objects.filter(pk=1).first()
    paused = bool(control and control.paused)
    running = paused and Job.objects.filter(state='running').exists()
    runtime = {} if stale else storage.data.get('runtime', {})
    processing = processing_status(control, runtime.get('target'), running=running)
    write = config['MEDIA_WRITE_ENABLED']
    blocked = []
    if not write:
        blocked.append('Read-only media. Inspection remains available.')
    if not paused or running:
        blocked.append('Pause processing and let active jobs finish.')
    if MaintenanceEvent.objects.filter(state__in=['queued', 'running']).exclude(kind='permanent_reconcile').exists():
        blocked.append('Wait for active maintenance to finish.')
    cancel_blocked = list(blocked)
    if outstanding:
        blocked.append('Resolve pending or conflicting file operations first.')
    low = [d['role'] for d in disks if d.get('low')]
    missing = [d['role'] for d in disks if d.get('error')]
    pending = [d['role'] for d in disks if d.get('pending')]
    delays = [p['name'] for p in providers if p['cooldown'] and p['wait_until']]
    alerts = []
    if conflict:
        alerts.append(('recovery', 'File conflict. Inspect the associated job before cancelling an intent.'))
    if low:
        alerts.append(('storage', 'At or below the free space reserve · ' + ', '.join(low)))
    if missing:
        alerts.append(('storage', 'Space unavailable · ' + ', '.join(missing)))
    scratch = config['MAX_SCRATCH_MIB'] * 1024 * 1024
    if scratch and not stale and (storage.data.get('scratch') or 0) >= scratch:
        alerts.append(('storage', 'Scratch budget reached. New reservations may wait.'))
    if workers['stale']:
        alerts.append(('capacity', 'Overdue worker heartbeat. Check active jobs.'))
    if stale:
        alerts.append(('capacity', 'Supervisor sample missing or overdue.'))
    if delays:
        alerts.append(('providers', 'Provider delay · ' + ', '.join(delays)))
    tab = request.GET.get('tab')
    if tab not in TABS:
        tab = alerts[0][0] if alerts else 'capacity'
    context = dict(processing=processing, tab=tab, tabs=TABS, paused=paused, writable=write, alerts=alerts,
                   low=low, missing=missing, pending_space=pending, delays=delays, conflict=conflict,
                   outstanding=outstanding, blocked=blocked, cancel_blocked=cancel_blocked)
    if request.headers.get('X-System-Live') == '1':
        return context
    if tab == 'recovery':
        context['cover_installs'] = page(open_installs(), request, ('pk',), param='cover_cursor')
        filters = dict(tab=tab, size=page_size(request.GET), q=request.GET.get('q','').strip()[:160])
        if filters['q']:
            ops = ops.filter(destination__icontains=filters['q'])
        if not cancel_blocked and request.user.is_staff:
            ops=ops.select_related('job').defer('job__result','job__error')
        context.update(library_page(request, ops, ('-created_at','pk'), filters), **filters)
        if not cancel_blocked and request.user.is_staff:
            from .operation_recovery import intent_revision
            for op in context['page']:
                op.intent_revision=intent_revision(op,request.user.pk)
    if tab == 'cleanup':
        context.update(cleanup_table(request))
    return context


def cleanup_table(request):
    kind = request.GET.get('kind')
    if kind not in PATHS:
        kind = 'hold'
    term = request.GET.get('q', '').strip()[:160]
    filters = dict(tab='cleanup', kind=kind, size=page_size(request.GET), q=term)
    rows = bulk_cleanup.candidates(kind, include_protected=True)
    if kind in ('archive','stage','metadata'):
        from django.db.models import Exists, OuterRef
        if kind != 'archive':
            rows = MaintenanceEvent.objects.filter(kind='metadata_stage' if kind=='metadata' else 'publication_stage',
                state__in=['staging','abandoned','recorded'] if kind=='metadata' else ['staging','abandoned'])
        rows = rows.annotate(cleanup_candidate=Exists(bulk_cleanup.candidates(kind).filter(pk=OuterRef('pk'))))
        mode = request.GET.get('eligibility', '')
        if mode in ('candidate', 'inspect'):
            rows = rows.filter(cleanup_candidate=mode=='candidate')
            filters['eligibility'] = mode
    if term:
        match = Q()
        for field in PATHS[kind]:
            match |= Q(**{field+'__icontains': term})
        rows = rows.filter(match)
    order = ('pk',) if kind == 'hold' else ('-created_at','pk') if kind == 'archive' else ('-pk',)
    data = library_page(request, rows, order, filters)
    data.update(filters, categories=bulk_cleanup.LABELS, limit=bulk_cleanup.LIMIT)
    return data
