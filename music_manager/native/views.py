from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.cache import never_cache
from . import provider_keys
from zoneinfo import ZoneInfo
from pathlib import Path
from django.contrib.auth.decorators import login_required
from . import acoustid
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db import connection, transaction
from django.http import Http404, JsonResponse, HttpResponseForbidden, HttpResponse
from django.shortcuts import render, redirect, get_object_or_404
from django.utils import timezone
from django.views.decorators.http import require_POST, require_safe
from django.urls import reverse
from .configuration import DEFAULTS, EDITABLE, effective, validate
from .models import AudioAsset, Control, Event, Job, Location, Setting, Worker
from .queue import LEASE_SECONDS, blocked_scratch_adoption, current_jobs, explain_waits, show_activity
from .queue_browse import RETRY_STATES, retry_blocker
from .pagination import page as keyset_page
from . import live_status, recovery
from .confirmations import problem as confirmation_problem

def display_timezone(get_response):
    def middleware(request):
        try:
            # Only this exact route may bypass the database-backed restore
            # gate. LogoutView still requires CSRF and accepts POST to sign out.
            if request.method == 'POST' and request.path == reverse('logout'):
                return get_response(request)
            marker = request.headers.get('X-TrackSpindle-Page')
            live = marker is not None or (request.method in ('GET', 'HEAD') and (
                request.path_info in ('/workers/counts/', '/workers/chrome/')
                or any(header in request.headers for header in
                       ('X-Trackloom-Live', 'X-System-Live', 'X-Database-Poll', 'HX-Request'))))
            if live:
                from django.utils.crypto import constant_time_compare
                from .templatetags.orientation import page_generation
                current = page_generation(request.user, request.session.session_key)
                if not current or not marker or not constant_time_compare(marker, current):
                    return HttpResponse('Session changed. Open a new page.', status=409,
                        headers={'X-TrackSpindle-Page':'changed', 'Cache-Control':'private, no-store'})
            if request.path!='/healthz/' and not (request.method in ('GET','HEAD') and request.path=='/workers/counts/'):
                import os
                saved=Setting.objects.filter(pk='TIMEZONE').values_list('value',flat=True).first()
                timezone.activate(ZoneInfo(validate('TIMEZONE',saved if saved is not None else os.environ.get('TIMEZONE',DEFAULTS['TIMEZONE']))))
                if request.method not in ('GET','HEAD','OPTIONS','TRACE'):
                    from .models import MaintenanceEvent
                    if (request.path not in ('/login/', '/database/reset/') and
                            MaintenanceEvent.objects.filter(kind='erase',state__in=['queued','running','held']).exists()):
                        return HttpResponse('Reset maintenance active. Review Database reset before making changes.',status=503)
                    if MaintenanceEvent.objects.filter(kind='restore',state__in=['queued','running']).exists():
                        return HttpResponse('Database restore queued or running; changes are temporarily disabled',status=503)
            response = get_response(request)
            if live:
                response['X-TrackSpindle-Page'] = current
                response['Cache-Control'] = 'private, no-store'
            return response
        finally:
            timezone.deactivate()
    return middleware

def health(request):
    from django.db import DatabaseError
    try:
        if not Control.objects.filter(pk=1).exists():return JsonResponse({'status':'starting'},status=503)
    except DatabaseError:return JsonResponse({'status':'database unavailable'},status=503)
    return JsonResponse({'status':'ready'})

# Five-second refreshes need display labels and queue gates, never full
# job evidence, observed tags or edition/artist provenance.
JOB_LABELS=('location__relative_path','edition__title','enrichment_artist__name','enrichment_track__title')


def _processing_revision(request, row):
    from django.core.signing import Signer
    state = (request.user.pk, request.session.session_key, row.setup_phase,
             row.paused, row.pause_revision)
    return Signer(salt='native.processing.transition').signature(repr(state))


@login_required
def dashboard(request):
    control = Control.objects.get(pk=1)
    from datetime import timedelta
    workers = Worker.objects.filter(heartbeat__gte=timezone.now()-timedelta(seconds=LEASE_SECONDS)).exclude(state='offline').select_related(
        'job__location','job__edition','job__enrichment_artist','job__enrichment_track'
    ).only('name','heartbeat','state','job__state','job__step','job__progress','job__attempts',
           *('job__'+field for field in JOB_LABELS)).order_by('name')
    config=effective()
    from . import operations, worker_runtime, processing_display
    workers = list(workers)
    for worker in workers:worker.display_name=worker_runtime.display_name(worker.name)
    show_activity(worker.job for worker in workers)
    ops, runtime, snapshot = operations.readings()
    estimate = operations.summary(config,control,ops,runtime,read_missing=False)
    active=control.paused and Job.objects.filter(state='running').exists()
    adoption_pending = processing_display.initial_adoption_pending(control)
    processing = processing_display.processing_status(
        control, runtime.get('target'), running=active, adoption_pending=adoption_pending)
    from .models import Statistics
    readings = Statistics.objects.in_bulk(['discovery_health'] if control.adoption_scanned else ['discovery_health','permanent_inventory'])
    from .models import MaintenanceEvent
    scan=MaintenanceEvent.objects.filter(kind='permanent_reconcile').order_by('-pk').first()
    # Job cards use the completed, paced library snapshot. A missing or older
    # snapshot without job counts is not the same as a zero-job library.
    job_rows = snapshot.data.get('jobs') if snapshot else None
    jobs_available = isinstance(job_rows, list)
    counts = {row['state']: row['count'] for row in job_rows} if jobs_available else {}
    primary_states = (
        ('review', 'Review', 'warning'), ('blocked', 'Blocked', 'warning'),
        ('failed', 'Failed', 'danger'), ('succeeded', 'Succeeded', 'good'),
    )
    primary_keys = {'queued', 'running'} | {state for state, _, _ in primary_states}
    job_cards = [{'state': state, 'label': label, 'tone': tone, 'count': counts.get(state, 0)}
                 for state, label, tone in primary_states]
    other_states = [{'state': state, 'count': count} for state, count in sorted(counts.items())
                    if state not in primary_keys and state != 'cancelled']
    snapshot_delayed = jobs_available and (
        timezone.now() - snapshot.refreshed_at > timedelta(seconds=config['STATISTICS_REFRESH_SECONDS']))
    assigned_workers = [worker for worker in workers if worker.job_id]
    unassigned_workers = [worker for worker in workers if not worker.job_id]
    context = {'control': control, 'workers': workers,
        'assigned_workers': assigned_workers, 'unassigned_workers': unassigned_workers,
        'recurring': recovery.recurring(snapshot.data) if snapshot else None,
        'live_navigation': operations.navigation(request, ops, snapshot, control, processing['label'],
            sum(worker.state == 'working' for worker in workers)),
        'invalid_statistics_interval': config.get('invalid_statistics_interval'),
        'provider_notices': operations.provider_notices(ops),
        'dashboard_jobs_available': jobs_available, 'dashboard_jobs_delayed': snapshot_delayed,
        'dashboard_job_states': job_cards, 'dashboard_other_states': other_states,
        'dashboard_job_total': sum(counts.values()), 'dashboard_cancelled': counts.get('cancelled', 0),
        'adoption_pending': adoption_pending, 'processing': processing,
        'job_policy': processing_display.job_policy(config),
        'worker_target': runtime.get('target'),
        'processing_revision': _processing_revision(request, control),
        'section': 'dashboard','estimate':estimate,'runtime':runtime,'inventory':readings.get('permanent_inventory'),'discovery_health':readings.get('discovery_health'),'online_scan':scan,'writes':config['MEDIA_WRITE_ENABLED'],'worker_ceiling':config['NUMBER_OF_WORKERS'],'adaptive_workers':config['ADAPTIVE_WORKERS'],'active_jobs':active,'automatic_publication':config['AUTOMATIC_ALBUM_COMPLETION'],'stats':snapshot.data if snapshot else {},'stats_time':snapshot.refreshed_at if snapshot else None}
    if live_status.requested(request):
        return live_status.response(request, [(name, f'native/live_dashboard_{name}.html', context, None)
            for name in ('processing','estimate','overview','workers','inventory')], navigation=context['live_navigation'])
    if request.user.is_staff:
        context['processing_receipt'] = request.session.pop('processing_receipt', '')
    return render(request, 'native/dashboard.html', context)

