"""Short atomic claims, fenced checkpoints and durable attempt history."""
import uuid
from datetime import timedelta
from django.db import transaction
from django.db.models import F, Q, Exists, OuterRef
from django.utils import timezone
from .models import Attempt, Control, Event, Job, Worker, Review, FileOperation, MaintenanceEvent, MetadataRequestTask, Statistics

LEASE_SECONDS = 90
FAIR_INTERVAL = 8
LONG_WAIT = timedelta(minutes=15)


def current_jobs():
    held=Review.objects.filter(job_id=OuterRef('pk'),held_location__isnull=False, state__in=['approved','preparing','pending','retrying','dismissed'])
    operations=FileOperation.objects.filter(job_id=OuterRef('pk'),state__in=['pending','conflict','done'])
    return Job.objects.alias(has_hold=Exists(held),has_operation=Exists(operations)).filter(Q(kind__in=['publish','metadata_update','enrich'],edition__isnull=False)|Q(kind='enrich_artist',enrichment_artist__isnull=False)|Q(location__present=True,generation=F('location__generation'))|Q(has_hold=True)|Q(has_operation=True,state__in=['queued','running','failed','blocked','cancelled'])|Q(result__metadata_copy__asset__isnull=False,state__in=['queued','running','failed','blocked','cancelled']))

def retire_stale(candidates, stop, message):
    """Page only obsolete observations. Recheck protections while locking jobs."""
    candidates=candidates.filter(Q(state__in=['queued','failed']) | Q(kind='adopt',state='review')).filter(
        Q(location__isnull=True) | Q(location__present=False) | ~Q(generation=F('location__generation')))
    cursor=None
    while not stop.is_set():
        page=candidates.order_by('pk')
        if cursor is not None:page=page.filter(pk__gt=cursor)
        ids=list(page.values_list('pk',flat=True)[:500])
        if not ids:return
        cursor=ids[-1]
        with transaction.atomic():
            protected=current_jobs().filter(pk__in=ids).values('pk')
            rows=list(candidates.filter(pk__in=ids).exclude(pk__in=protected)
                      .select_for_update(of=('self',),skip_locked=True)
                      .only('id','state','kind').order_by('pk'))
            if rows:
                now=timezone.now()
                Review.objects.filter(job_id__in=[row.pk for row in rows if row.kind=='adopt'],
                    state__in=['pending','preparing','approved','retrying'],held_location__isnull=True
                ).update(state='source_missing',updated_at=now)
                Job.objects.filter(pk__in=[row.pk for row in rows]).update(
                    state='superseded',error=message,updated_at=now,finished_at=now)
                Event.objects.bulk_create([Event(job=row,kind='superseded',message=message,
                    data={'previous_state':row.state}) for row in rows])
        yield len(rows)


def ready_jobs(control, now, paused_types):
    """Shared admission filters. Only claim() locks and assigns work."""
    if control.setup_phase != 'ready' or control.paused or not control.adoption_scanned or control.adoption_error or MaintenanceEvent.objects.filter(kind='restore',state__in=['queued','running']).exists():
        return Job.objects.none()
    qs = current_jobs().filter(state='queued', available_at__lte=now).exclude(kind__in=paused_types.split(','))
    if current_jobs().filter(kind='adopt',blocking_adoption=True,state__in=['queued','running','failed']).exists():
        qs = qs.filter(kind='adopt',blocking_adoption=True)
    # Expansion must finish before metadata children start changing group
    # observations. Ordinary raw/adoption/publication jobs remain claimable.
    if MaintenanceEvent.objects.filter(kind='album_metadata_request',state__in=['queued','running']).exists():
        qs=qs.exclude(kind='metadata_update')
    return qs


def has_ready_work(config):
    return ready_jobs(Control.objects.get(pk=1), timezone.now(), config['PAUSED_JOB_TYPES']).exists()


@transaction.atomic
def claim(worker, *, prefer_waiting=False):
    from .configuration import effective
    control = Control.objects.select_for_update().get(pk=1)
    now = timezone.now()
    qs = ready_jobs(control, now, effective()['PAUSED_JOB_TYPES'])
    ready=qs.select_for_update(skip_locked=True, of=('self',))
    job=None
    if prefer_waiting:
        job=ready.filter(available_at__lte=now-LONG_WAIT).order_by('available_at','pk').first()
    waited=job is not None
    if job is None:
        job=ready.order_by('-priority','created_at','pk').first()
    if job is None:
        return None
    job.token = uuid.uuid4()
    job.state = 'running'
    job.finished_at = None
    job.worker = worker
    job.attempts += 1
    job.lease_until = timezone.now() + timedelta(seconds=LEASE_SECONDS)
    job.error = ''
    job.save(update_fields=['token','state','finished_at','worker','attempts','lease_until','error','updated_at'])
    Attempt.objects.create(job=job, number=job.attempts, token=job.token)
    Event.objects.create(job=job, kind='claim', message='Worker started', data={'worker': worker,'selection':'oldest_ready' if waited else 'priority'})
    return job

