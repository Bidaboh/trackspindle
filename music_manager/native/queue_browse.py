"""Queue-only filter, display and bounded navigation helpers."""
from hashlib import sha256
from urllib.parse import urlencode
from django.core import signing
from django.db.models import Count, Exists, OuterRef, Q
from django.utils import timezone
from .configuration import JOB_TYPES
from .models import FileOperation, Job
from .queue import current_jobs, INDIVIDUAL_PUBLICATION_STEPS, LEGACY_MOVE_ERRORS

STATES = ('running', 'queued', 'failed', 'blocked', 'review', 'succeeded', 'cancelled', 'superseded')
RETRY_STATES = ('failed', 'blocked', 'cancelled')
EDITION_WORK = ('publish', 'metadata_update')
RETRY_GROUPS = {
    'enrich': (('enrichment_track_id',), 'track enrichment'),
    'enrich_artist': (('enrichment_artist_id',), 'artist enrichment'),
    'metadata_update': (('result__track_id', 'result__asset_id'), 'metadata update for this track and asset'),
}
SIZES = (25, 50, 100, 200)
ORDERS = {'finished': ('-finished_at', '-created_at', 'pk'),
          'recent': ('-created_at', 'pk'), 'priority': ('-priority', 'created_at', 'pk')}


def filters(data):
    kind, state, sort = data.get('kind', ''), data.get('state', ''), data.get('sort', 'finished')
    try:
        size = int(data.get('size', 50))
    except (ValueError, TypeError):
        size = 50
    return {'q': data.get('q', '').strip(), 'kind': kind if kind in JOB_TYPES else '',
            'state': state if state in STATES else '', 'sort': sort if sort in ORDERS else 'finished',
            'size': size if size in SIZES else 50}


def matching(scope, qs=None):
    import uuid
    qs = Job.objects.all() if qs is None else qs
    if scope['state']:
        qs = qs.filter(state=scope['state'])
    if scope['kind']:
        qs = qs.filter(kind=scope['kind'])
    query = scope['q']
    if query:
        predicate = (Q(location__relative_path__icontains=query) | Q(edition__title__icontains=query)
                     | Q(enrichment_artist__name__icontains=query) | Q(enrichment_track__title__icontains=query))
        try:
            predicate |= Q(pk=uuid.UUID(query))
        except ValueError:
            pass
        qs = qs.filter(predicate)
    return qs


def version(job):
    # Staff recovery advances this revision with each journal write, even
    # when a failed rollback leaves the job and intent states unchanged.
    return [str(job.pk), job.state, job.updated_at.isoformat()]


def checkbox_signer(actor):
    # A stable value avoids a new row fragment on each live poll. The
    # submitted version still has to match the current database row.
    return signing.Signer(salt=f'native.queue.displayed-retry-v2-{actor}')


def retry_predicates():
    """One admission policy for counts, row offers and locked retries."""
    active = Job.objects.filter(state__in=('queued', 'running'))
    edition = active.filter(edition_id=OuterRef('edition_id'))
    busy = (Q(kind='publish') & Exists(edition.filter(kind__in=EDITION_WORK))
            | Q(kind='metadata_update') & Exists(edition.filter(kind='publish')))
    for kind, (fields, _) in RETRY_GROUPS.items():
        same_owner = {field: OuterRef(field) for field in fields}
        busy |= Q(kind=kind) & Exists(active.filter(kind=kind, **same_owner))

    outstanding = FileOperation.objects.filter(state__in=('pending', 'conflict'))
    peer = outstanding.filter(resource_key=OuterRef('resource_key')).exclude(pk=OuterRef('pk'))
    conflict = FileOperation.objects.filter(job_id=OuterRef('pk'), state='conflict').filter(Exists(peer))
    others = outstanding.exclude(job_id=OuterRef('pk'))
    occupied = (Q(Exists(conflict))
                | Q(kind='publish') & Exists(others.filter(job__kind__in=EDITION_WORK,
                                                          job__edition_id=OuterRef('edition_id')))
                | Q(kind='metadata_update') & Exists(others.filter(details__track=OuterRef('result__track_id'))))
    return busy, occupied


