"""Paced operational estimates and authenticated worker management."""
from datetime import datetime, timedelta, timezone as datetime_zone
import os
from time import monotonic
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Count, F, Q
from django.http import JsonResponse, HttpResponseForbidden
from django.shortcuts import render, redirect
from django.utils import timezone
from django.views.decorators.http import require_safe, require_POST
from django.views.decorators.cache import never_cache
from .processing_display import processing_status
from .configuration import JOB_TYPES, WORKER_PROFILES, effective, validate
from .worker_scaling import INTERVAL
from .models import (Attempt, Control, Job, MaintenanceEvent, MetadataRequest,
                     Profile, Review, Setting, Statistics, Worker, Event, Location)
from . import queue, worker_runtime, live_status

SAMPLE_SIZE = 200


def duration(seconds):
    if seconds is None:
        return 'Not enough evidence'
    seconds = max(0, round(seconds))
    if seconds < 60:
        return f'{seconds}s'
    minutes = round(seconds / 60)
    if minutes < 60:
        return f'{minutes}m'
    hours, minutes = divmod(minutes, 60)
    if hours < 24:
        return f'{hours}h {minutes}m'
    days, hours = divmod(hours, 24)
    return f'{days}d {hours}h'


def timing(kind):
    # Select a bounded recent terminal job sample through the existing
    # finished/state indexes. Join only the corresponding final attempts.
    ids = list(Job.objects.filter(kind=kind, state__in=['succeeded','review','blocked','failed'],
        finished_at__isnull=False).order_by('-finished_at','pk').values_list('pk',flat=True)[:SAMPLE_SIZE])
    rows = Attempt.objects.filter(job_id__in=ids, number=F('job__attempts'),
        finished_at__isnull=False, outcome__in=['succeeded','review','blocked','failed']).values_list(
        'started_at','finished_at','outcome')
    times, successes = [], []
    for start, finish, outcome in rows:
        delta = (finish - start).total_seconds()
        if delta < 0:
            continue
        times.append(delta)
        if outcome == 'succeeded':
            successes.append(delta)
    def average(values):
        return sum(values) / len(values) if values else None
    return {'kind':kind,'name':JOB_TYPES[kind], 'samples':len(times), 'successes':len(successes),
            'mean':average(times),'success_mean':average(successes)}


def ready_count(config, now):
    # Retain the slower operations snapshot for existing consumers.
    qs = queue.ready_jobs(Control.objects.get(pk=1), now, config['PAUSED_JOB_TYPES'])
    return len(list(qs.values_list('pk',flat=True)[:max(1,config['NUMBER_OF_WORKERS'])]))


class Collector:
    def __init__(self):
        self.next_sample = 0
        self.timing = {}
        self.timing_cursor = 0
        self.last_catalog = 0
        self.catalog = {}
    def tick(self, config):
        if monotonic() < self.next_sample:
            return
        self.next_sample = monotonic() + 60
        now = timezone.now()
        # One sampled kind per tick, rather than repeatedly scanning every
        # attempt in a million-track catalog. History itself is never pruned.
        kinds = list(JOB_TYPES)
        kind = kinds[self.timing_cursor % len(kinds)]
        self.timing[kind] = timing(kind)
        self.timing_cursor += 1
        rows = list(queue.current_jobs().filter(state__in=['queued','running']).values('kind','state').annotate(
            count=Count('pk'), delayed=Count('pk',filter=Q(state='queued',available_at__gt=now))).order_by('kind','state'))
        if monotonic() >= self.last_catalog:
            from .duplicates import eligible
            duplicates = eligible(config).values('track_id').annotate(n=Count('asset_id',distinct=True)).filter(n__gt=1).count()
            self.catalog = {'catalog': Location.objects.filter(asset__isnull=False).count(), 'duplicates': duplicates}
            self.last_catalog = monotonic() + 600
        counts = {'queue': sum(row['count'] for row in rows),
                  'reviews': Review.objects.filter(state='pending').count(),
                  'requests': MetadataRequest.objects.filter(state__in=['queued','running']).count(),
                  'profiles': Profile.objects.count(),
                  'accounts': get_user_model().objects.count(), **self.catalog}
        Statistics.objects.update_or_create(pk='operations', defaults={'data': {
            'rows':rows,'timings':list(self.timing.values()),'counts':counts,
            'ready':ready_count(config,now),'paused_types':config['PAUSED_JOB_TYPES'],
            'adoption_failed':queue.current_jobs().filter(kind='adopt',blocking_adoption=True,state='failed').exists(),
            'adoption_pending':queue.current_jobs().filter(kind='adopt',blocking_adoption=True,state__in=['queued','running']).exists()}})


