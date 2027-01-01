"""Short atomic claims, fenced checkpoints and durable attempt history."""
import random
import uuid
from datetime import timedelta
from typing import NamedTuple
from django.db import connection, transaction
from django.db.models import F, Q, Exists, OuterRef
from django.utils import timezone
from .models import Attempt, Control, Event, Job, Worker, Review, FileOperation, MaintenanceEvent, MetadataRequestTask, Statistics

LEASE_SECONDS = 90
FAIR_INTERVAL = 8
CLAIM_PROBES = 8
LONG_WAIT = timedelta(minutes=15)
SCRATCH_FAILURE = 'Scratch space limit'
MOVE_HOLDS = ('identity', 'content', 'receipt', 'missing', 'ambiguous')
INDIVIDUAL_PUBLICATION_STEPS = ('publication_adopted', 'withdrawal_blocked', *('move_review_' + code for code in MOVE_HOLDS))
# Existing failed jobs from before the typed move checks need the same
# individual inspection. Never use their error text to grant write authority.
LEGACY_MOVE_ERRORS = {
    'Directory no longer matches the recorded move and manifest.': 'identity',
    'Moved directory identity changed. Preserve the operation.': 'identity',
    'Original stage or file identities unavailable or changed. Inspect before proceeding.': 'receipt',
    'Directory differs from the intended manifest': 'content',
}


class PublicationMoveHold(ValueError):
    """A deterministic move check requires review, regardless of retry budget."""
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code if code in MOVE_HOLDS else 'ambiguous'


class AlbumContention(ValueError):
    """An album observation changed while the worker was comparing candidates."""
    messages = {
        'source_changed': 'The album observation changed.',
        'busy': 'Another operation is using album inputs.',
        'inputs_changed': 'The set of related files changed.',
        'evidence_changed': 'Related album evidence changed.',
    }

    def __init__(self, reason):
        self.reason = reason
        super().__init__(self.messages[reason])


def _yield_to_album(job, now):
    # Claim admission is already serialized by the control row. Only coalesce
    # retries after an actual conflict, never all files in a common raw folder.
    if job.step != 'waiting_for_album_inputs' or job.kind not in ('raw','adopt'):
        return False
    info = job.result.get('album_contention') or {}
    if info.get('attempt') != job.attempts or info.get('yields',0) >= 3:
        return False
    from .models import AlbumObservation
    keys = AlbumObservation.objects.filter(job=job).values('release','album','barcode').first()
    if not keys:
        return False
    related = Q(pk__in=[])
    for field, value in keys.items():
        if value:
            related |= Q(**{field:value})
    if not AlbumObservation.objects.filter(related,job__state='running').exists():
        return False
    info['yields'] = info.get('yields',0) + 1
    job.available_at = now + timedelta(seconds=random.randint(4,12))
    job.save(update_fields=['result','available_at','updated_at'])
    return True


class SkippedClaim(NamedTuple):
    job_id: uuid.UUID


def blocked_scratch_adoption():
    """Recognize a technical block without reopening a later staff decision."""
    attempt = Attempt.objects.filter(job_id=OuterRef('pk'), number=OuterRef('attempts'),
                                     outcome='blocked', failure_category=SCRATCH_FAILURE)
    # Older blocked attempts lost their category. Only accept the complete
    # scratch-limit diagnostic, never a generic space error or step label.
    legacy = Q(error__regex=(
        r'^This track needs about [0-9]+ MiB of scratch space\. MAX_SCRATCH_MIB is [0-9]+\. '
        r'Adjust the limit in Settings, then retry\.$'))
    return (Q(kind='adopt', state='blocked')
            & ~Q(step__in=('adoption_deferred', 'review_dismissed', 'review_source_missing'))
            & (Exists(attempt) | legacy))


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
                      .only('id','state','kind','attempts').order_by('pk'))
            if rows:
                now=timezone.now()
                from .identity_progress import IdentityProgress, dirty, terminal_jobs
                affected = Review.objects.select_for_update().filter(job_id__in=[row.pk for row in rows if row.kind=='adopt'],
                    state__in=['pending','preparing','approved','retrying'],held_location__isnull=True
                )
                # Snapshot the current, unheld review IDs before changing state.
                # A lazy subquery would no longer match after the transition.
                review_ids = list(affected.order_by('pk').values_list('pk', flat=True))
                Review.objects.filter(pk__in=review_ids).update(state='source_missing', updated_at=now)
                terminal_jobs(rows,'superseded')
                if IdentityProgress.objects.filter(review_id__in=review_ids,outcome='Pending').update(
                        status='', outcome='Unavailable',pending_trigger=None,updated_at=now):
                    dirty()
                Job.objects.filter(pk__in=[row.pk for row in rows]).update(
                    state='superseded',error=message,updated_at=now,finished_at=now)
                Event.objects.bulk_create([Event(job=row,kind='superseded',message=message,
                    data={'previous_state':row.state}) for row in rows])
        yield len(rows)