@transaction.non_atomic_requests
@login_required
@require_safe
@never_cache
def jobs(request):
    from django.http import QueryDict
    from . import queue_browse as browse, operations
    from .configuration import JOB_TYPES
    from .logfiles import diagnostic, flac_damage_likely
    from .job_outcomes import describe
    from urllib.parse import urlencode
    scope = browse.filters(request.GET)
    queue_return = browse.url_params(scope,request.GET)
    qs = browse.matching(scope, Job.objects.select_related(
        'location','edition','enrichment_artist','enrichment_track').only(
        'id','kind','state','step','progress','priority','created_at','finished_at','available_at',
        'updated_at','attempts','blocking_adoption','error',*JOB_LABELS))
    order = browse.ORDERS[scope['sort']]
    history = qs.exclude(state='running') if not scope['state'] else qs
    params = QueryDict(browse.url_params(scope, request.GET))
    def history_page():
        return keyset_page(history, request, order, size=scope['size'], nullable=('finished_at',),
                           numbered=True, query_params=params)

    # A claim or finish between the two reads must move the row on the next
    # refresh only. Materialize both lists and close the snapshot before
    # calculating hints, sampling counts or rendering any fragments.
    if scope['state']:
        pinned = {}
        page = history_page()
    else:
        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
            pinned = {job.pk:job for job in qs.filter(state='running').order_by(*order)}
            page = history_page()
    # The initial table and live fragments share the same unique DOM keys.
    running = list(pinned.values())
    page.object_list = list({job.pk:job for job in page if job.pk not in pinned}.values())
    jobs = [*running,*page]
    explain_waits(jobs)
    live = live_status.requested(request)
    if request.user.is_staff:
        signer = browse.checkbox_signer(request.user.pk)
        candidates = [j for j in page if j.state in RETRY_STATES]
        retryable = set(browse.retryable_jobs().filter(pk__in=[j.pk for j in candidates])
                        .values_list('pk', 'state', 'updated_at'))
        for job in candidates:
            if (job.pk, job.state, job.updated_at) in retryable:
                job.retry_choice = signer.sign_object(browse.version(job))
    for job in jobs:
        job.kind_label = JOB_TYPES.get(job.kind, job.kind.replace('_',' ').capitalize())
        job.priority_label = {-10:'Low', 0:'Normal', 5:'High', 10:'Urgent'}.get(job.priority, str(job.priority))
        # Use allowlisted or fixed explanations only; no free-form provider
        # or command text in the frequently refreshed queue.
        outcome=describe(job.state,job.step,job.error,kind=job.kind)
        job.protected_outcome = bool(outcome and job.step in recovery.PROTECTED)
        if outcome:
            job.queue_reason=outcome.title
        elif job.state in ('failed','blocked','review','cancelled'):
            if flac_damage_likely(job.error):
                job.queue_reason = 'Decoder reported structural FLAC errors'
            elif job.state == 'review':
                job.queue_reason = 'Review decision required'
            elif job.state == 'cancelled':
                job.queue_reason = 'Cancelled; media and history preserved'
            elif job.error:
                reason = diagnostic(job.error)
                job.queue_reason = reason.splitlines()[0][:180] if reason else 'Open details for the recorded reason'
            else:
                job.queue_reason = 'Open details for the recorded reason'
    stats = browse.count_sample(request, scope, history, len(running), live)
    nearby = [{'number':number,'url':url} for number,url in page.nearby
              if number == page.number or stats['pages'] is None or number <= stats['pages']
              or number == page.number+1 and page.next_url]
    filters = [{'value': state, 'label': state.capitalize() if state else 'All states',
                'selected': state == scope['state'], 'url': '?'+urlencode({**scope,'state':state})}
               for state in ('',*browse.STATES)]
    context = {'page':page, 'running':running, 'query':scope['q'], **scope,
        'recovery_groups': recovery.visible_groups(jobs), 'state_filters':filters, 'job_types':JOB_TYPES, 'sizes':browse.SIZES,
        'sample':stats, 'nearby':nearby, 'numbered_pager':True,
        'clear_url':'?'+urlencode({**scope,'q':'','state':'','kind':''}),
        'recount_url':'?'+browse.url_params(scope, request.GET)+'&recount=1',
        'cursor':request.GET.get('cursor',''), 'queue_return':queue_return, 'section':'queue',
        'notice':'' if live else request.session.pop('queue_notice','')}
    if live:
        fragments = [('job-'+str(job.pk), 'native/live_job_row.html', {**context,'job':job}, None) for job in jobs]
        if not fragments:
            fragments = [('empty','native/queue_empty.html',context,None)]
        fragments.append(('pager','native/queue_pager.html',context,None))
        return live_status.response(request, fragments)
    context['estimate'] = operations.summary(effective())
    return render(request,'native/jobs.html',context)


def _json_digest(field):
    # PostgreSQL's built-in digest keeps target lists and operation details
    # out of the live detail query results and rendered forms.
    from django.db.models import Func, TextField
    return Func(field, template="encode(sha256(convert_to((%(expressions)s)::text, 'UTF8')), 'hex')",
                output_field=TextField())


def _action_jobs():
    from django.db.models import F
    return Job.objects.annotate(detail_track=F('result__track_id'),
        action_asset=F('result__asset_id'), action_request=F('result__request_id'),
        action_targets=_json_digest('result__targets'))


def _action_versions(request, job, *, allowed=True, lock=False):
    """One snapshot for both the action hints and the signed form revisions."""
    import hashlib
    import json
    from django.core.signing import Signer
    from .models import FileOperation
    intents=FileOperation.objects.filter(job=job,state__in=('pending','conflict')).order_by('pk')
    if lock:
        intents=intents.select_for_update()
    if not allowed or job.state not in ('queued','failed','blocked','cancelled'):
        states=set(intents.values_list('state',flat=True))
        return 'pending' in states, 'conflict' in states, {}
    operations=intents.values_list('state','pk','updated_at','resource_key','expected_sha256',
                                   'source','destination',_json_digest('details'))
    states=set()
    digest=hashlib.sha256()
    for operation in operations.iterator():
        states.add(operation[0])
        digest.update(json.dumps(operation,default=str,separators=(',',':')).encode())
    snapshot=json.dumps([
        request.user.pk,request.session.session_key,job.pk,job.kind,job.state,job.step,
        job.updated_at.isoformat(),job.attempts,job.retry_baseline,job.priority,job.blocking_adoption,
        job.location_id,job.generation,job.signature,job.edition_id,job.enrichment_track_id,
        job.enrichment_artist_id,job.detail_track,job.action_asset,job.action_request,job.action_targets,
        digest.hexdigest()],default=str,separators=(',',':'),sort_keys=True)
    revisions={name:Signer(salt='native.job-action.'+name).signature(snapshot)
               for name in ('retry','cancel','defer','priority')}
    return 'pending' in states, 'conflict' in states, revisions


