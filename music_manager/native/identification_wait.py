"""One bounded, resumable reconsideration. Never sleep on a worker lease."""
from datetime import timedelta
from django.db import transaction
from django.db.models import F
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from . import queue
from .models import Attempt, Event, Job, ReviewDecision

DELAY=timedelta(seconds=45)
WINDOW=timedelta(minutes=5)
WAKE_BATCH=32
FRONTIER_WINDOWS=48
FRONTIER_DEADLINE=timedelta(minutes=90)


def protected_decisions():
    # Missing/unknown actions are protected too (JSON key comparisons can be NULL).
    from django.db.models import Q, Case, When, Value, BooleanField, Exists, OuterRef, CharField
    from django.db.models.functions import Cast
    from django.db.models.fields.json import KeyTextTransform
    from .identity_progress import RETRY_STATES
    base=Q(decision__action__in=['retry','reconsider','automatic_reconsider'])
    resumed=Q(decision__action='queue_retry',decision__version=2)
    earlier=ReviewDecision.objects.filter(review_id=OuterRef('review_id'),pk__lt=OuterRef('pk'),
        actor__isnull=True,decision__action='retry_outcome',decision__version=2,
        decision__outcome__in=list(RETRY_STATES.values())).alias(
            linked_id=KeyTextTransform('retry_event','decision'),
            prior_label=KeyTextTransform('outcome','decision')).filter(
                linked_id=KeyTextTransform('previous_retry_event',OuterRef('decision')),
                prior_label=KeyTextTransform('prior_outcome',OuterRef('decision')))
    routine=base | (resumed & Exists(earlier))
    # Only a generated result linked to a prior request on this very review
    # is bookkeeping. Never trust an action string as proof of origin.
    paired = ReviewDecision.objects.filter(base | resumed,review_id=OuterRef('review_id'),
        pk__lt=OuterRef('pk')).alias(event_text=Cast('pk',CharField())).filter(
            event_text=KeyTextTransform('retry_event',OuterRef('decision')))
    allowed=Q(decision__outcome__in=['Pending','Recovered','Automatic'])
    for state,outcome in RETRY_STATES.items():
        allowed |= Q(decision__version=2,decision__job_state=state,decision__outcome=outcome)
    result = Q(actor__isnull=True,decision__action='retry_outcome') & allowed & Exists(paired)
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


def _active_peers(kind, scope):
    return Job.objects.filter(identification_scope=scope,
        kind=kind,state__in=('queued','running'),location__present=True,
        generation=F('location__generation'),signature=F('location__signature')
    ).exclude(result__has_key='album_wait').exclude(step__in=('waiting_for_identity_search','waiting_for_provider'))


def pending(job):
    # Do not wait on other deferred jobs. Initial adoption cannot wait on a
    # nonblocking job that the queue would hold until initial adoption drains.
    peers=_active_peers(job.kind, job.identification_scope).exclude(pk=job.pk)
    if job.kind=='adopt' and job.blocking_adoption:
        peers=peers.filter(blocking_adoption=True)
    return peers.exists()


@transaction.atomic
def wake_album_waiters(kind, scope):
    """Advance only the next poll. Admission and still_waiting recheck current work."""
    from django.db.models import Exists, OuterRef, Q
    now = timezone.now()
    # Both subqueries use the same indexed scope, independent of the individual
    # waiter. A parked row already excludes itself from the peer set.
    peers = _active_peers(kind, scope)
    resolved = Q(~Exists(peers))
    if kind == 'adopt':
        resolved |= Q(~Exists(peers.filter(blocking_adoption=True)), blocking_adoption=True)
    # A failed attempt can leave the old step and album marker behind. Never
    # shorten a retry or cooldown based on those fields alone.
    parked = Attempt.objects.filter(job_id=OuterRef('pk'), number=OuterRef('attempts'),
                                    outcome='album_wait', finished_at__isnull=False)
    waiters = Job.objects.filter(resolved, Exists(parked), kind=kind, identification_scope=scope,
        state='queued', step='waiting_for_album', result__has_key='album_wait',
        token__isnull=True, worker='', error='', available_at__gt=now)
    # Discovery exclusions can reschedule a job without creating an attempt.
    # Only advance the exact poll we set. Older, busy and excess rows keep
    # their ordinary timed fallback.
    rows = waiters.select_for_update(skip_locked=True).values_list(
        'pk', 'available_at', 'result__album_wait__poll_at')[:WAKE_BATCH]
    ids = [pk for pk, scheduled, poll in rows if scheduled.isoformat() == poll]
    if ids:
        Job.objects.filter(pk__in=ids).update(available_at=now, updated_at=timezone.now())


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
    row.result['album_wait']['poll_at']=row.available_at.isoformat()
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
    if job.step=='waiting_for_provider' and job.result.get('waiting_provider'):
        from .provider_outage import postpone
        return postpone(job,config)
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


