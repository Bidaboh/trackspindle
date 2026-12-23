"""MusicBrainz endpoint policy and prospective raw identification measurements."""
from collections import Counter
from contextlib import contextmanager
from contextvars import ContextVar
from ipaddress import ip_address, ip_network
import re
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, build_opener

from django.db import transaction
from django.utils import timezone

from .models import MaintenanceEvent, Statistics

PUBLIC_INTERVAL = 1.1
_NETWORKS = tuple(map(ip_network, ('10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16',
                                  '127.0.0.0/8', 'fc00::/7', '::1/128')))
_sample = ContextVar('raw_musicbrainz', default=None)


def eligible(base):
    """Explicit opt-in is also required. No DNS lookups during settings validation."""
    try:
        url = urlsplit(base)
        host = url.hostname or ''
        if (url.scheme not in ('http', 'https') or url.username is not None or url.password is not None
                or url.query or url.fragment or url.port == 0 or not host or '%' in host
                or '\\' in base or any(c.isspace() for c in base)):
            return False
    except ValueError:
        return False
    try:
        address = ip_address(host)
    except ValueError:
        labels = host.rstrip('.').split('.')
        if not all(re.fullmatch(r'[a-z0-9](?:[a-z0-9_-]*[a-z0-9])?', part) for part in labels):
            return False
        if len(labels) == 1:
            return bool(re.fullmatch(r'[a-z][a-z0-9_-]*', labels[0]))
        return labels[-1] in ('lan', 'local', 'internal') or labels[-2:] == ['home', 'arpa']
    return any(address in network for network in _NETWORKS)


def interval(config, base):
    if base and base == config.get('MUSICBRAINZ_SELF_HOSTED_URL') and eligible(base):
        return 1 / max(1, min(20, config.get('MUSICBRAINZ_SELF_HOSTED_RPS', 1)))
    return PUBLIC_INTERVAL


class DirectOnly(HTTPRedirectHandler):
    # A redirect would send an unreserved request, possibly to the public service.
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def open_request(request, timeout):
    return build_opener(DirectOnly()).open(request, timeout=timeout)


def count(field, amount=1):
    sample = _sample.get()
    if sample is not None:
        sample[field] += amount


@contextmanager
def raw_pass():
    sample = Counter(passes=1)
    token = _sample.set(sample)
    try:
        yield
    finally:
        _sample.reset(token)

        @transaction.atomic
        def record():
            if MaintenanceEvent.objects.filter(kind='restore', state__in=['queued', 'running']).exists():
                return
            row, _ = Statistics.objects.select_for_update().get_or_create(pk='raw_musicbrainz')
            row.data.setdefault('since', timezone.now().isoformat())
            for key, value in sample.items():
                row.data[key] = row.data.get(key, 0) + value
            row.save(update_fields=['data', 'refreshed_at'])

        transaction.on_commit(record, robust=True)
