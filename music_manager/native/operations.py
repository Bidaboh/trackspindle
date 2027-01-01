"""Paced operational estimates and authenticated worker management."""
from datetime import datetime, timedelta, timezone as datetime_zone
import json
import os
from time import monotonic
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.core import signing
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Count, F, Q
from django.http import JsonResponse, HttpResponseForbidden
from django.shortcuts import render, redirect
from django.utils import timezone
from django.utils.crypto import constant_time_compare
from django.views.decorators.http import require_safe, require_POST
from django.views.decorators.cache import never_cache
from .processing_display import job_policy, processing_status
from .configuration import DEFAULTS, JOB_TYPES, WORKER_PROFILES, effective, resolve, validate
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
    # Keep the predicate and tie-breaker aligned with native_job_timing_sample.
    # The general history indexes sort by creation time before ID and do
    # not lead with kind. Join only the corresponding final attempts.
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


def ready_count(config, now, target):
    # Count a bounded SQL subquery. The requested maximum can be much
    # larger than this supervisor can admit, even in fixed worker mode.
    if target is None or target<=0:
        return 0
    qs = queue.ready_jobs(Control.objects.get(pk=1), now, config)
    return qs.order_by()[:target].count()


def provider_counts():
    # Compute once per operations sample, never per browser poll. A review
    # affected by both services contributes once to each provider.
    from .reconsider import interrupted
    from .providers import RECOVERY_PROVIDERS
    pending = Review.objects.filter(state='pending', job__state='review',
                                    job__step='identity_review', job__kind__in=['raw','adopt']).aggregate(
        **{key:Count('pk', filter=interrupted(key)) for key in RECOVERY_PROVIDERS})
    waiting = queue.current_jobs().filter(state='queued', step='waiting_for_provider').aggregate(
        **{key:Count('pk', filter=Q(result__waiting_provider=key)) for key in RECOVERY_PROVIDERS})
    return {key:dict(pending=pending[key], waiting=waiting[key]) for key in RECOVERY_PROVIDERS}