def _action_conflict(request, job, action):
    """Caller has locked Control and the job. Check before any mutation."""
    from django.utils.crypto import constant_time_compare
    from .models import MaintenanceEvent
    from .queue_browse import detail_return_url
    from .first_setup import active_actor
    if not active_actor(request):
        return HttpResponseForbidden('Staff access changed.')
    if MaintenanceEvent.objects.filter(kind='restore',state__in=['queued','running']).exists():
        reason='A database restore is queued or running.'
    elif MaintenanceEvent.objects.filter(kind='operation_recovery', state='running',
                                         details__job=str(job.pk)).exists():
        reason='File recovery is in progress. Wait for it to finish.'
    else:
        _,_,versions=_action_versions(request,job,lock=True)
        submitted=request.POST.getlist('revision')
        if (action in versions and len(submitted)==1 and
                constant_time_compare(submitted[0],versions[action])):
            return None
        reason='The job, requested correction or outstanding file operations changed. Review the current record.'
    reason+=f' Current state is {job.state}. The job has had {job.attempts} attempt(s) and its priority is {job.priority}.'
    back=detail_return_url(job.pk,request.POST.get('queue_return') or request.POST.get('detail_return',''))
    return confirmation_problem(request,reason,back=back)


def _adoption_actions(job, *, control=None):
    """Return cancellation protection and explicit deferral eligibility."""
    if job.kind != 'adopt' or job.state not in ('queued', 'failed', 'blocked'):
        return False, False
    if job.state == 'blocked' and not Job.objects.filter(blocked_scratch_adoption(), pk=job.pk).exists():
        return False, False
    if not current_jobs().filter(pk=job.pk).exists():
        return False, False
    # While inventory runs, it may still promote this online observation.
    # Do not let a concurrent cancellation bypass that upcoming prerequisite.
    protected = job.blocking_adoption or not (control or Control.objects.get(pk=1)).adoption_scanned
    can_defer = job.state == 'failed' and Location.objects.filter(
        pk=job.location_id, present=True, generation=job.generation, signature=job.signature).exists()
    return protected, can_defer


@login_required
@require_safe
@never_cache
def job_quick(request, pk):
    from urllib.parse import urlencode
    from uuid import UUID
    from .models import Review, MaintenanceEvent, Track
    from .playback_views import job_preview_offer, current_job_source
    from .logfiles import flac_damage_likely, audio_tool_failure, diagnostic
    from .configuration import JOB_TYPES
    from .queue_browse import return_query
    from .job_outcomes import describe
    job = get_object_or_404(_action_jobs().select_related('location','edition','enrichment_track','enrichment_artist'), pk=pk)
    locked = MaintenanceEvent.objects.filter(kind='restore',state__in=['queued','running']).exists()
    staff = request.user.is_staff and not locked
    active_review = Review.objects.filter(job=job,state__in=['pending','preparing','approved','retrying'])
    review = active_review.order_by('-created_at','pk').first() or Review.objects.filter(job=job).order_by('-created_at','pk').first()
    analysis = job.result.get('analysis')
    analysis = analysis if isinstance(analysis,dict) else {}
    quality = analysis.get('quality') if isinstance(analysis.get('quality'),dict) else {}
    precision = quality.get('pcm_precision') if isinstance(quality.get('pcm_precision'),dict) else {}
    errors = [job.error, analysis.get('scanner_error'), analysis.get('pcm_reason'),
              analysis.get('fingerprint_error'), precision.get('error')]
    # Suppress the shortcut for recognized malformed/decoder structural evidence;
    # successful playback or full-file integrity cannot be inferred here.
    malformed = any(flac_damage_likely(error) or (
        isinstance(error,str) and any(phrase in (audio_tool_failure(error) or '') for phrase in
             ('Invalid data found when processing input','invalid frame header','invalid sync code','invalid CRC','CRC mismatch')))
        for error in errors)
    offer = job_preview_offer(job) if not malformed else None
    audio_url = reverse('job-audio', args=[job.pk]) if offer else ''
    if not audio_url and not malformed and job.kind=='metadata_update' and current_job_source(job) and job.location.asset_id:
        audio_url = reverse('catalog-audio', args=[job.location_id])+'?'+urlencode(
            {'generation':job.location.generation,'asset':str(job.location.asset_id)})
    track = job.enrichment_track_id or job.result.get('track_id')
    if not track and current_job_source(job):
        track = job.location.track_id
    try:
        track = UUID(str(track))
        if not Track.objects.filter(pk=track).exists():track=None
    except (ValueError, TypeError):
        track = None
    outcome = describe(job.state,job.step,job.error,kind=job.kind,metadata_error=job.result.get('metadata_error'))
    pending, conflict, revisions = _action_versions(request,job,allowed=staff)
    unavailable = retry_blocker(job) if staff and job.state in RETRY_STATES else ''
    if job.state == 'queued':
        explain_waits([job])
    guide = recovery.guidance(job, outcome, conflict=conflict, pending=pending, malformed=malformed)
    protected, can_defer = _adoption_actions(job) if staff else (False, False)
    return render(request, 'native/queue_quick.html', {'job':job,'review':review,'track':track,
        'audio_url':audio_url,'malformed':malformed,'error':diagnostic(job.error),'revisions':revisions,
        'outcome':outcome, 'recovery':guide,
        'kind_label':JOB_TYPES.get(job.kind,job.kind),'staff':staff,
        'queue_return':return_query(request.GET.get('queue_return','')),
        'can_retry':staff and job.state in RETRY_STATES and not unavailable,
        'retry_unavailable':unavailable,
        'can_cancel':staff and not protected and job.state in ('queued','failed','blocked') and not active_review.exists()
                     and not (pending or conflict),
        'can_priority':staff and job.state=='queued',
        'adoption_protected':protected, 'can_defer':can_defer})


def _job_detail_flags(request, job, errors, track_id, *, staff, metadata_error=None):
    """Cheap display hints only. Each POST and audio endpoint revalidates."""
    from uuid import UUID
    from .models import Review, MaintenanceEvent, Track
    from .configuration import JOB_TYPES
    from .logfiles import audio_tool_failure, flac_damage_likely
    from .playback_views import job_preview_offer, current_job_source
    from .job_outcomes import describe
    from .stage_reset import STEPS
    from urllib.parse import urlencode
    errors = [job.error, *errors]
    flac_damage = any(flac_damage_likely(value) for value in errors)
    malformed = flac_damage or any(isinstance(value, str) and any(
        phrase in (audio_tool_failure(value) or '') for phrase in
        ('Invalid data found when processing input', 'invalid frame header',
         'invalid sync code', 'invalid CRC', 'CRC mismatch')) for value in errors)
    active = Review.objects.filter(job=job, state__in=['pending','preparing','approved','retrying']
        ).order_by('-created_at','pk').values_list('pk','state').first()
    historical = active or Review.objects.filter(job=job).order_by('-created_at','pk').values_list('pk','state').first()
    active_review = active[0] if active else None
    review, review_state = historical if historical else (None,'')
    # Pending decisions are distinct from accepted/preparing/retrying reviews
    # that continue to protect the source and gate cancellation.
    review_decision_required = bool(active and active[1]=='pending' and job.state=='review')
    review_state_label = {'pending':'Quality review required' if job.step=='quality_review' and review_decision_required else 'Pending review','preparing':'Review preparation',
        'approved':'Review approved','retrying':'Review analysis retry recorded',
        'resolved':'Review resolved','dismissed':'Review dismissed','source_missing':'Review source missing'}.get(review_state,'')
    outcome = describe(job.state,job.step,job.error,kind=job.kind,metadata_error=metadata_error)
    restore = staff and MaintenanceEvent.objects.filter(kind='restore',state__in=['queued','running']).exists()
    allowed = staff and not restore
    pending, conflict, revisions = _action_versions(request,job,allowed=allowed)
    staged = (allowed and not (pending or conflict) and job.kind == 'raw'
              and job.state in ('blocked', 'failed') and job.step in STEPS
              and (job.detail_staged if hasattr(job, 'detail_staged') else bool(job.result.get('metadata_copies'))))
    retry_state = job.state in RETRY_STATES
    unavailable = retry_blocker(job) if allowed and retry_state else ''
    protected, can_defer = _adoption_actions(job) if allowed else (False, False)
    cancel_state = job.state in ('queued','failed','blocked') and not protected
    from .models import Edition
    edition_info = None
    track = job.enrichment_track_id or track_id
    try:
        track = UUID(str(track))
        edition_info = Track.objects.filter(pk=track).values_list('edition_id','edition__date').first()
        if not edition_info:track = None
    except (ValueError,TypeError):
        track = None
    if not edition_info and job.edition_id:
        edition_info = Edition.objects.filter(pk=job.edition_id).values_list('pk','date').first()
    offer = job_preview_offer(job)
    audio_url = reverse('job-audio',args=[job.pk]) if offer and not malformed else ''
    if not audio_url and not malformed and job.kind=='metadata_update' and current_job_source(job) and job.location.asset_id:
        audio_url = reverse('catalog-audio',args=[job.location_id])+'?'+urlencode(
            {'generation':job.location.generation,'asset':str(job.location.asset_id)})
    guide = recovery.guidance(job, outcome, conflict=conflict, pending=pending, malformed=malformed)
    return {
        'unknown_release_date':bool(edition_info and not edition_info[1]),
        'correct_date_edition':edition_info[0] if edition_info and allowed and not (pending or conflict) else None,
        'recovery':guide, 'diagnostic_summary':recovery.summary(job,guide,staff=staff),
        'flac_damage':flac_damage, 'malformed':malformed, 'job_preview':offer, 'audio_url':audio_url,
        'track':track, 'review':review, 'active_review':active_review,
        'review_state':review_state, 'review_state_label':review_state_label,
        'review_decision_required':review_decision_required, 'outcome':outcome,
        'has_pending':pending, 'has_conflict':conflict, 'restore_active':restore,'revisions':revisions,
        'kind_label':JOB_TYPES.get(job.kind,job.kind.replace('_',' ').capitalize()),
        'priority_label':{-10:'Low',0:'Normal',5:'High',10:'Urgent'}.get(job.priority,str(job.priority)),
        'can_retry':allowed and retry_state and not unavailable,
        'review_stages':staged,
        'retry_unavailable':unavailable,
        'can_cancel':allowed and cancel_state and not (active_review or pending or conflict),
        'cancel_blocked':allowed and cancel_state and bool(active_review or pending or conflict),
        'can_priority':allowed and job.state=='queued',
        'adoption_protected':protected, 'can_defer':can_defer,
    }