def ready_jobs(control, now, config):
    """Shared admission filters. Only claim() locks and assigns work."""
    if not config['NUMBER_OF_WORKERS'] or control.setup_phase != 'ready' or control.paused or not control.adoption_scanned or control.adoption_error or MaintenanceEvent.objects.filter(kind='restore',state__in=['queued','running']).exists():
        return Job.objects.none()
    qs = current_jobs().filter(state='queued', available_at__lte=now).exclude(kind__in=config['PAUSED_JOB_TYPES'].split(','))
    if current_jobs().filter(kind='adopt',blocking_adoption=True,state__in=['queued','running','failed']).exists():
        qs = qs.filter(kind='adopt',blocking_adoption=True)
    # Expansion must finish before metadata children start changing group
    # observations. Ordinary raw/adoption/publication jobs remain claimable.
    if MaintenanceEvent.objects.filter(kind='album_metadata_request',state__in=['queued','running']).exists():
        qs=qs.exclude(kind='metadata_update')
    return qs


def has_ready_work(config):
    return ready_jobs(Control.objects.get(pk=1), timezone.now(), config).exists()


@transaction.atomic
def claim(worker, *, owner, retiring, prefer_waiting=False, after_exclusion=False, skipped=()):
    from .configuration import effective
    control = Control.objects.select_for_update().get(pk=1)
    config = effective()
    slot = int(worker.removeprefix('worker-'))
    if retiring() or not 0 <= slot < config['NUMBER_OF_WORKERS']:
        return None
    now = timezone.now()
    qs = ready_jobs(control, now, config)
    if skipped:
        qs = qs.exclude(pk__in=skipped)
    ready=qs.select_for_update(skip_locked=True, of=('self',))
    job=None
    if after_exclusion:
        # Deferring a raw job puts it behind every already-ready candidate,
        # even if its one-second delay expires before the next claim.
        job=ready.order_by('available_at','pk').first()
    elif prefer_waiting:
        job=ready.filter(available_at__lte=now-LONG_WAIT).order_by('available_at','pk').first()
    waited=job is not None
    if job is None and not after_exclusion:
        job=ready.order_by('-priority','created_at','pk').first()
    if job is None or retiring():
        return None
    # The lock holder's PostgreSQL session identity is this supervisor's
    # generation. A pooled claim session must never inherit that authority.
    with connection.cursor() as cursor:
        cursor.execute('''SELECT 1 FROM pg_locks l JOIN pg_stat_activity a ON a.pid=l.pid
            WHERE l.locktype='advisory' AND l.granted AND l.mode='ExclusiveLock'
              AND l.database=a.datid AND a.datname=current_database()
              AND l.classid=0 AND l.objid=714203501 AND l.objsubid=1
              AND a.pid=%s AND a.backend_start=%s''', owner)
        if cursor.fetchone() is None:
            raise RuntimeError('Supervisor session no longer owns this queue')
    if retiring():
        return None
    if job.kind == 'raw' and job.location_id and not job.result.get('metadata_copy'):
        # Discovery may not have retired a newly excluded observation yet.
        # Leave recoverable intents and independent holds available.
        from .discovery import excluded_path, exclusion_patterns
        loc = job.location
        if ((loc.root != config['RAW_FILES_DIRECTORY_PATH'] or
             excluded_path(loc.relative_path, exclusion_patterns(config['DISCOVERY_EXCLUDE_GLOBS'])))
                and current_jobs().filter(pk=job.pk, has_hold=False, has_operation=False).exists()):
            job.available_at = timezone.now() + timedelta(seconds=min(30, config['DISCOVERY_INTERVAL_SECONDS']))
            job.save(update_fields=['available_at', 'updated_at'])
            return SkippedClaim(job.pk)
    if _yield_to_album(job, now):
        return SkippedClaim(job.pk)
    if job.step in ('identity_pending','review_hold_disabled'):
        # Startup may requeue a blocked identity hold after writes become available.
        from .identity_progress import resume_retry
        resume_retry(job,None)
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
    token = row.token
    Attempt.objects.filter(token=token).update(
        outcome=attempt_outcome or state, error=error, finished_at=now,
        failure_category=failure_category if state in ('failed','blocked') else '')
    row.state, row.error, row.token, row.lease_until = state, error, None, None
    row.finished_at = None if state in ('queued','running') else now
    row.save()
    if state in ('failed','blocked','cancelled','superseded') and row.kind in ('raw','adopt'):
        from .identity_progress import terminal_jobs
        terminal_jobs([row],state)
    record_request_outcome(row,state,now)
    Event.objects.create(job=row, kind=state, message=error or row.step)
    from . import worker_runtime
    # Update disposable session counters only after the durable outcome commits.
    transaction.on_commit(lambda pk=row.pk: worker_runtime.outcome(pk, token, state))
    # Album and frontier parking also remove a peer from consideration. Wait
    # for the commit so concurrent final peers can see each other's outcome.
    if (row.kind in ('raw', 'adopt') and row.identification_scope and
            (state not in ('queued', 'running') or attempt_outcome == 'album_wait'
             or (attempt_outcome in ('provider_wait','search_wait') and row.step in ('waiting_for_identity_search','waiting_for_provider')))):
        from .identification_wait import wake_album_waiters
        transaction.on_commit(lambda kind=row.kind, scope=row.identification_scope:
                              wake_album_waiters(kind, scope), robust=True)

