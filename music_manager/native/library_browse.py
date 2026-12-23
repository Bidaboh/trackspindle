"""Bounded, signed library navigation; counts are samples, never live inventory."""
from datetime import datetime, timezone as utc
from hashlib import sha256
from urllib.parse import urlencode

from django.http import QueryDict
from django.utils import timezone

from .pagination import page as keyset_page

SIZES = (25, 50, 100, 200)


def page_size(data):
    try:
        size = int(data.get('size', 50))
    except (TypeError, ValueError):
        size = 50
    return size if size in SIZES else 50


def library_page(request, qs, order, filters, *, count=True, nullable=(), nulls_last=()):
    params = QueryDict(urlencode(filters), mutable=True)
    cursor = request.GET.get('cursor', '')
    if cursor and len(cursor) <= 4096:
        params['cursor'] = cursor
    size = filters['size']
    page = keyset_page(qs, request, order, size=size, numbered=True, query_params=params,
                       nullable=nullable, nulls_last=nulls_last)
    key = sha256((request.path + '?' + urlencode(filters)).encode()).hexdigest()
    samples = request.session.get('library_count_samples', {}) if count else {}
    sample = samples.get(key)
    now = timezone.now().timestamp()
    if count and (not sample or now - sample['at'] > 60 or request.GET.get('recount') == '1'):
        sample = {'total': qs.count(), 'at': now}
        samples.pop(key, None)
        samples[key] = sample
        request.session['library_count_samples'] = dict(list(samples.items())[-8:])
    total = sample['total'] if sample else None
    pages = max(1, (total + size - 1) // size) if total is not None else None
    # With no count we know only that the next page exists, not the next two.
    nearby = [{'number': n, 'url': url} for n, url in page.nearby
              if n <= page.number + 1 or (pages is not None and n <= pages)]
    return {'page': page, 'size': size, 'sizes': SIZES, 'nearby': nearby,
            'counted': count, 'total': total, 'total_pages': pages,
            'sampled_at': datetime.fromtimestamp(sample['at'], tz=utc.utc) if sample else None,
            'recount_url': '?' + params.urlencode() + '&recount=1'}