def publication_scope(result):
    from .publication import scoped_result
    if not scoped_result(result):
        return ''
    if result.get('external_copy'):
        return 'Independent share copy'
    if result.get('relocation'):
        return 'Share relocation'
    return 'Share metadata refresh'


def profile_outcome_label(outcome):
    return {'not_enabled': 'Disabled', 'upgrade_pending': 'Upgrade pending',
            'unavailable': 'Unavailable'}.get(outcome, outcome)


@login_required
@require_safe
@never_cache
def job_detail(request, pk):
    from .models import FileOperation, Attempt
    from .logfiles import diagnostic, flac_damage_likely
    from .job_outcomes import describe
    from .queue_browse import return_query
    queue_return = return_query(request.GET.get('queue_return',''))
    back_url = reverse('queue') + ('?' + queue_return if queue_return else '')
    context = {'section':'queue', 'queue_return':queue_return, 'back_url':back_url}
    if live_status.requested(request):
        # Only status, warning evidence and action eligibility are polled.
        # JSON path expressions retrieve individual warning fields and only
        # the blocked job's per-role reasons and short quality summaries.
        from django.db.models import Case, F, Q, When
        job = get_object_or_404(_action_jobs().select_related('location').only(
            'id','state','kind','step','progress','priority','attempts','available_at',
            'finished_at','updated_at','blocking_adoption','error','generation','signature','retry_baseline','enrichment_artist',
            'enrichment_track','edition','location__present','location__generation','location__signature',
            'location__role','location__relative_path','location__asset'
        ).annotate(detail_scanner=F('result__analysis__scanner_error'),
            detail_staged=Q(result__metadata_copies__has_any_keys=['pre-share','jellyfin']),
            detail_publication=F('result__publication_timing'),
            detail_pcm=F('result__analysis__pcm_reason'),
            detail_fingerprint=F('result__analysis__fingerprint_error'),
            detail_precision=F('result__analysis__quality__pcm_precision__error'),
            detail_reasons=Case(When(state='blocked',then=F('result__retention_reasons'))),
            detail_comparisons=Case(When(state='blocked',then=F('result__quality_comparisons'))),
            detail_metadata_error=F('result__metadata_error')), pk=pk)
        explain_waits([job])
        context.update(_job_detail_flags(request,job, (job.detail_scanner,job.detail_pcm,
            job.detail_fingerprint,job.detail_precision), job.detail_track, staff=request.user.is_staff, metadata_error=job.detail_metadata_error))
        context.update(job=job, publication_timing=job.detail_publication, safe_error=diagnostic(job.error),
                       retention_reasons=job.detail_reasons, quality_comparisons=job.detail_comparisons,
                       metadata_error=diagnostic(job.detail_metadata_error))
        return live_status.response(request, [(key, f'native/job_detail_{name}.html', context, None)
            for key,name in (('detail-status','status'),('detail-actions','actions'),('detail-warnings','warnings'))])

    job = get_object_or_404(_action_jobs().select_related('location','edition','enrichment_artist','enrichment_track'), pk=pk)
    explain_waits([job])
    if job.kind in ('raw', 'adopt'):
        # Read the accepted decision, not an uncommitted proposal or a later
        # assignment of different audio at the same path.
        from .models import Evidence
        context['recorded_choice'] = Evidence.objects.filter(job=job, kind='identity').order_by(
            '-pk').values_list('payload__selected__best_match', flat=True).first()
    # Preserve the existing privacy-safe projection; no stored evidence is modified.
    from . import output_metadata
    result = dict(job.result)
    context['publication_timing'] = result.get('publication_timing')
    analysis = result.get('analysis')
    errors = ()
    if isinstance(analysis,dict):
        analysis = dict(analysis)
        from .metadata_fields import safe_display
        context['path_claims'] = [dict(hint,value=safe_display(hint['value']) or 'Withheld')
                                  for hint in analysis.get('filename',{}).get('claims',[])]
        quality = analysis.get('quality')
        precision = quality.get('pcm_precision') if isinstance(quality,dict) else {}
        precision = precision if isinstance(precision,dict) else {}
        errors = (analysis.get('scanner_error'),analysis.get('pcm_reason'),
                  analysis.get('fingerprint_error'),precision.get('error'))
        raw=analysis.get('tags') or {}
        raw=raw if isinstance(raw,dict) else {}
        analysis['tags']={k:(v if output_metadata.safe_values(k,v) else ['Withheld'])
                          for k,v in raw.items() if k in ('title','artist','album') and isinstance(v,list)}
        from . import pcm
        analysis['pcm_reason']=pcm.display_reason(analysis)
        for key in ('scanner_error','pcm_reason','fingerprint_error'):
            if analysis.get(key):analysis[key]=diagnostic(analysis[key])
        analysis['acoustic_summary'], _ = acoustid.saved_summary(analysis, result.get('identification_policy'))
        result['analysis']=analysis
    raw_metadata_error=result.get('metadata_error')
    if raw_metadata_error:result['metadata_error']=diagnostic(raw_metadata_error)
    profile_errors=result.get('profile_errors',{})
    if not isinstance(profile_errors,dict):profile_errors={}
    checks=result.get('profile_checks') or {}
    counts = result.get('destination_counts') or {}
    from .publication import profile_blocker
    scope = publication_scope(result) if job.kind == 'publish' else ''
    context['publication_scope'] = scope
    profile_rows=[{'name':name,'counts':counts.get(name),'check':checks.get(name),'outcome':outcome,
                   'blocker':profile_blocker(outcome, bool(scope)), 'label': profile_outcome_label(outcome),
                   'error':diagnostic(profile_errors.get(name))}
                  for name,outcome in (result.get('profiles') or {}).items()]
    context['published_profiles'] = sum(row['outcome'] == 'published' for row in profile_rows)
    context['external_profiles'] = sum(row['outcome'] == 'external' for row in profile_rows)
    context['other_profiles'] = sum(row['blocker'] for row in profile_rows)
    context['profile_warning'] = any(row['error'] for row in profile_rows if row['outcome'] == 'published')
    context.update(_job_detail_flags(request,job,errors,result.get('track_id'),staff=request.user.is_staff,metadata_error=raw_metadata_error))
    if job.kind == 'publish' and request.user.is_staff:
        context.update(destination_review_page(request, job, context))
    job.result=result
    job.error=diagnostic(job.error)
    events=Event.objects.filter(job=job).only('id','created_at','kind','message')
    intents=FileOperation.objects.filter(job=job,state__in=['pending','conflict']).only('id','created_at','state','destination')
    event_page=keyset_page(events,request,('-created_at','pk'))
    attempt_page=keyset_page(Attempt.objects.filter(job=job),request,('-number','pk'),param='attempt_cursor')
    for event in event_page:
        # Only translate an exact stored event code for that event's own
        # outcome; never infer a historical attempt from the current step.
        event.recorded_outcome = describe(event.kind,event.message)
        event.message=diagnostic(event.message)
    for attempt in attempt_page:
        attempt.flac_damage=flac_damage_likely(attempt.error)
        attempt.error=diagnostic(attempt.error)
    audio_section = job.kind in ('raw','adopt') or bool(result.get('analysis'))
    result_section = job.kind in ('publish','metadata_update','enrich','enrich_artist') or any(
        result.get(key) for key in ('metadata_status','metadata_role_results','relocation',
                                    'retention_outcomes','artwork'))
    guide=context['recovery']
    prefer_results=(not audio_section or (guide and guide.target=='container') or
                    (job.state=='succeeded' and result.get('retention_outcomes')))
    default_tab = 'job-results' if result_section and prefer_results else 'job-audio-evidence' if audio_section else 'job-source'
    context.update(job=job, source_name=Path(job.location.relative_path).name if job.location_id else '',
        retention_reasons=result.get('retention_reasons'), quality_comparisons=result.get('quality_comparisons'),
        safe_error=job.error, metadata_error=result.get('metadata_error'),
        profile_rows=profile_rows, page=event_page, attempts=attempt_page,
        intents=keyset_page(intents,request,('created_at','pk'),param='intent_cursor'),
        audio_section=audio_section, result_section=result_section, default_tab=default_tab)
    # A deliberate snapshot read shares the authenticated, paginated detail
    # projection. Only a page navigation consumes one-use action receipts.
    if request.headers.get('X-TrackSpindle-Evidence') == '1':
        return render(request, 'native/job_snapshot.html', {**context, 'evidence_only': True})
    receipt = request.session.get('job_receipt')
    if isinstance(receipt, dict) and receipt.get('pk') == str(pk):
        context['job_receipt'] = request.session.pop('job_receipt')
    if request.session.get('retry_receipt') == str(pk):
        context['retry_receipt'] = request.session.pop('retry_receipt')
    return render(request,'native/job.html',context)

