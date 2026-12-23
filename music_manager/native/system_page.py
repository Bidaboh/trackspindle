"""Staff System display projections. Only the mutation views grant permission."""
from django.db.models import Q
from . import bulk_cleanup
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
                   low=low, missing=missing, delays=delays, conflict=conflict,
                   outstanding=outstanding, blocked=blocked, cancel_blocked=cancel_blocked)
    if request.headers.get('X-System-Live') == '1':
        return context
    if tab == 'recovery':
        context['cover_installs'] = page(open_installs(), request, ('pk',), param='cover_cursor')
        filters = dict(tab=tab, size=page_size(request.GET), q=request.GET.get('q','').strip()[:160])
        if filters['q']:
            ops = ops.filter(destination__icontains=filters['q'])
        context.update(library_page(request, ops, ('-created_at','pk'), filters), **filters)
    if tab == 'cleanup':
        context.update(cleanup_table(request))
    return context


def cleanup_table(request):
    kind = request.GET.get('kind')
    if kind not in PATHS:
        kind = 'hold'
    term = request.GET.get('q', '').strip()[:160]
    filters = dict(tab='cleanup', kind=kind, size=page_size(request.GET), q=term)
    rows = bulk_cleanup.candidates(kind)
    if kind == 'metadata':
        rows = MaintenanceEvent.objects.filter(kind='metadata_stage', state__in=['staging','abandoned','recorded'])
        mode = request.GET.get('eligibility', '')
        if mode in ('candidate', 'inspect'):
            eligible = bulk_cleanup.candidates(kind).values('pk')
            rows = rows.filter(pk__in=eligible) if mode == 'candidate' else rows.exclude(pk__in=eligible)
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