def committed_success(job):
    """An older completion stays authoritative even after a later retry."""
    return Attempt.objects.filter(job_id=job.pk, token=job.token, number=job.attempts,
                                  outcome='succeeded', finished_at__isnull=False).exists()


def record_deferred_cleanup(job):
    try:
        Event.objects.create(job_id=job.pk, kind='cleanup_deferred',
            message='Processing succeeded. Inspect the operation journal before cleanup.',
            data={'attempt': job.attempts})
    except Exception:
        # A best-effort note must not turn a proven success into another run.
        import logging
        logging.getLogger(__name__).exception('Could not record deferred cleanup for job %s', job.pk)


@transaction.atomic
def fail(job, error, retries):
    row = owned(job)
    if row.kind == 'publish' and isinstance(error, PublicationMoveHold):
        # Preserve checkpoints, stage journals and destination reservations.
        # Only the ordinary signed individual retry may request a fresh check.
        row.step = 'move_review_' + error.code
        return finish_locked(row, 'blocked', str(error)[:4000], failure_category='Album move ' + error.code)
    from .space import ScratchLimitExceeded
    if isinstance(error,ScratchLimitExceeded):
        # Retrying an unchanged single-track budget cannot admit this job.
        # A later full inventory can make an online adoption mandatory.
        # Keep both kinds of adoption retryable as the same technical failure.
        state='failed' if row.kind=='adopt' else 'blocked'
        return finish_locked(row,state,str(error),failure_category=SCRATCH_FAILURE)
    conflict=FileOperation.objects.filter(job=row,state='conflict').exists()
    if isinstance(error,AlbumContention) and row.kind in ('raw','adopt') and not conflict:
        # The decision transaction rolled back. The verified audio checkpoint
        # remains usable, but the next pass must collect and fence fresh peers.
        previous=row.result.get('album_contention') or {}
        count=previous.get('count',0)+1 if previous.get('attempt')==row.attempts-1 else 1
        window=min(300, 8 * 2 ** min(count-1,6))
        delay=random.randint(window//2,window)
        row.result['album_contention']=dict(count=count,reason=error.reason,
            delay_seconds=delay,attempt=row.attempts)
        row.available_at=timezone.now()+timedelta(seconds=delay)
        row.retry_baseline=min(row.attempts,row.retry_baseline+1)
        row.step='waiting_for_album_inputs'
        row.worker=''
        note = 'Repeated album contention. ' if count>=4 else ''
        return finish_locked(row,'queued',f'{note}{error} Will compare again after {delay} seconds.',
                             attempt_outcome='album_busy')
    if row.kind in ('raw','adopt'):
        from .identification_failures import capture
        if capture(row,error):
            return finish_locked(row,'blocked' if conflict else 'failed',
                'Internal identification error. Check the diagnostic export before retrying.',
                failure_category='Identification error')
    # PostgreSQL string truncation cannot resolve by retrying identical input.
    if any(getattr(exc,'sqlstate',None)=='22001' for exc in (error,error.__cause__)):
        return finish_locked(row,'blocked' if conflict else 'failed',
            'Database value too long (SQLSTATE 22001). Check the field length before retrying.',
            failure_category='Database value too long')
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
    # The caller also holds the exclusive worker reconciliation barrier.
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
    claims = (Job.objects.select_for_update(skip_locked=True).filter(pk__in=ids, state='running')
              .order_by('pk').values_list('pk', 'worker', 'token'))
    current = {worker: pk for pk, worker, token in claims if snapshot.get(worker) == (pk, token)}
    # A skipped job may be inside a long registration transaction. Preserve
    # its last worker assignment and heartbeat, without waiting on its FK.
    uncertain = {key for key in snapshot if key not in current}
    if uncertain:
        visible = Job.objects.filter(pk__in=[snapshot[key][0] for key in uncertain],
                                     state='running').values_list('pk','worker','token')
        uncertain = {worker for pk,worker,token in visible if snapshot.get(worker) == (pk,token)}
    now = timezone.now()
    if current:
        Job.objects.filter(pk__in=current.values()).update(lease_until=now + timedelta(seconds=LEASE_SECONDS))
    workers = [Worker(name=name, heartbeat=now, job_id=current.get(name),
                      state='working' if name in current else 'idle') for name in names if name not in uncertain]
    Worker.objects.bulk_create(workers, update_conflicts=True, unique_fields=['name'],
                               update_fields=['heartbeat', 'job', 'state'])
    return uncertain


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


def _search_progress(rows):
    # Queue pages and live detail polling defer the full result. Read only
    # the checkpoint, once per page, and ignore changed or malformed rows.
    # A resumed worker checkpoints audio_analyzed while comparing its next
    # batch. Keep showing the previous completed batch during that work.
    pending = [row for row in rows if (
        row.step=='waiting_for_identity_search' and row.state in ('queued','running')
        or row.step=='audio_analyzed' and row.state=='running' and row.attempts>1)]
    deferred = [row.pk for row in pending if 'result' not in row.__dict__]
    saved = {(pk,stamp):info for pk,stamp,info in Job.objects.filter(pk__in=deferred)
             .values_list('pk','updated_at','result__frontier_search')} if deferred else {}
    for row in pending:
        info = saved.get((row.pk,row.updated_at)) if 'result' not in row.__dict__ else (
            row.result.get('frontier_search') if isinstance(row.result,dict) else None)
        if not isinstance(info,dict):
            continue
        covered,required = info.get('covered'),info.get('required')
        if not (type(covered) is int and type(required) is int and 0<=covered<=required and required>0):
            continue
        windows,defective,effort = info.get('windows'),info.get('defective'),info.get('effort')
        row.search_progress = dict(covered=covered,required=required,remaining=required-covered,
            windows=windows if type(windows) is int and windows>0 else None,
            defective=defective if type(defective) is int and defective>0 else None,
            effort=effort.capitalize() if effort in ('standard','thorough','exhaustive') else '')


def explain_waits(rows):
    """Explain the same claim gates for a bounded page, without a query per job."""
    show_activity(rows)
    _search_progress(rows)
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
            if row.step=='waiting_for_album_inputs':
                reason='Waiting for stable album inputs'
            if row.step=='waiting_for_slot':
                reason='Waiting for a shared MusicBrainz lookup or request slot'
            if row.step=='waiting_for_provider':
                reason='Waiting for an identification provider'
            if row.step=='waiting_for_identity_search':
                reason='Continuing identification evidence search'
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
