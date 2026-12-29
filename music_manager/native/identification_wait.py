"""One bounded, resumable reconsideration. Never sleep on a worker lease."""
from datetime import timedelta
from django.db import transaction
from django.db.models import F
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from . import queue
from .models import Event, Job, ReviewDecision

DELAY=timedelta(seconds=45)
WINDOW=timedelta(minutes=5)
FRONTIER_WINDOWS=48
FRONTIER_DEADLINE=timedelta(minutes=90)


def protected_decisions():
    # Missing/unknown actions are protected too (JSON key comparisons can be NULL).
    from django.db.models import Q, Case, When, Value, BooleanField, Exists, OuterRef, CharField
    from django.db.models.functions import Cast
    from django.db.models.fields.json import KeyTextTransform
    routine = Q(decision__action__in=['retry','reconsider','automatic_reconsider'])
    # Only a generated result linked to a prior request on this very review
    # is bookkeeping. Never trust an action string as proof of origin.
    paired = ReviewDecision.objects.filter(routine,review_id=OuterRef('review_id'),
        pk__lt=OuterRef('pk')).alias(event_text=Cast('pk',CharField())).filter(
            event_text=KeyTextTransform('retry_event',OuterRef('decision')))
    result = Q(actor__isnull=True,decision__action='retry_outcome',
               decision__outcome__in=['Pending','Recovered','Automatic']) & Exists(paired)
    # CASE defaults to protected even for SQL NULL from a missing JSON key.
    return ReviewDecision.objects.alias(routine_event=Case(
        When(routine | result,then=Value(True)),default=Value(False),
        output_field=BooleanField())).filter(routine_event=False)


def constrained(job):
    return protected_decisions().filter(review__job=job).exists()


def enabled(job, config):
    return (job.identification_scope and config.get('IDENTIFY_SECOND_PASS', True)
            and config.get('IDENTIFY_FILENAME_HINTS',True)
            and config.get('IDENTIFY_MUSICBRAINZ','standard')=='standard'
            and config.get('IDENTIFY_PROFILE')!='review')


def pending(job):
    # Do not wait on other deferred jobs. Initial adoption cannot wait on a
    # nonblocking job that the queue would hold until initial adoption drains.
    peers=Job.objects.filter(identification_scope=job.identification_scope,
        kind=job.kind,state__in=('queued','running'),location__present=True,
        generation=F('location__generation'),signature=F('location__signature')
    ).exclude(pk=job.pk).exclude(result__has_key='album_wait').exclude(step='waiting_for_identity_search')
    if job.kind=='adopt' and job.blocking_adoption:
        peers=peers.filter(blocking_adoption=True)
    return peers.exists()


PASS_REASONS = ('disabled','already_waited','incomplete','conflicting','protected','waiting','no_pending_peers')


def should_defer(job,config,summary):
    if 'album_wait' in job.result:
        status = 'already_waited'
    elif not enabled(job,config):
        status = 'disabled'
    elif summary.get('incomplete'):
        status = 'incomplete'
    elif summary.get('conflicts'):
        status = 'conflicting'
    elif constrained(job):
        status = 'protected'
    else:
        status = 'waiting' if pending(job) else 'no_pending_peers'
    summary['pass_reason'] = status
    return status=='waiting'


def park(row,deadline):
    row.available_at=min(deadline,timezone.now()+DELAY)
    row.retry_baseline=min(row.attempts,row.retry_baseline+1)
    row.worker=''
    row.step='waiting_for_album'
    row.progress=70
    queue.finish_locked(row,'queued',attempt_outcome='album_wait')


def defer(row,review):
    # Both rows locked by review_source after securing the ordinary hold.
    deadline=timezone.now()+WINDOW
    review.state='retrying'
    review.save(update_fields=['state','updated_at'])
    row.result={**row.result,'album_wait':{'until':deadline.isoformat(),'review':str(review.pk)}}
    Event.objects.create(job=row,kind='album_wait',message='Waiting for related tracks before identity review')
    park(row,deadline)


def still_waiting(job,config):
    saved=job.result.get('album_wait')
    if not saved or job.step!='waiting_for_album' or not enabled(job,config):
        return False
    deadline=parse_datetime(saved['until'])
    if deadline<=timezone.now() or not pending(job):
        return False
    with transaction.atomic():
        row=queue.owned(job)
        park(row,deadline)
    return True