@transaction.atomic
def yield_before_lookup(job):
    """Resume from verified audio through ordinary admission, without spending a retry."""
    row = queue.owned(job)
    if (row.kind != 'raw' or row.attempts != 1 or row.step != 'audio_analyzed'
            or row.progress != 60 or not row.result.get('analysis', {}).get('sha256')):
        raise ValueError('No fresh audio checkpoint for scheduling')
    row.step = 'waiting_for_slot'
    row.worker = ''
    row.available_at = timezone.now() + timedelta(seconds=2)
    row.retry_baseline = min(row.attempts, row.retry_baseline + 1)
    Event.objects.create(job=row, kind='provider_slot_wait',
                         message='Resuming from verified audio after MusicBrainz contention')
    queue.finish_locked(row, 'queued', attempt_outcome='provider_wait')


def retry_provider(row, review, config, data):
    """Only park unresolved work. Keep the protected source and completed analysis."""
    summary=data.get('album_context',{})
    acoustic=data.get('acoustid',{})
    if (config.get('IDENTIFY_MUSICBRAINZ')!='standard' or config.get('IDENTIFY_PROFILE')=='review'
            or constrained(row)):
        return False
    provider=summary.get('temporary_provider')
    from . import provider_outage
    if not provider and config.get('IDENTIFY_ACOUSTID') and (
            acoustic.get('transient') or provider_outage.acoustic_gap(data)):
        provider='acoustid'
    if not provider:
        return False
    count=row.result.get('provider_retries',0)
    wait=(acoustic if provider=='acoustid' else summary).get('provider_wait') or {}
    deadline=None
    if isinstance(wait,dict) and wait.get('provider')==provider:
        try:
            deadline=parse_datetime(wait.get('until',''))
        except (TypeError,ValueError,OverflowError):
            pass
        if deadline and timezone.is_naive(deadline):
            deadline=None
    shared = bool(deadline and wait.get('requested') is False)
    now=timezone.now()
    from .models import ProviderLimit
    limit=ProviderLimit.objects.filter(pk=provider).first()
    until=limit.next_request if limit else None
    circuit=provider_outage.until(limit.health.get('circuit',{})) if limit else None
    if circuit and circuit>now:
        shared=True
        deadline=max(deadline or now,circuit)
    if not shared and count>=config['PROCESSING_MAX_RETRIES']:
        return False
    end=parse_datetime(row.result.get('provider_deadline','')) or now+provider_outage.MAX_WAIT
    if now>=end:
        return False
    row.available_at=max(until or now,deadline or now,now+timedelta(seconds=min(300,15*2**min(count,5))))
    review.state='retrying'
    review.save(update_fields=['state','updated_at'])
    if not shared:
        count += 1
    row.available_at=min(end,row.available_at)
    row.result={**row.result,'provider_retries':count,'waiting_provider':provider,
                'provider_poll':row.available_at.isoformat(),'provider_deadline':end.isoformat()}
    row.step='waiting_for_provider'
    row.worker=''
    row.retry_baseline=min(row.attempts,row.retry_baseline+1)
    Event.objects.create(job=row,kind='provider_retry',
                         message='Waiting for shared provider cooldown' if shared else 'Waiting for identification provider',
                         data={'provider':provider,'retry':count,'shared':shared,'until':row.available_at.isoformat()})
    queue.finish_locked(row,'queued',attempt_outcome='provider_wait')
    return True


SEARCH_LIMITS={'standard':64,'thorough':192,'exhaustive':None}


def effort(config):
    value=config.get('IDENTIFY_SEARCH_EFFORT')
    return value if value in SEARCH_LIMITS else 'standard'