@login_required
@require_safe
@never_cache
def catalog(request):
    import uuid
    from django.db.models import Exists, OuterRef, Q
    from .configuration import ROLES
    from .library_browse import library_page, page_size
    from .models import MetadataCopy
    from .file_details import decision_locations, pending_placements
    from .permanent import absence_label, latest_changes
    from .playback_views import catalog_preview_offers
    config = effective()
    roles = {'raw': 'Raw', 'hold': 'Review hold', 'pre-share': 'Pre-share',
             'share': 'Share', 'jellyfin': 'Jellyfin'}
    role = request.GET.get('role', '')
    present = request.GET.get('present', '')
    directory = request.GET.get('directory', '')
    ownership = request.GET.get('ownership', '')
    decision = request.GET.get('decision', '')
    if decision not in ('', 'inferred', 'best_match'):
        return HttpResponse('Unknown identification filter', status=400)
    if (role and role not in roles) or present not in ('', 'yes', 'no') or directory not in ('', 'current', 'previous') or ownership not in ('', 'managed', 'unmanaged'):
        return HttpResponse('Unknown audio catalog filter', status=400)
    roots = {**{r: config[key] for r, key in ROLES.items()}, 'hold': config['PRE_SHARE_DIRECTORY_PATH']}
    current = Q()
    for r, root in roots.items():
        current |= Q(role=r, root=root)
    durable = Location.objects.filter(asset_id=OuterRef('asset_id'), track_id=OuterRef('track_id'), present=True).filter(
        Q(role='pre-share', root=config['PRE_SHARE_DIRECTORY_PATH']) | Q(role='jellyfin', root=config['JELLYFIN_MUSIC_LIBRARY_DIRECTORY_PATH']))
    normalized = MetadataCopy.objects.filter(source_id=OuterRef('asset_id'), track_id=OuterRef('track_id')).filter(
        Exists(Location.objects.filter(asset_id=OuterRef('output_id'), track_id=OuterRef('track_id'), present=True).filter(
            Q(role='pre-share', root=config['PRE_SHARE_DIRECTORY_PATH']) | Q(role='jellyfin', root=config['JELLYFIN_MUSIC_LIBRARY_DIRECTORY_PATH']))))
    qs = Location.objects.filter(asset__isnull=False).select_related('asset', 'track__edition', 'track__recording').only(
        'id', 'role', 'root', 'relative_path', 'asset_id', 'track_id', 'present', 'managed', 'generation', 'signature',
        'asset__technical', 'track__title', 'track__recording__title', 'track__edition__title', 'track__edition__album_artist_credit'
    ).annotate(has_permanent=Exists(durable), has_normalized=Exists(normalized))
    track = request.GET.get('track', '')
    if track:
        try:
            track = str(uuid.UUID(track))
        except ValueError:
            return HttpResponse('Invalid track identifier', status=400)
        qs = qs.filter(track_id=track)
    if role:
        qs = qs.filter(role=role)
    query = request.GET.get('q', '').strip()
    if query:
        qs = qs.filter(Q(relative_path__icontains=query) | Q(track__title__icontains=query) |
                       Q(track__edition__title__icontains=query) | Q(track__edition__album_artist_credit__icontains=query))
    if present:
        qs = qs.filter(present=present == 'yes')
    if directory:
        qs = qs.filter(current) if directory == 'current' else qs.exclude(current)
    if ownership:
        qs = qs.filter(managed=ownership == 'managed')
    qs = decision_locations(qs, decision)
    filters = {'track': track, 'role': role, 'q': query, 'present': present,
               'directory': directory, 'ownership': ownership, 'decision': decision, 'size': page_size(request.GET)}
    context = library_page(request, qs, ('role', 'pk'), filters)
    changes = latest_changes([loc.pk for loc in context['page'] if loc.role in ('pre-share', 'share', 'jellyfin')])
    from .metadata_update import observation
    pending_placements(context['page'])
    preview_offers = catalog_preview_offers(context['page'], config)
    for loc in context['page']:
        loc.role_label = roles.get(loc.role, loc.role)
        loc.current_root = loc.root == roots.get(loc.role)
        loc.availability = absence_label(loc, changes.get(loc.pk)) if loc.role in ('pre-share', 'share', 'jellyfin') else (
            'Recorded present' if loc.present else 'Recorded unavailable')
        loc.preview_available = loc.pk in preview_offers
        loc.metadata_available = bool(request.user.is_staff and config['MEDIA_WRITE_ENABLED'] and loc.preview_available
                                      and loc.role in ('pre-share', 'jellyfin') and loc.managed and loc.track_id)
        if loc.metadata_available:
            loc.metadata_revision = observation(loc)
    from urllib.parse import urlencode
    context.update(role=role, roles=roles, query=query, present=present, directory=directory, ownership=ownership, decision=decision,
                   track_filter=track, clear_track_url=reverse('catalog') + '?' + urlencode({**filters, 'track': ''}),
                   section='catalog', writes=config['MEDIA_WRITE_ENABLED'])
    return render(request, 'native/catalog.html', context)