def readings():
    records = Statistics.objects.in_bulk(['operations','worker_storage','library'])
    ops = records.get('operations')
    storage = records.get('worker_storage')
    runtime = storage.data.get('runtime',{}) if storage and storage.refreshed_at >= timezone.now()-timedelta(seconds=45) else {}
    return ops, runtime, records.get('library')


def current_totals(ops):
    """Use the same current-job rows for badges and estimates, including new kinds."""
    if not ops or not isinstance(ops.data.get('rows'), list):
        return None
    return {state: sum(row['count'] for row in ops.data['rows'] if row['state'] == state)
            for state in ('queued', 'running')}


def summary(config, control=None, ops=None, runtime=None, *, read_missing=True):
    if control is None:control = Control.objects.get(pk=1)
    if read_missing and (ops is None or runtime is None):ops, runtime, _ = readings()
    fresh = bool(ops and ops.refreshed_at >= timezone.now()-timedelta(minutes=3))
    totals = current_totals(ops)
    counts_available = totals is not None
    counts = (ops.data if ops else {}).get('rows',[])
    timings = {v['kind']:v for v in (ops.data if ops else {}).get('timings',[])}
    paused = set(config['PAUSED_JOB_TYPES'].split(','))
    target = runtime.get('target') if runtime else (0 if config['NUMBER_OF_WORKERS']==0 else None)
    rows = []
    total = 0.
    unknown = 0
    queued = running = held = delayed = 0
    for kind, name in JOB_TYPES.items():
        t = timings.get(kind,{})
        q = sum(r['count'] for r in counts if r['kind']==kind and r['state']=='queued')
        a = sum(r['count'] for r in counts if r['kind']==kind and r['state']=='running')
        d = sum(r['delayed'] for r in counts if r['kind']==kind)
        queued += q; running += a; delayed += d
        held += q if kind in paused else 0
        # Active jobs count as a whole average, not a guessed percent-to-time.
        n = a + (0 if kind in paused else q)
        mean = t.get('mean')
        if n and (mean is None or t.get('samples',0)<3):
            unknown += n
        elif n:
            total += max(0,mean)*n
        rows.append({'kind':kind,'name':name,'queued':q,'running':a,'delayed':d,
            'paused':kind in paused,'counts_available':counts_available,'timing_available':kind in timings,
            'samples':t.get('samples',0),'successes':t.get('successes',0),
            'mean':duration(mean),'success_mean':duration(t.get('success_mean'))})
    gate = control.paused or not control.adoption_scanned or bool(control.adoption_error)
    reason = 'Approximate elapsed processing time at the current worker target; assumes similar work and steady concurrency.'
    eta = None
    if totals is not None:
        unknown += sum(totals.values()) - queued - running
        queued, running = totals['queued'], totals['running']
    if not fresh or not counts_available:
        reason = 'Waiting for a current queue sample.'
    elif not queued and not running:
        eta = 'No queued or running jobs'
        reason = 'Blocked, review and failed jobs require separate resolution.'
    elif gate or not target:
        reason = 'Processing paused, waiting for inventory, or no current worker slots.'
    elif held == queued and queued and not running:
        reason = 'All remaining queued job types are paused.'
    elif unknown:
        reason = f'Not enough timing evidence for {unknown} queued or running jobs.'
    elif held or delayed:
        reason = 'Excludes paused job types; retry delays and external waits may extend elapsed time.'
        eta = duration(total/max(1,target))
    else:
        eta = duration(total/max(1,target))
    # An unresolved adoption prerequisite can stop all other kinds.
    if not gate and ops and ops.data.get('adoption_failed'):
        eta = None; reason = 'Failed initial adoption must be resolved before the queue can finish.'
    elif not gate and 'adopt' in paused and ops and ops.data.get('adoption_pending'):
        eta = None; reason = 'Initial adoption is paused; other job types must wait.'
    return {'eta':eta,'reason':reason,'queued':queued,'running':running,'held':held,'delayed':delayed,
            'rows':rows,'sampled_at':ops.refreshed_at if ops else None,'fresh':fresh,'target':target,
            'counts_available':counts_available}


def worker_label(control, status, active):
    if control and control.setup_phase == 'ready' and not control.paused and active:
        return f'{status} · {active} working'
    return status