FINISH_EXTENSION=12


def allowance(config,job,campaign=None):
    from .identification_evidence import ENGINE
    prior=job.result.get('frontier_search') or {}
    used=prior.get('spent',0) if isinstance(prior,dict) and prior.get('engine')==ENGINE else 0
    limit=SEARCH_LIMITS[effort(config)]
    if limit is None:
        return 96
    if (used==limit and campaign and prior.get('campaign')==campaign
            and prior.get('effort')==effort(config)):
        extra=prior.get('extension')
        if type(extra) is int and 0<extra<=FINISH_EXTENSION:
            return extra
    return max(0,limit-used)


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
    best = (config.get('IDENTIFY_PROFILE')=='best_match' and config.get('IDENTIFY_SECOND_PASS',True)
            and config.get('IDENTIFY_MUSICBRAINZ','standard')=='standard')
    if (row.kind != 'raw' or not (best or enabled(row,config)) or constrained(row)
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
        # A sibling may settle while a large search is queued. Only carry
        # the time and work budget over. Coverage always comes from the
        # current pass, whose comparisons have independently revalidated.
        changed=saved['campaign']!=campaign
        resets=saved.get('scope_changes',0)
        if (type(resets) is not int or resets<0
                or (changed and (not best or resets>=2 or not positive.get('built')))
                or started is None or started.tzinfo is None or started>now
                or now>=started+FRONTIER_DEADLINE or type(count) is not int
                or not 0<=count<FRONTIER_WINDOWS or type(prior) is not int
                or (not changed and covered<=prior)):
            return False
    except (KeyError,TypeError,ValueError):
        return False
    spent=saved.get('spent',0)
    if type(spent) is not int or spent<0:
        return False
    spent+=max(1,positive.get('charged',max(positive.get('live',0),positive.get('built',0))))
    level=effort(config)
    limit=SEARCH_LIMITS[level]
    extension=0
    # Do not chase large unchanged membership lists after a full unproductive
    # window. Never call the remaining unexamined editions negative evidence.
    dry = (saved.get('dry_windows',0) if not changed else 0)
    dry = dry if type(dry) is int and dry>=0 else 0
    dry = dry+1 if positive.get('new_hypotheses')==0 and positive.get('charged',0)>=16 else 0
    no_leads=(work.get('remaining_supported')==0 and work.get('remaining_layout_match')==0
              and not work.get('defective') and gaps=={'fallback_limit'})
    if (best and level=='standard' and required-covered>FINISH_EXTENSION
            and (dry>=2 or dry and ((no_leads and required-covered>16)
                 or positive.get('viable_hypotheses')==0 and required-covered>64))):
        summary['search_stop']='unproductive_window'
        return False
    if limit is not None and spent>=limit:
        # A single small final window only when every comparison can
        # still be accounted for. No extension for gaps, churn or defects.
        if (spent!=limit or saved.get('extension') or changed
                or gaps!={'fallback_limit'} or work.get('defective')
                or not 0<required-covered<=FINISH_EXTENSION
                or positive.get('uncertified') or positive.get('not_stored')
                or not positive.get('built')):
            summary['search_stop']='effort_limit'
            return False
        extension=required-covered
    count+=1
    # Yield the worker immediately. A provider cooldown is governed by
    # retry_provider and shared request admission, never by this transaction.
    row.available_at=now
    review.state='retrying'
    review.save(update_fields=['state','updated_at'])
    row.result={**row.result,'frontier_search':dict(saved,windows=count,dry_windows=dry,spent=spent,effort=level,campaign=campaign,scope_changes=resets+int(changed),
                covered=covered,required=required,extension=extension,components=positive.get('components',{}),
                defective=work.get('defective',0),searchable=work.get('searchable',0)),
                'frontier_retries':count}
    row.step='waiting_for_identity_search'
    row.worker=''
    row.retry_baseline=min(row.attempts,row.retry_baseline+1)
    Event.objects.create(job=row,kind='identity_search_wait',
        message='Continuing identification evidence search (not a provider error)',
        data={'window':count,'covered':covered,'required':required,'remaining':required-covered,'defective':work.get('defective',0),
              'searchable':work.get('searchable',0)})
    queue.finish_locked(row,'queued',attempt_outcome='search_wait')
    return True