@login_required
def about(request):
    # Version describes the installed source, not database schema or image tag.
    try:
        version = (Path(__file__).resolve().parents[2] / 'VERSION').read_text(encoding='ascii').strip()
    except (OSError, UnicodeError):
        version = ''
    from .version_history import history
    from django.db.migrations.recorder import MigrationRecorder
    from datetime import datetime
    import re
    revision = built_at = ''
    try:
        ref, timestamp = (Path(__file__).resolve().parents[2] / 'build-info.txt').read_text(encoding='ascii').splitlines()
        if re.fullmatch(r'[0-9a-f]{40}(?:[0-9a-f]{24})?', ref):
            revision = ref
        if timestamp:
            built_at = datetime.strptime(timestamp, '%Y-%m-%dT%H:%M:%SZ').strftime('%Y-%m-%d %H:%M UTC')
    except (OSError, ValueError):
        pass
    schema = MigrationRecorder(connection).migration_qs.filter(app='native').order_by('-name').values_list('name', flat=True).first()
    return render(request, 'native/about.html', {
        'source_revision':revision, 'built_at':built_at, 'schema_name':schema,
        'section': 'about', 'product_version': version,
        **history(request.GET.get('version'), version, revision),
    })


@login_required
@never_cache
@sensitive_post_parameters('credential', 'user_key')
def settings_page(request):
    from . import metadata_policy
    from .settings_sections import organize
    error = ''
    preview = None
    target = ''
    if request.method == 'POST' and request.POST.get('name') == 'preview_exclusions':
        if not request.user.is_staff:
            return HttpResponseForbidden()
        from .discovery import excluded, exclusion_patterns
        sample = request.POST.get('sample', '')
        patterns = request.POST.get('patterns', '')
        target = 'setting-DISCOVERY_EXCLUDE_GLOBS'
        if not sample.strip() or '/' in sample or len(sample) > 255 or len(patterns) > 8192:
            preview = dict(message='Enter one name up to 255 characters and patterns up to 8192 characters.')
        else:
            rules = exclusion_patterns(patterns)
            matches = [p for p in rules if excluded(sample, [p])] if not sample.startswith('.') else []
            preview = dict(sample=sample, patterns=patterns, matches=matches,
                           hidden=sample.startswith('.'), excluded=excluded(sample, rules))
    elif request.method == 'POST':
        if not request.user.is_staff:
            return HttpResponseForbidden()
        name = request.POST.get('name')
        if name == 'provider_credential':
            provider = request.POST.get('provider')
            if provider not in provider_keys.LABELS:
                return HttpResponseForbidden()
            action = request.POST.get('action')
            category = ''
            try:
                provider_keys.update(provider, action, request.POST.get('credential', ''), request.POST.get('user_key', ''), request=request)
                message = 'Authorization confirmed. Credential saved.' if action == 'save' else 'Saved credential cleared.'
                ok = True
            except ValidationError as exc:
                category = getattr(exc, 'code', '')
                message = exc.messages[0] + ' No changes saved.'
                ok = False
            request.session['credential_notice'] = {'provider': provider, 'ok': ok, 'message': message, 'category': category}
            return redirect(reverse('settings') + '#credential-' + provider)
        from django.core import signing
        from . import settings_page as editor
        output = request.POST.get('output', '') if name == editor.OUTPUT else ''
        if name == editor.OUTPUT:
            if output not in metadata_policy.OUTPUTS:
                return HttpResponseForbidden()
        elif name not in EDITABLE:
            return HttpResponseForbidden()
        try:
            return editor.review_change(request, name, output)
        except signing.BadSignature:
            error = 'The review expired or is invalid. Review the setting again.'
        except ValidationError as exc:
            error = ' '.join(exc.messages)
        except (ValueError, TypeError):
            error = 'Check the selected values and artwork targets.'
        target = 'policy-' + output if output else 'setting-' + name
    from .settings_page import describe
    values = effective()
    groups, roles = describe(values, request.user.is_staff)
    credentials = list(provider_keys.rows(request)) if request.user.is_staff else []
    outputs = metadata_policy.settings_rows()
    if error:
        editor.redisplay(request.POST, groups, outputs, name, output, error)
    return render(request, 'native/settings.html', {
        'groups': groups, 'roles': roles, 'error': error, 'target': target, 'section': 'settings',
        'receipt': request.session.pop('settings_notice', None) if request.user.is_staff else None,
        'notice': request.session.pop('credential_notice', None) if request.user.is_staff else None,
        'credentials': credentials, 'preview': preview, 'metadata_policies': outputs,
        **organize(groups, roles, outputs, credentials, values)})


@login_required
@require_POST
def pause(request):
    if not request.user.is_staff:
        return HttpResponseForbidden()
    from .first_setup import active_actor
    from django.utils.crypto import constant_time_compare
    actions = request.POST.getlist('action')
    revisions = request.POST.getlist('revision')
    if actions not in (['pause'], ['resume']):
        return HttpResponse('Choose one processing action.', status=400)
    with transaction.atomic():
        row = Control.objects.select_for_update().get(pk=1)
        if not active_actor(request):
            return HttpResponseForbidden('Staff access changed.')
        from .models import MaintenanceEvent
        if MaintenanceEvent.objects.filter(kind__in=['erase','restore','source_check','hold_cleanup','recovery_cleanup','catalog_merge','operation_recovery'],state__in=['queued','running']).exists():
            return HttpResponseForbidden('Maintenance is queued or in progress')
        if row.setup_phase != 'ready':
            return redirect('first-start' if row.setup_phase == 'hold' else 'first-setup')
        expected = 'resume' if row.paused else 'pause'
        if (actions[0] != expected or len(revisions) != 1 or
                not constant_time_compare(revisions[0], _processing_revision(request, row))):
            status = 'paused' if row.paused else 'enabled'
            return confirmation_problem(request, f'Processing changed and is currently {status}. '
                                        'Review the latest controls before continuing.', back=reverse('dashboard'))
        if expected == 'resume':
            from . import backups
            if backups.reconciliation_pending(backups.latest_restore()):
                return HttpResponse('Wait for the restored permanent inventory to finish. Check Database for progress.',status=409)
        row.paused = expected == 'pause'
        row.pause_revision += 1
        row.save(update_fields=['paused','pause_revision','updated_at'])
        Event.objects.create(kind='control',message='Paused' if row.paused else 'Resumed',data={'actor':request.user.pk})
    request.session['processing_receipt'] = 'pause' if row.paused else 'resume'
    return redirect('dashboard')