def navigation(request, ops, library, control, status, active):
    """Project only public counters and permitted staff totals from this page's samples."""
    status = worker_label(control, status, active)
    counts = dict(ops.data.get('counts',{})) if ops else {}
    totals = current_totals(ops)
    counts['queue'] = sum(totals.values()) if totals is not None else None
    if library:
        for key in ('artists','editions'):
            if key in library.data:counts['albums' if key=='editions' else key]=library.data[key]
    if not request.user.is_staff:
        counts.pop('accounts',None);counts.pop('requests',None)
    return {'status':status,'counts':counts,
            'stale':not ops or ops.refreshed_at < timezone.now()-timedelta(minutes=3)}


@login_required
@require_safe
def chrome(request):
    ops,runtime,library = readings()
    control = Control.objects.filter(pk=1).first()
    active = Worker.objects.filter(heartbeat__gte=timezone.now()-timedelta(seconds=queue.LEASE_SECONDS),state='working').count()
    data = navigation(request, ops, library, control, processing_status(control, runtime.get('target'))['label'], active)
    if request.GET.get('estimate') == '1' and control:
        from django.template.loader import render_to_string
        estimate = summary(effective(), control, ops, runtime, read_missing=False)
        data['estimate'] = render_to_string('native/queue_estimate.html', {'estimate':estimate}, request=request)
    resp = JsonResponse(data)
    resp['Cache-Control']='private, no-store'
    return resp


WORKER_SETTINGS = ('NUMBER_OF_WORKERS', 'ADAPTIVE_WORKERS', 'ADAPTIVE_WORKER_PROFILE', 'PAUSED_JOB_TYPES')


def manager_slots(runtime, now):
    slots = [{'id': key, **value} for key, value in sorted(runtime.get('slots', {}).items())]
    online = [slot['id'] for slot in slots if slot['online']]
    # One bounded lookup of current supervisor slot names; no history scans.
    assignments = {row['name']: row for row in Worker.objects.filter(
        name__in=online, heartbeat__gte=now-timedelta(seconds=queue.LEASE_SECONDS)
    ).exclude(state='offline').values('name', 'state', 'job_id', 'job__state', 'job__worker',
        'job__location__relative_path', 'job__edition__title',
        'job__enrichment_artist__name', 'job__enrichment_track__title')}
    for slot in slots:
        slot['busy_time'] = duration(slot['busy_seconds'])
        slot['online_time'] = duration(slot['online_seconds'])
        row = assignments.get(slot['id'], {})
        if not slot['online']:
            slot['status'] = 'Retired'
        elif (row.get('state') == 'working' and row.get('job__state') == 'running'
              and row.get('job__worker') == slot['id']):
            slot['status'] = 'Working'
            slot['job_id'] = row['job_id']
            slot['job_label'] = (row['job__enrichment_track__title'] or row['job__edition__title']
                or row['job__enrichment_artist__name'] or row['job__location__relative_path']
                or 'Processing details')
        elif row.get('state') == 'idle' and not row.get('job_id'):
            slot['status'] = 'Idle'
        else:
            slot['status'] = 'Online · assignment unknown'
    return [slot for slot in slots if slot['online']], [slot for slot in slots if not slot['online']]


@login_required
@require_safe
@never_cache
def manager(request):
    now = timezone.now()
    records = Statistics.objects.in_bulk(['operations', 'worker_storage', 'library'])
    ops, storage = records.get('operations'), records.get('worker_storage')
    runtime = storage.data.get('runtime', {}) if storage and storage.refreshed_at >= now-timedelta(seconds=45) else {}
    config = effective()
    control = Control.objects.get(pk=1)
    info = summary(config, control=control, ops=ops, runtime=runtime, read_missing=False)
    online, retired = manager_slots(runtime, now)
    saved = set(Setting.objects.filter(name__in=WORKER_SETTINGS).values_list('name', flat=True))
    sources = {name: 'Saved override' if name in saved else 'Environment' if name in os.environ else 'Default'
               for name in WORKER_SETTINGS}
    history = [{**entry, 'stamp':datetime.fromtimestamp(entry['at'],datetime_zone.utc)}
               for entry in runtime.get('history',[])]
    until = max(0, round(1000*(INTERVAL-(now-storage.refreshed_at).total_seconds()))) if runtime else 0
    context = {'profile':config['ADAPTIVE_WORKER_PROFILE'], 'profiles':WORKER_PROFILES.items(),
        'decisions':history, 'until_ms':min(until,INTERVAL*1000), 'section': 'workers', 'runtime': runtime, 'runtime_sampled_at': storage.refreshed_at if storage else None,
        'online_slots': online, 'retired_slots': retired, 'estimate': info,
        'max_workers': config['NUMBER_OF_WORKERS'], 'adaptive': config['ADAPTIVE_WORKERS'],
        'sources': sources, 'control': control,
        'processing': processing_status(control, runtime.get('target')),
        'adoption_paused': 'adopt' in config['PAUSED_JOB_TYPES'].split(','),
        'draining_slots': bool(runtime and (len(online) > runtime['target'] or runtime['busy'] > runtime['target'])),
        'policy_pending': bool(runtime and (runtime.get('maximum') != config['NUMBER_OF_WORKERS']
                           or runtime.get('adaptive') != config['ADAPTIVE_WORKERS']
                           or runtime.get('profile') != config['ADAPTIVE_WORKER_PROFILE']))}
    context['live_navigation'] = navigation(request, ops, records.get('library'), control,
        context['processing']['label'], runtime.get('busy'))
    if live_status.requested(request):
        fragments = [
            ('manager-metrics', 'native/worker_manager_metrics.html', context, None),
            ('manager-admission', 'native/worker_manager_admission.html', context, None),
            ('manager-resources', 'native/worker_manager_resources.html', context, None),
            ('manager-roster', 'native/worker_manager_roster.html', context, None),
            ('manager-timings', 'native/job_timings.html', context, None),
        ]
        fragments += [('manager-kind-'+row['kind'], 'native/worker_manager_kind.html',
                       {**context, 'row': row}, None) for row in info['rows']]
        return live_status.response(request, fragments, navigation=context['live_navigation'])
    context['notice'] = request.session.pop('worker_notice', None)
    return render(request, 'native/worker_manager.html', context)


