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


def constrained(job):
    # Unknown historical actions remain protected.
    return ReviewDecision.objects.filter(review__job=job).exclude(
        decision__action__in=['retry','reconsider','automatic_reconsider']).exists()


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
    ).exclude(pk=job.pk).exclude(result__has_key='album_wait')
    if job.kind=='adopt' and job.blocking_adoption:
        peers=peers.filter(blocking_adoption=True)
    return peers.exists()


def should_defer(job,config,summary):
    return (enabled(job,config) and 'album_wait' not in job.result
            and not summary.get('incomplete') and not summary.get('conflicts')
            and not constrained(job)
            and pending(job))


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