def retry_locked(job,actor,batch=None):
    """Caller holds Control and the current Job row in a transaction."""
    from .models import FileOperation,MaintenanceEvent
    if MaintenanceEvent.objects.filter(kind='restore',state__in=['queued','running']).exists():
        raise ValueError('Restore queued or running')
    if MaintenanceEvent.objects.filter(kind='operation_recovery',state='running',details__job=str(job.pk)).exists():
        raise ValueError('File recovery is active for this job. Wait for recovery to finish.')
    conflicts=list(FileOperation.objects.select_for_update().filter(job=job,state='conflict')
                   .order_by('pk').values_list('pk', flat=True))
    blocker = retry_blocker(job, bulk=batch is not None)
    if blocker:
        raise ValueError(blocker)
    # Explicit retry only: rearm recorded conflict intents, never regenerate
    # their destination/expected hashes. Worker revalidates actual bytes.
    FileOperation.objects.filter(pk__in=conflicts).update(state='pending',updated_at=timezone.now())
    if job.step=='review_dismissed':
        from .models import Review
        Review.objects.filter(job=job,state='dismissed').update(state='retrying')
    from .queue import record_request_outcome
    record_request_outcome(job,job.state,job.finished_at)
    if job.kind in ('raw','adopt'):
        from .identity_progress import resume_retry, terminal_jobs
        terminal_jobs([job],job.state)
        resume_retry(job,actor,batch)
    if job.kind=='adopt' and job.step=='adoption_deferred':
        job.step='adoption_retry'
    if job.kind=='publish':
        from . import publication
        history = publication.destination_history(job)
        if history:
            publication.save_history(job, history)
            job.result['profile_attempt'] = job.attempts
            job.save(update_fields=['result'])
    job.state='queued'
    job.finished_at=None
    job.retry_baseline=job.attempts
    job.error=''
    job.available_at=timezone.now()
    job.save(update_fields=['state','step','finished_at','retry_baseline','error','available_at','updated_at'])
    data={'actor':actor,'rearmed_conflicts':len(conflicts)}
    if batch:data['batch']=batch
    if job.kind == 'publish' and job.step == 'publication_blocked':
        data['prior_publication'] = {key: job.result.get(key) for key in
            ('profiles', 'profile_errors', 'destination_counts', 'profile_destinations', 'unresolved_destinations')}
    Event.objects.create(job=job,kind='retry',message='Manual retry',data=data)


def job_action_redirect(request, pk, title, body, level='success'):
    receipt = {'pk': str(pk), 'title': title, 'body': body, 'level': level}
    # Queue quick actions return only to an internal Queue URL reconstructed
    # from validated filter parameters and the signed cursor.
    if 'queue_return' in request.POST:
        from django.http import QueryDict
        from .queue_browse import filters, url_params
        query = QueryDict(request.POST.get('queue_return','').lstrip('?'))
        request.session['queue_notice'] = receipt
        return redirect(reverse('queue')+'?'+url_params(filters(query),query))
    from .queue_browse import detail_return_url
    request.session['job_receipt'] = receipt
    return redirect(detail_return_url(pk,request.POST.get('detail_return','')))


@login_required
@require_POST
def retry(request, pk):
    if not request.user.is_staff:return HttpResponseForbidden()
    from django.db import IntegrityError
    try:
        with transaction.atomic():
            Control.objects.select_for_update().get(pk=1)
            job=get_object_or_404(_action_jobs().select_for_update(),pk=pk)
            conflict=_action_conflict(request,job,'retry')
            if conflict is not None:return conflict
            if not current_jobs().filter(pk=pk,state__in=RETRY_STATES).exists():
                raise Http404
            retry_locked(job,request.user.pk)
    except (ValueError, IntegrityError, Http404) as exc:
        # Missing records retain normal 404 handling. Only staff get a link
        # to an existing job. Never replay the POST or echo exception arguments.
        if isinstance(exc, Http404) and not Job.objects.filter(pk=pk).exists():
            raise
        from .queue_browse import detail_return_url, return_query
        params = return_query(request.POST.get('queue_return') or request.POST.get('detail_return',''))
        reason = 'A competing job or file operation prevented this retry.'
        if isinstance(exc, Http404):
            reason = 'This job or source observation is no longer eligible for retry.'
        elif isinstance(exc, ValueError) and str(exc) == 'Restore queued or running':
            reason = 'A database restore is queued or running.'
        elif isinstance(exc, ValueError) and str(exc).startswith('Another intent owns'):
            reason = 'Another file operation owns this destination. Inspect System recovery first.'
        return render(request, 'native/retry_changed.html', {
            'section':'queue', 'reason':reason, 'detail':detail_return_url(pk, params),
            'listing':reverse('queue') + ('?' + params if params else '')}, status=409)
    return job_action_redirect(request, pk, 'Retry queued',
        'Processing was not resumed. The job may leave the current filters. Check its status for the outcome.', 'info')


@login_required
@require_POST
def defer_adoption(request,pk):
    """Explicitly release failed adoption gate without claiming the path identified."""
    if not request.user.is_staff:
        return HttpResponseForbidden()
    if getattr(request, 'confirmed_action', None)!='DEFER':
        return HttpResponseForbidden('Confirm the action to confirm unresolved adoption')
    with transaction.atomic():
        control = Control.objects.select_for_update().get(pk=1)
        job=get_object_or_404(_action_jobs().select_for_update(),pk=pk)
        conflict=_action_conflict(request,job,'defer')
        if conflict is not None:return conflict
        _, can_defer = _adoption_actions(job, control=control)
        if not can_defer:
            return confirmation_problem(request, 'The failed adoption or its source changed. Review the current job.')
        previous_step=job.step
        from .identity_progress import terminal_jobs
        terminal_jobs([job],job.state)
        job.state='blocked';job.step='adoption_deferred'
        job.save(update_fields=['state','step','updated_at'])
        Event.objects.create(job=job,kind='adoption_deferred',message='Administrator deferred unresolved permanent audio. File unchanged.',
                             data={'actor':request.user.pk,'failed_attempt':job.attempts,'previous_step':previous_step})
    return job_action_redirect(request, pk, 'Adoption deferred', 'The file was left unchanged and its identity remains unresolved.', 'info')

@login_required
@require_POST
def update_metadata(request,pk):
    if not request.user.is_staff:return HttpResponseForbidden()
    if getattr(request, 'confirmed_action', None)!='UPDATE':
        return HttpResponse('Confirm the action to confirm metadata-only replacement of managed files',status=400)
    from . import metadata_update
    try:
        job=metadata_update.enqueue(pk,effective(),request.user.pk,restart=request.POST.get('restart')=='1',
                                    expected=request.confirmed_revision)
    except (ValueError,Location.DoesNotExist) as exc:
        from .logfiles import diagnostic
        return confirmation_problem(request, diagnostic(str(exc)) or 'Location is no longer eligible for managed metadata updates.')
    return redirect('job',pk=job.pk)

@login_required
@require_POST
def cancel_job(request,pk):
    """Cancel only non-running work with no unfinished filesystem intent."""
    if not request.user.is_staff:return HttpResponseForbidden()
    if getattr(request, 'confirmed_action', None)!='CANCEL JOB':return HttpResponse('Confirm the action to confirm',status=400)
    from .models import FileOperation,Review
    with transaction.atomic():
        control = Control.objects.select_for_update().get(pk=1)
        job=get_object_or_404(_action_jobs().select_for_update(),pk=pk)
        conflict=_action_conflict(request,job,'cancel')
        if conflict is not None:return conflict
        if job.state not in ('queued','failed','blocked'):
            return confirmation_problem(request, 'The job changed and can no longer be cancelled.')
        protected, _ = _adoption_actions(job, control=control)
        if protected:
            return confirmation_problem(request, 'Initial adoption must finish. Retry a failure or explicitly defer it.')
        if FileOperation.objects.filter(job=job,state__in=['pending','conflict']).exists():
            return confirmation_problem(request, 'Resolve pending/conflicting file intents in System before cancelling')
        if Review.objects.filter(job=job,state__in=['pending','preparing','approved','retrying']).exists():
            return confirmation_problem(request, 'Resolve the active review before cancelling this job')
        job.state='cancelled';job.finished_at=timezone.now();job.error='Cancelled by administrator; all media and history preserved'
        job.save(update_fields=['state','finished_at','error','updated_at'])
        from .queue import record_request_outcome
        from .identity_progress import terminal_jobs
        terminal_jobs([job],'cancelled')
        record_request_outcome(job,'cancelled',job.finished_at)
        Event.objects.create(job=job,kind='job_cancelled',message=job.error,data={'actor':request.user.pk})
    return job_action_redirect(request, pk, 'Job cancelled', 'Media, staged files and history were kept.')