@login_required
@require_POST
def set_concurrency(request):
    if not request.user.is_staff:
        return HttpResponseForbidden()
    action = request.POST.get('action')
    clear = {'clear_count':('NUMBER_OF_WORKERS','Worker count'),
             'clear_mode':('ADAPTIVE_WORKERS','Worker mode'),
             'clear_profile':('ADAPTIVE_WORKER_PROFILE','Scaling speed')}
    if action != 'save' and action not in clear:
        return HttpResponseForbidden()
    try:
        with transaction.atomic():
            Control.objects.select_for_update().get(pk=1)
            if MaintenanceEvent.objects.filter(kind='restore', state__in=['queued', 'running']).exists():
                raise ValidationError('Restore is queued or running')
            if action == 'save':
                values = {name: validate(name, request.POST.get(name, '')) for name in WORKER_SETTINGS[:2]}
                if 'ADAPTIVE_WORKER_PROFILE' in request.POST:
                    values['ADAPTIVE_WORKER_PROFILE'] = validate('ADAPTIVE_WORKER_PROFILE',
                                                               request.POST['ADAPTIVE_WORKER_PROFILE'])
                for name, value in values.items():
                    Setting.objects.update_or_create(pk=name, defaults={'value': value})
                message = 'Worker concurrency saved.'
            else:
                name, label = clear[action]
                Setting.objects.filter(pk=name).delete()
                message = label + ' override cleared.'
            values = effective()
            Event.objects.create(kind='worker_concurrency', message=message, data={
                'actor': request.user.pk, 'action': action, 'count': values['NUMBER_OF_WORKERS'],
                'adaptive': values['ADAPTIVE_WORKERS'], 'profile':values['ADAPTIVE_WORKER_PROFILE']})
        notice = {'ok': True, 'message': message + ' Active work drains normally; the supervisor applies the settings without a restart.'}
    except ValidationError as exc:
        notice = {'ok': False, 'message': '; '.join(exc.messages) + '. No changes saved.'}
    request.session['worker_notice'] = notice
    return redirect('workers')


@login_required
@require_POST
def set_types(request):
    if not request.user.is_staff:return HttpResponseForbidden()
    allowed = set(request.POST.getlist('allowed'))
    if not allowed.issubset(JOB_TYPES):return HttpResponseForbidden()
    paused = validate('PAUSED_JOB_TYPES',','.join(k for k in JOB_TYPES if k not in allowed))
    with transaction.atomic():
        Control.objects.select_for_update().get(pk=1)
        if MaintenanceEvent.objects.filter(kind='restore',state__in=['queued','running']).exists():
            return HttpResponseForbidden('Restore queued or running')
        Setting.objects.update_or_create(pk='PAUSED_JOB_TYPES',defaults={'value':paused})
        Event.objects.create(kind='worker_types',message='Allowed job types updated',data={'actor':request.user.pk,'paused':paused})
    request.session['worker_notice'] = {'ok': True, 'message': 'Allowed job types saved. Already claimed jobs finish normally.'}
    return redirect('workers')


@login_required
@require_safe
def estimate_view(request):
    return render(request,'native/queue_estimate.html',{'estimate':summary(effective())})