def retryable_jobs():
    """Bulk selection only. An individual signed retry can recheck a held move."""
    busy, occupied = retry_predicates()
    individual = Q(kind='publish') & (Q(step__in=INDIVIDUAL_PUBLICATION_STEPS) | Q(error__in=tuple(LEGACY_MOVE_ERRORS)))
    return current_jobs().filter(state__in=RETRY_STATES).exclude(busy | occupied | individual)


def retry_blocker(job, *, bulk=False):
    if bulk and job.kind == 'publish' and (job.step in INDIVIDUAL_PUBLICATION_STEPS or job.error in LEGACY_MOVE_ERRORS):
        return 'Inspect the album move in Processing Details. This publication requires an individual retry.'
    busy, occupied = retry_predicates()
    status = current_jobs().filter(pk=job.pk, state=job.state, state__in=RETRY_STATES,
                                   updated_at=job.updated_at).annotate(
        retry_busy=busy, retry_occupied=occupied).values_list('retry_busy', 'retry_occupied').first()
    if status is None:
        return 'The job or source observation changed. Check the current job before retrying.'
    if status[0]:
        return 'Another job for this target is queued or running. Wait for it to finish before retrying.'
    if status[1]:
        return 'Another intent owns this destination or related work. Check file operations in System first.'
    return ''


def selection_conflict(jobs):
    """Check the exact proposed set, including owners split across preparation pages."""
    # Multiple disjoint metadata groups on an edition are fine. A publication
    # needs the whole edition to itself, including any other publication.
    album = jobs.filter(kind__in=EDITION_WORK).values('edition_id').annotate(
        total=Count('pk'), publications=Count('pk', filter=Q(kind='publish'))
    ).filter(total__gt=1, publications__gt=0).order_by('edition_id').first()
    if album:
        edition = album['edition_id']
        return (f'Edition {edition} has a selected publication and other selected work. '
                'Select only one publication or only metadata updates for this edition.')
    for kind, (fields, label) in RETRY_GROUPS.items():
        group = jobs.filter(kind=kind).values(*fields).annotate(
            total=Count('pk')).filter(total__gt=1).order_by(*fields).first()
        if group:
            owner = ' / '.join(str(group[field]) for field in fields)
            return f'Multiple jobs target the same {label} ({owner}). Select only one of them.'
    return ''


def eligible(scope, cutoff=None):
    qs = matching(scope, retryable_jobs())
    if cutoff is not None:
        qs = qs.filter(created_at__lte=cutoff, updated_at__lte=cutoff)
    return qs


def url_params(scope, data=None):
    params = dict(scope)
    if data is not None and data.get('cursor'):
        params['cursor'] = data['cursor']
    return urlencode(params)


def count_sample(request, scope, history, pinned, live):
    """Exact count on ordinary navigation only; never scan on live polling."""
    key = sha256(urlencode(scope).encode()).hexdigest()
    samples = request.session.get('queue_count_samples', {})
    sample = samples.get(key)
    now = timezone.now()
    if not live and (not sample or now.timestamp() - sample['at'] > 60 or request.GET.get('recount') == '1'):
        sample = {'history': history.count(), 'at': now.timestamp()}
        samples = {k: v for k, v in samples.items() if k != key}
        samples[key] = sample
        request.session['queue_count_samples'] = dict(list(samples.items())[-8:])
    if not sample:
        return {'history': None, 'pages': None, 'sampled_at': None, 'stale': False}
    from datetime import datetime, timezone as utc
    count = sample['history']
    return {'history': count, 'total': count + pinned,
            'pages': max(1, (count + scope['size'] - 1) // scope['size']),
            'sampled_at': datetime.fromtimestamp(sample['at'], tz=utc.utc),
            'stale': now.timestamp() - sample['at'] > 60}


def return_query(raw):
    """Reconstruct only internal Queue filters and a subsequently checked cursor."""
    from django.http import QueryDict
    if not raw:
        return ''
    query = QueryDict(raw.lstrip('?'))
    return url_params(filters(query),query)


def detail_return_url(pk, raw):
    from django.urls import reverse
    query = return_query(raw)
    return reverse('job',args=[pk]) + ('?' + urlencode({'queue_return':query}) if query else '')
