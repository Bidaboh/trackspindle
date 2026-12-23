"""Queue-only filter, display and bounded navigation helpers."""
from hashlib import sha256
from urllib.parse import urlencode
from django.db.models import Q
from django.utils import timezone
from .configuration import JOB_TYPES
from .models import Job
from .queue import current_jobs

STATES = ('running', 'queued', 'failed', 'blocked', 'review', 'succeeded', 'cancelled', 'superseded')
RETRY_STATES = ('failed', 'blocked', 'cancelled')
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


def eligible(scope, cutoff=None):
    qs = matching(scope, current_jobs().filter(state__in=RETRY_STATES))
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