def owned(job):
    return Job.objects.select_for_update().get(pk=job.pk, token=job.token, state='running')

@transaction.atomic
def checkpoint(job, step, progress, result):
    row = owned(job)
    row.step, row.progress, row.result = step, progress, result
    row.save(update_fields=['step','progress','result','updated_at'])
    Event.objects.create(job=row, kind='checkpoint', message=step, data={'progress': progress})
    job.step,job.progress,job.result=step,progress,result

def record_request_outcome(row,state,now=None):
    # Terminal outcome of this run is immutable, even if the ordinary Job
    # is retried/reused later. Automatic retry (queued) is not completion.
    if state not in ('queued','running'):
        MetadataRequestTask.objects.filter(job=row,outcome='active').update(outcome=state,finished_at=now or timezone.now(),message=row.step)


def finish_locked(row, state, error='', *, attempt_outcome=None, failure_category=''):
    now = timezone.now()
    Attempt.objects.filter(token=row.token).update(
        outcome=attempt_outcome or state, error=error, finished_at=now,
        failure_category=failure_category if state == 'failed' else '')
    row.state, row.error, row.token, row.lease_until = state, error, None, None
    row.finished_at = None if state in ('queued','running') else now
    row.save()
    record_request_outcome(row,state,now)
    Event.objects.create(job=row, kind=state, message=error or row.step)
    from . import worker_runtime
    # Update disposable session counters only after the durable outcome commits.
    transaction.on_commit(lambda: worker_runtime.outcome(row.pk, state))

@transaction.atomic
def fail(job, error, retries):
    row = owned(job)
    from .space import ScratchLimitExceeded
    if isinstance(error,ScratchLimitExceeded):
        # Retrying an unchanged single-track budget cannot admit this job.
        # Initial adoption failures must keep gating new raw work until
        # staff retry or explicitly defer the failed observation.
        state='failed' if row.kind=='adopt' and row.blocking_adoption else 'blocked'
        return finish_locked(row,state,str(error),failure_category='Scratch space limit')
    # Delay transient retries rather than hot-looping on an unavailable provider/source.
    row.available_at = timezone.now() + timedelta(seconds=min(300, 5 * 2 ** min(max(1,row.attempts-row.retry_baseline), 6)))
    from .providers import ProviderWait
    waiting=isinstance(error,ProviderWait)
    if waiting:
        if error.requested:
            row.available_at=max(row.available_at,error.until)
        else:
            # No request was made on this provider's cooldown. Preserve
            # prior failures without spending another automatic retry.
            row.retry_baseline=min(row.attempts,row.retry_baseline+1)
            row.available_at=error.until
    # Manual retry keeps all historical attempts and starts a fresh retry budget.
    baseline=row.retry_baseline
    conflict=FileOperation.objects.filter(job=row,state='conflict').exists()
    state='blocked' if conflict else 'queued' if row.attempts-baseline <= retries else 'failed'
    category = next((label for cls, label in (
        (ProviderWait, 'Provider delay'), (FileNotFoundError, 'Missing file'),
        (PermissionError, 'Permission denied'), (TimeoutError, 'Timeout'),
        (ConnectionError, 'Connection error'), (OSError, 'Other I/O error'),
        (ValueError, 'Invalid value')) if isinstance(error, cls)), 'Other exception')
    finish_locked(row,state,str(error)[:4000],failure_category=category,attempt_outcome='provider_wait' if waiting and state=='queued' else None)

@transaction.atomic
def recover():
    # Called only by the single supervisor holding the PostgreSQL session lock.
    # No surviving worker of a previous supervisor can own that process lock.
    for row in Job.objects.select_for_update().filter(state='running').iterator():
        # Keep earlier failures charged, but a supervisor restart is not a
        # processing failure. Preserve the checkpoint and all historical attempts.
        row.retry_baseline = min(row.attempts, row.retry_baseline + 1)
        row.worker = ''
        row.available_at = timezone.now()
        finish_locked(row, 'queued', 'Interrupted by application restart', attempt_outcome='interrupted')
    Worker.objects.all().update(state='offline', job=None)