def provider_notices(ops):
    from .models import ProviderLimit
    from .providers import RECOVERY_PROVIDERS, NAMES
    from django.utils.dateparse import parse_datetime
    from django.utils.formats import date_format
    counts = ops.data.get('provider_counts', {}) if ops else {}
    limits = ProviderLimit.objects.in_bulk(RECOVERY_PROVIDERS)
    for key in RECOVERY_PROVIDERS:
        circuit = (limits[key].health.get('circuit') or {}) if key in limits else {}
        active = circuit.get('open_until')
        sample = counts.get(key, {})
        if not active and not sample.get('pending') and not sample.get('waiting'):
            continue
        title = NAMES[key] + (' · Lookups paused' if active else ' · Earlier interruptions')
        credential = active and key=='acoustid' and circuit.get('category') in ('user_key_required','authentication')
        message = ''
        if credential:
            message = ('AcoustID requires a user key.' if circuit['category']=='user_key_required'
                       else 'Check the AcoustID application and user keys.')
        elif active:
            message = 'Workers can continue with independent evidence.'
        else:
            message = 'Check provider access before retrying affected reviews.'
        if active:
            try:
                deadline = parse_datetime(active)
            except (TypeError, ValueError, OverflowError):
                deadline = None
            if deadline and timezone.is_aware(deadline) and deadline > timezone.now():
                when = date_format(timezone.localtime(deadline), 'SHORT_DATETIME_FORMAT')
                message += ' Next lookup eligible from ' + when + '.'
            else:
                message += ' The next lookup can check for recovery.'
        detail = 'Waiting for the next count sample.'
        if sample:
            when = date_format(timezone.localtime(ops.refreshed_at), 'SHORT_DATETIME_FORMAT')
            detail = f"{sample['waiting']} waiting · {sample['pending']} pending reviews with interrupted lookups · Counted {when}"
        yield dict(title=title, message=message, detail=detail, credential=credential,
                   pending=sample.get('pending'), tone='warning' if active else 'info', key=key)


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
        storage=Statistics.objects.filter(pk='worker_storage',
            refreshed_at__gte=timezone.now()-timedelta(seconds=45)).values_list('data__runtime',flat=True).first() or {}
        requested=config['NUMBER_OF_WORKERS']
        actual=storage.get('target')
        target=min(requested,actual) if type(actual) is int and actual>=0 else None
        Statistics.objects.update_or_create(pk='operations', defaults={'data': {
            'rows':rows,'timings':list(self.timing.values()),'counts':counts,
            'provider_counts':provider_counts(),
            'ready':ready_count(config,now,target),'paused_types':config['PAUSED_JOB_TYPES'],
            'requested_workers':requested,'worker_target':target,'busy_workers':storage.get('busy'),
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
    observed = runtime.get('target') if runtime else None
    target = min(observed, config['NUMBER_OF_WORKERS']) if observed is not None else None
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
    elif not gate and target is None:
        reason = 'Waiting for a current supervisor sample to estimate worker capacity.'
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
    # Live activity can change between operations samples. Bind the displayed
    # estimate to the full mix of current jobs, not only the queue total.
    workload = json.dumps([ops.refreshed_at.isoformat(), queued, running,
                           [[r['kind'], r['queued'], r['running']] for r in rows]]) if counts_available else ''
    return {'eta':eta,'reason':reason,'workload':workload,'queued':queued,'running':running,'held':held,'delayed':delayed,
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
WORKER_GROUPS = {'concurrency': WORKER_SETTINGS[:3], 'types': WORKER_SETTINGS[3:]}
CLEAR_ACTIONS = {'clear_count': ('NUMBER_OF_WORKERS', 'Worker count'),
                 'clear_mode': ('ADAPTIVE_WORKERS', 'Worker mode'),
                 'clear_profile': ('ADAPTIVE_WORKER_PROFILE', 'Scaling speed'),
                 'clear_types': ('PAUSED_JOB_TYPES', 'Allowed job types')}


class StaleWorkerDraft(Exception):
    pass


def worker_settings():
    # Displayed values, sources and revisions must describe one DB observation.
    saved = Setting.objects.filter(name__in=DEFAULTS).in_bulk()
    return resolve({name: row.value for name, row in saved.items()}, tolerate_invalid_limits=True), saved


def worker_fallback(name):
    return validate(name, os.environ.get(name, DEFAULTS[name]))


def fallback_label(name):
    try:
        value = worker_fallback(name)
    except ValidationError:
        return 'Invalid environment setting. Correct it before clearing.'
    if name == 'PAUSED_JOB_TYPES':
        return ', '.join(label for key, label in JOB_TYPES.items() if key not in value.split(',')) or 'None'
    if name == 'ADAPTIVE_WORKERS':
        return 'Adaptive' if value else 'Manual'
    if name == 'ADAPTIVE_WORKER_PROFILE':
        return WORKER_PROFILES[value]
    return str(value)


def worker_revision(request, group, config, saved, *, conflict=False):
    # Bind only the submitted group. Include hidden fallbacks even when an
    # override currently masks them. Never send raw environment values to HTML.
    state = []
    for name in WORKER_GROUPS[group]:
        row = saved.get(name)
        state.append([name, row.updated_at.isoformat() if row else None,
                      row.value if row else None, config[name], os.environ.get(name), DEFAULTS[name]])
    choices = list(JOB_TYPES if group == 'types' else WORKER_PROFILES)
    payload = json.dumps([str(request.user.pk), request.session.session_key, group, state, choices, conflict],
                         sort_keys=True, separators=(',', ':'))
    return signing.Signer(salt='native.worker-settings').signature(payload)


def check_worker_revision(request, group):
    # Caller holds Control through the restore check and the eventual writes.
    config, saved = worker_settings()
    token = request.POST.get('revision', '')
    if constant_time_compare(token, worker_revision(request, group, config, saved)):
        return
    if request.POST.get('reviewed') == 'yes' and constant_time_compare(
            token, worker_revision(request, group, config, saved, conflict=True)):
        return
    raise StaleWorkerDraft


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
    return manager_page(request)


def manager_page(request, conflict=None):
    now = timezone.now()
    records = Statistics.objects.in_bulk(['operations', 'worker_storage', 'library','discovery_health'])
    ops, storage = records.get('operations'), records.get('worker_storage')
    runtime = storage.data.get('runtime', {}) if storage and storage.refreshed_at >= now-timedelta(seconds=45) else {}
    config, saved = worker_settings()
    control = Control.objects.get(pk=1)
    info = summary(config, control=control, ops=ops, runtime=runtime, read_missing=False)
    online, retired = manager_slots(runtime, now)
    sources = {name: 'Saved override' if name in saved else 'Environment' if name in os.environ else 'Default'
               for name in WORKER_SETTINGS}
    history = [{**entry, 'stamp':datetime.fromtimestamp(entry['at'],datetime_zone.utc)}
               for entry in runtime.get('history',[])]
    until = max(0, round(1000*(INTERVAL-(now-storage.refreshed_at).total_seconds()))) if runtime else 0
    context = {'discovery_health':records.get('discovery_health'), 'profile':config['ADAPTIVE_WORKER_PROFILE'], 'profiles':WORKER_PROFILES.items(),
        'decisions':history, 'until_ms':min(until,INTERVAL*1000), 'section': 'workers', 'runtime': runtime, 'runtime_sampled_at': storage.refreshed_at if storage else None,
        'online_slots': online, 'retired_slots': retired, 'estimate': info,
        'max_workers': config['NUMBER_OF_WORKERS'], 'adaptive': config['ADAPTIVE_WORKERS'],
        'sources': sources, 'control': control,
        'processing': processing_status(control, runtime.get('target')),
        'job_policy': job_policy(config),
        'draining_slots': bool(runtime and (len(online) > runtime['target'] or runtime['busy'] > runtime['target'])),
        'policy_pending': bool(runtime and (runtime.get('maximum') != config['NUMBER_OF_WORKERS']
                           or runtime.get('adaptive') != config['ADAPTIVE_WORKERS']
                           or runtime.get('profile') != config['ADAPTIVE_WORKER_PROFILE']))}
    context['live_navigation'] = navigation(request, ops, records.get('library'), control,
        context['processing']['label'], runtime.get('busy'))
    if not conflict and live_status.requested(request):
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
    context['notice'] = None if conflict else request.session.pop('worker_notice', None)
    if request.user.is_staff:
        context['fallbacks'] = {name: fallback_label(name) for name in WORKER_SETTINGS}
        context['revisions'] = {group: worker_revision(request, group, config, saved, conflict=group == conflict)
                                for group in WORKER_GROUPS}
        # Keep attempted edits separate from the effective metrics and badges.
        draft = request.POST if conflict == 'concurrency' else {}
        context['draft'] = {
            'count': draft.get('NUMBER_OF_WORKERS', str(config['NUMBER_OF_WORKERS'])),
            'adaptive': draft.get('ADAPTIVE_WORKERS', str(config['ADAPTIVE_WORKERS'])).lower() == 'true',
            'profile': draft.get('ADAPTIVE_WORKER_PROFILE', config['ADAPTIVE_WORKER_PROFILE']),
        }
        selected = set(request.POST.getlist('allowed')) if conflict == 'types' else None
        for row in info['rows']:
            row['selected'] = row['kind'] in selected if selected is not None else not row['paused']
        context['conflict'] = conflict
        if conflict and request.POST.get('action') in CLEAR_ACTIONS:
            context['attempted_clear'] = CLEAR_ACTIONS[request.POST['action']][1]
    return render(request, 'native/worker_manager.html', context, status=409 if conflict else 200)


@login_required
@require_POST
@never_cache
def set_concurrency(request):
    from .first_setup import active_actor
    if not request.user.is_staff:
        return HttpResponseForbidden()
    action = request.POST.get('action')
    if action != 'save' and (action not in CLEAR_ACTIONS or CLEAR_ACTIONS[action][0] not in WORKER_GROUPS['concurrency']):
        return HttpResponseForbidden()
    try:
        with transaction.atomic():
            Control.objects.select_for_update().get(pk=1)
            if not active_actor(request):
                return HttpResponseForbidden('Active staff access is required.')
            if MaintenanceEvent.objects.filter(kind='restore', state__in=['queued', 'running']).exists():
                raise ValidationError('Restore is queued or running')
            check_worker_revision(request, 'concurrency')
            if action == 'save':
                values = {name: validate(name, request.POST.get(name, '')) for name in WORKER_GROUPS['concurrency']}
                for name, value in values.items():
                    Setting.objects.update_or_create(pk=name, defaults={'value': value})
                message = 'Worker concurrency saved.'
            else:
                name, label = CLEAR_ACTIONS[action]
                worker_fallback(name)
                Setting.objects.filter(pk=name).delete()
                message = label + ' override cleared.'
            values = effective()
            Event.objects.create(kind='worker_concurrency', message=message, data={
                'actor': request.user.pk, 'action': action, 'count': values['NUMBER_OF_WORKERS'],
                'adaptive': values['ADAPTIVE_WORKERS'], 'profile':values['ADAPTIVE_WORKER_PROFILE']})
        notice = {'ok': True, 'message': message + ' Active work drains normally; the supervisor applies the settings without a restart.'}
    except StaleWorkerDraft:
        return manager_page(request, 'concurrency')
    except ValidationError as exc:
        notice = {'ok': False, 'message': '; '.join(exc.messages) + '. No changes saved.'}
    request.session['worker_notice'] = notice
    return redirect('workers')


@login_required
@require_POST
@never_cache
def set_types(request):
    from .first_setup import active_actor
    if not request.user.is_staff:return HttpResponseForbidden()
    action = request.POST.get('action', 'save')
    if action not in ('save', 'clear_types'):
        return HttpResponseForbidden()
    allowed = set(request.POST.getlist('allowed'))
    name = 'PAUSED_JOB_TYPES'
    try:
        with transaction.atomic():
            Control.objects.select_for_update().get(pk=1)
            if not active_actor(request):
                return HttpResponseForbidden('Active staff access is required.')
            if MaintenanceEvent.objects.filter(kind='restore',state__in=['queued','running']).exists():
                return HttpResponseForbidden('Restore queued or running')
            check_worker_revision(request, 'types')
            if not allowed.issubset(JOB_TYPES):
                return HttpResponseForbidden()
            if action == 'clear_types':
                paused = worker_fallback(name)
                Setting.objects.filter(pk=name).delete()
                message = 'Allowed job types override cleared.'
            else:
                paused = validate(name, ','.join(k for k in JOB_TYPES if k not in allowed))
                Setting.objects.update_or_create(pk=name, defaults={'value':paused})
                message = 'Allowed job types saved.'
            Event.objects.create(kind='worker_types', message=message,
                                 data={'actor':request.user.pk,'paused':paused,'action':action})
        notice = {'ok': True, 'message': message + ' Already claimed jobs finish normally.'}
    except StaleWorkerDraft:
        return manager_page(request, 'types')
    except ValidationError as exc:
        notice = {'ok': False, 'message': ' '.join(exc.messages) + '. No changes saved.'}
    request.session['worker_notice'] = notice
    return redirect('workers')


@login_required
@require_safe
def estimate_view(request):
    return render(request,'native/queue_estimate.html',{'estimate':summary(effective())})