@login_required
@require_POST
def set_priority(request,pk):
    if not request.user.is_staff:return HttpResponseForbidden()
    try:
        priority=int(request.POST.get('priority',''))
        if priority not in (-10,0,5,10):raise ValueError()
    except ValueError:return HttpResponse('Choose a supported queue priority',status=400)
    with transaction.atomic():
        Control.objects.select_for_update().get(pk=1)
        job=get_object_or_404(_action_jobs().select_for_update(),pk=pk)
        conflict=_action_conflict(request,job,'priority')
        if conflict is not None:return conflict
        if job.state!='queued':
            return confirmation_problem(request,'Priority changes require a queued job.',back=reverse('job',args=[pk]))
        before=job.priority
        if priority != before:
            job.priority=priority
            job.save(update_fields=['priority','updated_at'])
        Event.objects.create(job=job,kind='priority_changed',
                             message='Queue priority changed' if priority != before else 'Queue priority unchanged',data={'actor':request.user.pk,'previous':before,'priority':priority})
    return job_action_redirect(request, pk, 'Priority saved' if priority != before else 'Priority unchanged',
                               'The scheduler still checks worker availability and eligibility.',
                               'success' if priority != before else 'info')


def _reviewable_job(job):
    return job.kind == 'publish' and job.state in ('blocked', 'failed', 'cancelled', 'succeeded', 'superseded')


def _review_salt(request, pk):
    return f'native.destination-review.{request.user.pk}.{request.session.session_key}.{pk}'


def _review_revision(job, index, entry):
    from .publication import manifest_hash
    return [index, job.state, job.attempts, job.updated_at.isoformat(), manifest_hash(entry)]


def _destination_conflicts(paths):
    """Include older roots by exact paths and current roots by resource key."""
    from .models import FileOperation
    from . import publication, retention
    from django.db.models import Q
    if not paths:
        return set()
    root = retention.role_root(effective(), 'share')
    keys = {publication.publication_resource_key(root, Path(p)): p for p in paths
            if Path(p).is_relative_to(root)}
    rows = FileOperation.objects.filter(state__in=['pending','conflict']).filter(
        Q(resource_key__in=keys) | Q(destination__in=paths) | Q(details__old_directory__in=paths))
    occupied = set()
    for key, dest, old in rows.values_list('resource_key', 'destination', 'details__old_directory').iterator():
        occupied.update((keys.get(key), dest))
        if isinstance(old, str):
            occupied.add(old)
    return occupied.intersection(paths)


def destination_review_page(request, job, flags):
    """Expose signed controls only for this page of the original job's history."""
    from django.core import signing
    from .publication import destination_history
    history = destination_history(job)
    if not history:
        return {}
    page = Paginator(history, 20).get_page(request.GET.get('destinations'))
    allowed = (_reviewable_job(job) and not flags['restore_active']
               and not flags['has_pending'] and not flags['has_conflict'])
    occupied = _destination_conflicts({h['path'] for h in page if h.get('path')
                                      and h['status'] == 'open'}) if allowed else set()
    rows = []
    for index, entry in enumerate(page, page.start_index() - 1):
        ticket = ''
        if allowed and entry['status'] == 'open' and entry.get('path') not in occupied:
            ticket = signing.dumps(_review_revision(job, index, entry), salt=_review_salt(request, job.pk))
        rows.append((entry, ticket))
    def link(number):
        query = request.GET.copy()
        query['destinations'] = str(number)
        return '?' + query.urlencode()
    page.previous_url = link(page.previous_page_number()) if page.has_previous() else ''
    page.next_url = link(page.next_page_number()) if page.has_next() else ''
    return {'destination_page': page, 'destination_entries': rows,
            'destination_open': sum(item['status'] == 'open' for item in history)}


def review_destination(request, job):
    from django.core import signing
    from .confirmations import payload
    from .models import FileOperation
    from .publication import destination_history
    fields = payload(request)
    if len(fields) != 1 or fields[0][0] != 'entry' or len(fields[0][1]) != 1:
        raise ValueError('Review one destination at a time.')
    try:
        ticket = signing.loads(fields[0][1][0], salt=_review_salt(request, job.pk), max_age=900)
    except signing.BadSignature:
        raise ValueError('The selection expired or changed. Review the job again.') from None
    history = destination_history(job)
    index = ticket[0]
    if (not _reviewable_job(job) or type(index) is not int or not 0 <= index < len(history)
            or _review_revision(job, index, history[index]) != ticket or history[index]['status'] != 'open'):
        raise ValueError('The job or destination changed. Reload its history.')
    path = history[index].get('path')
    if (FileOperation.objects.filter(job=job, state__in=['pending', 'conflict']).exists()
            or (path and _destination_conflicts({path}))):
        raise ValueError('Resolve the outstanding file operations before acknowledging this destination.')
    return history, index


@login_required
@require_POST
def acknowledge_destination(request, pk):
    """Record review only. Never change execution state or authorize a file operation."""
    from .publication import save_history
    from .restore_dispatch import staff_allowed
    if not request.user.is_staff or getattr(request, 'confirmed_action', None) != 'ACKNOWLEDGE':
        return HttpResponseForbidden()
    with transaction.atomic():
        Control.objects.select_for_update().get(pk=1)
        if not staff_allowed(request.user.pk, reconciled=True):
            return confirmation_problem(request, 'Access or inventory status changed. Review the job again.')
        job = get_object_or_404(Job.objects.select_for_update(), pk=pk, kind='publish')
        try:
            history, index = review_destination(request, job)
        except ValueError as exc:
            return confirmation_problem(request, str(exc))
        entry = history[index]
        history[index] = {**entry, 'status': 'acknowledged', 'acknowledged_by': request.user.pk,
                          'acknowledged_at': timezone.now().isoformat()}
        save_history(job, history)
        job.save(update_fields=['result','updated_at'])
        Event.objects.create(job=job, kind='destination_acknowledged',
            message='Staff acknowledged a publication destination without verifying resolution.',
            data={'actor': request.user.pk, 'index': index, 'entry': entry, 'state': job.state})
    return job_action_redirect(request, pk, 'Destination acknowledged',
        'The original result and files are unchanged. Acknowledgment does not verify resolution.', 'info')


@login_required
@require_safe
@never_cache
def publication_blocks(request):
    """Review historical reasons without querying media or mutating queue state."""
    from .logfiles import diagnostic
    from .conversion import PROFILES
    from django.db.models import F, Q
    if not request.user.is_staff:
        return HttpResponseForbidden()
    from . import publication
    rows = (publication.review_jobs()
            .select_related('edition').only('id', 'edition__title', 'step', 'state')
            .annotate(outcomes=F('result__profiles'), messages=F('result__profile_errors'),
                      unresolved=F('result__unresolved_destinations'),
                      profile_paths=F('result__profile_destinations'),
                      refresh=Q(result__has_key='refresh_profiles'), relocation=F('result__relocation'),
                      external_copy=F('result__external_copy'), metadata_request=F('result__metadata_request_id')))
    page = keyset_page(rows, request, ('pk',))
    for job in page:
        errors = job.messages if isinstance(job.messages, dict) else {}
        outcomes = job.outcomes if isinstance(job.outcomes, dict) else {}
        scope = {'relocation': job.relocation, 'external_copy': job.external_copy,
                 'metadata_request_id': job.metadata_request}
        if job.refresh:
            scope['refresh_profiles'] = True
        job.publication_scope = publication_scope(scope)
        paths = job.profile_paths if isinstance(job.profile_paths, dict) else {}
        job.blockers = []
        for pid, outcome in outcomes.items():
            if not publication.profile_blocker(outcome, bool(job.publication_scope)):
                continue
            detail = diagnostic(errors.get(pid)) or 'No profile message recorded'
            ownership = detail == 'Existing album not owned by this publication; no overwrite'
            job.blockers.append((pid, profile_outcome_label(outcome), detail, ownership, paths.get(pid), pid in PROFILES))
    return render(request, 'native/publication_blocks.html', {'section': 'queue', 'page': page})