@transaction.atomic
def heartbeat_batch(names, snapshot):
    """Renew only claims still owned by this snapshot, in a single short transaction."""
    ids = [job_id for job_id, token in snapshot.values()]
    claims = (Job.objects.select_for_update().filter(pk__in=ids, state='running')
              .order_by('pk').values_list('pk', 'worker', 'token'))
    current = {worker: pk for pk, worker, token in claims if snapshot.get(worker) == (pk, token)}
    now = timezone.now()
    if current:
        Job.objects.filter(pk__in=current.values()).update(lease_until=now + timedelta(seconds=LEASE_SECONDS))
    workers = [Worker(name=name, heartbeat=now, job_id=current.get(name),
                      state='working' if name in current else 'idle') for name in names]
    Worker.objects.bulk_create(workers, update_conflicts=True, unique_fields=['name'],
                               update_fields=['heartbeat', 'job', 'state'])


def show_activity(rows):
    """Attach short-lived supervisor labels without changing job checkpoints."""
    from .models import Statistics
    rows = [job for job in rows if job]
    for job in rows:
        job.step_label = job.step.replace('_',' ').capitalize()
    running=[job for job in rows if job.state=='running']
    if not running:return
    data=Statistics.objects.filter(pk='worker_storage',
        refreshed_at__gte=timezone.now()-timedelta(seconds=45)).values_list('data',flat=True).first()
    labels=(data or {}).get('activity',{})
    tasks=(data or {}).get('runtime',{}).get('tasks',{})
    for job in running:
        task=tasks.get(str(job.pk),{})
        if task.get('attempt')==job.attempts:
            job.task=task
        entry=labels.get(str(job.pk),{})
        if entry.get('attempt')==job.attempts:
            job.wait_reason=entry['label']


def explain_waits(rows):
    """Explain the same claim gates for a bounded page, without a query per job."""
    show_activity(rows)
    queued = [row for row in rows if row.state == 'queued']
    if not queued:
        return
    from .configuration import effective
    now = timezone.now()
    control = Control.objects.get(pk=1)
    config = effective()
    target = config['NUMBER_OF_WORKERS']
    if config['ADAPTIVE_WORKERS']:
        runtime = Statistics.objects.filter(pk='worker_storage',refreshed_at__gte=now-timedelta(seconds=45)).values_list('data',flat=True).first()
        target = min(target, (runtime or {}).get('runtime',{}).get('target',target))
    paused_types = set(config['PAUSED_JOB_TYPES'].split(','))
    active = set(MaintenanceEvent.objects.filter(kind__in=['restore', 'album_metadata_request'],
                 state__in=['queued', 'running']).values_list('kind', flat=True))
    current = set(current_jobs().filter(pk__in=[r.pk for r in queued]).values_list('pk', flat=True))
    adoption = current_jobs().filter(kind='adopt', blocking_adoption=True,
                                     state__in=['queued', 'running', 'failed']).exists()
    busy = Job.objects.filter(state='running').count()
    for row in queued:
        if row.pk not in current:
            reason = 'Source observation is no longer current. Check reconciliation.'
        elif 'restore' in active:
            reason = 'Database restore pending'
        elif control.paused:
            reason = 'Processing paused'
        elif control.adoption_error:
            reason = 'Library scan needs attention'
        elif not control.adoption_scanned:
            reason = 'Waiting for the initial library scan'
        elif not target:
            reason = 'Worker count is zero'
        elif row.kind in paused_types:
            reason = 'This job type is paused in Worker Manager'
        elif adoption and not (row.kind == 'adopt' and row.blocking_adoption):
            reason = 'Waiting for initial adoption. Check failed adoption jobs.'
        elif row.kind == 'metadata_update' and 'album_metadata_request' in active:
            reason = 'Preparing the album metadata request'
        elif row.available_at > now:
            reason = 'Waiting for related album evidence' if row.step=='waiting_for_album' else (
                'Retry delay' if row.attempts else 'Scheduled')
            if row.step=='waiting_for_provider':
                reason='Waiting for an identification provider'
            if row.step=='waiting_for_identity_search':
                search=(row.__dict__.get('result') or {}).get('frontier_search') or {}
                covered=search.get('covered'); required=search.get('required')
                reason='Continuing identification evidence search'
                if type(covered) is int and type(required) is int and 0<=covered<=required:
                    reason+=f' — {covered} of {required} editions accounted for'
                defective=search.get('defective')
                if type(defective) is int and defective>0:
                    reason+=f'; {defective} unresolved manifest defects'
            if row.error.startswith('MusicBrainz requested a delay.'):
                reason='Waiting for MusicBrainz retry'
        elif busy >= target:
            reason = 'All currently admitted worker slots are occupied'
            if row.available_at <= now-LONG_WAIT:
                reason += '. Eligible for oldest-ready pickup when a slot opens'
        elif row.available_at <= now-LONG_WAIT:
            reason = 'Eligible for oldest-ready pickup or normal priority'
        else:
            reason = 'Eligible for pickup in priority order'
        row.wait_reason = reason
        if row.available_at > now:
            row.wait_seconds = max(1, int((row.available_at - now).total_seconds() + .999))