def retry_provider(row, review, config, data):
    """Only park unresolved work. Keep the protected source and completed analysis."""
    summary=data.get('album_context',{})
    acoustic=data.get('acoustid',{})
    if (config.get('IDENTIFY_MUSICBRAINZ')!='standard' or config.get('IDENTIFY_PROFILE')=='review'
            or constrained(row)):
        return False
    provider=summary.get('temporary_provider')
    if not provider and config.get('IDENTIFY_ACOUSTID') and acoustic.get('transient'):
        provider='acoustid'
    if not provider:
        return False
    count=row.result.get('provider_retries',0)
    shared = provider == 'musicbrainz' and summary.get('shared_cooldown')
    if not shared and count>=config['PROCESSING_MAX_RETRIES']:
        return False
    now=timezone.now()
    from .models import ProviderLimit
    until=ProviderLimit.objects.filter(pk=provider).values_list('next_request',flat=True).first()
    row.available_at=max(until or now,now+timedelta(seconds=min(300,15*2**min(count,5))))
    review.state='retrying'
    review.save(update_fields=['state','updated_at'])
    if not shared:
        count += 1
    row.result={**row.result,'provider_retries':count}
    row.step='waiting_for_provider'
    row.worker=''
    row.retry_baseline=min(row.attempts,row.retry_baseline+1)
    Event.objects.create(job=row,kind='provider_retry',
                         message='Waiting for shared MusicBrainz cooldown' if shared else 'Waiting for identification provider',
                         data={'provider':provider,'retry':count})
    queue.finish_locked(row,'queued',attempt_outcome='provider_wait')
    return True


def defer_frontier(row, review, config, data):
    """Bounded progress-only campaign, independent of processing failure retries."""
    summary = data.get('album_context') or {}
    frontier = summary.get('fallback') or {}
    positive = summary.get('positive_comparisons') or {}
    campaign = positive.get('campaign')
    gaps=set(summary.get('search_gaps') or {})
    # Known unusable individual manifests cannot settle identity, but must not
    # prevent acquisition of other manifests. No continuation for wider gaps.
    permitted={'fallback_limit','tracklist_shape','invalid_manifest','missing_release'}
    work=summary.get('frontier_work') or {}
    if (row.kind != 'raw' or not enabled(row,config) or constrained(row)
            or summary.get('conflicts') or summary.get('temporary_provider')
            or 'fallback_limit' not in gaps or not gaps <= permitted
            or not work.get('searchable')
            or not frontier.get('frontier_new') or not frontier.get('frontier_remaining')
            or not campaign):
        return False
    from .identification_evidence import ENGINE
    covered = positive.get('covered',0) + positive.get('certified_excluded',0)
    required = positive.get('required',0) + positive.get('certified_excluded',0)
    if not 0 < covered < required:
        return False
    now=timezone.now()
    saved=row.result.get('frontier_search') or {}
    if not isinstance(saved,dict):
        return False
    if saved.get('engine') != ENGINE:
        saved=dict(engine=ENGINE,campaign=campaign,started=now.isoformat(),windows=0,covered=0)
    # A changing peer/seed/manifest scope must not reset the same campaign
    # indefinitely. Human retry can explicitly start another search.
    try:
        started=parse_datetime(saved['started'])
        count=saved['windows']
        prior=saved['covered']
        if (saved['campaign']!=campaign or started is None or started.tzinfo is None
                or now>=started+FRONTIER_DEADLINE or type(count) is not int
                or not 0<=count<FRONTIER_WINDOWS or type(prior) is not int
                or covered<=prior):
            return False
    except (KeyError,TypeError,ValueError):
        return False
    count+=1
    row.available_at=now+DELAY
    review.state='retrying'
    review.save(update_fields=['state','updated_at'])
    row.result={**row.result,'frontier_search':dict(saved,windows=count,covered=covered,required=required,
                defective=work.get('defective',0),searchable=work.get('searchable',0)),
                'frontier_retries':count}
    row.step='waiting_for_identity_search'
    row.worker=''
    row.retry_baseline=min(row.attempts,row.retry_baseline+1)
    Event.objects.create(job=row,kind='identity_search_wait',
        message='Continuing identification evidence search (not a provider error)',
        data={'window':count,'covered':covered,'required':required,'remaining':required-covered,'defective':work.get('defective',0),
              'searchable':work.get('searchable',0)})
    # Retain the existing attempt outcome category for old statistics.
    queue.finish_locked(row,'queued',attempt_outcome='provider_wait')
    return True
