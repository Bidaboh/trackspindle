"""Staff-requested ISRC comparisons. No identity, selection or output authority."""
from datetime import timedelta
import hashlib
from http.client import HTTPException, HTTPSConnection
import json
import math
import re

from django.views.decorators.debug import sensitive_variables
from django.db import connection
from django.utils import timezone

from . import metadata_fields, providers
from .configuration import effective
from .models import MaintenanceEvent, MetadataFact, ProviderCache

PROVIDER = 'creditsfm'
MAX_BYTES = 1024 * 1024


class LookupUnavailable(Exception):
    pass


def normalize(value):
    if isinstance(value, str) and value.isascii():
        code = value.replace('-', '').replace(' ', '').upper()
        if re.fullmatch(r'[A-Z]{2}[A-Z0-9]{3}[0-9]{7}', code):
            return code


def selected(scope, subject):
    if scope not in ('track', 'recording'):
        return []
    values = MetadataFact.objects.filter(**{scope: subject}, field='isrc',
                                         selected=True).values_list('values', flat=True).first()
    if not isinstance(values, list):
        return []
    return list(dict.fromkeys(code for value in values if (code := normalize(value))))


def display(value):
    if isinstance(value, str) and len(value) <= 512 and value.isprintable():
        return metadata_fields.safe_display(value) or ''
    return ''


def project(body, code):
    """Keep only supported public music fields, including on cache reads."""
    if not isinstance(body, dict) or 'error' in body:
        raise ValueError
    ids = [normalize(body[k]) for k in ('isrc', 'isrc_code') if k in body]
    if not ids or any(current != code for current in ids):
        raise ValueError
    result = {'isrc': code, 'title': display(body.get('title') or body.get('recording_title')),
              'artist': display(body.get('artist') or body.get('artist_name')),
              'writers': [], 'iswc': ''}
    if not result['artist'] and isinstance(body.get('artists'), list):
        names = [display(a.get('name') if isinstance(a, dict) else a) for a in body['artists']]
        joined = ', '.join(names)
        if names and all(names) and len(joined) <= 512:
            result['artist'] = display(joined)
    work = display(body.get('iswc') or body.get('iswc_code'))
    if re.fullmatch(r'T-?[0-9]{3}[.]?[0-9]{3}[.]?[0-9]{3}-?[0-9]', work):
        result['iswc'] = work
    writers = body.get('writers') or body.get('songwriters') or []
    if not isinstance(writers, list):
        raise ValueError
    for writer in writers:
        if isinstance(writer, str):
            writer = {'name': writer}
        if isinstance(writer, dict):
            name = display(writer.get('name') or writer.get('writer_name'))
            if name:
                result['writers'].append({'name': name, 'role': display(writer.get('role'))})
    if not any(result[k] for k in ('title', 'artist', 'writers', 'iswc')):
        raise ValueError
    return result


@sensitive_variables()
def fetch(code, timeout, key):
    # Fixed origin, no redirects, cookies or local server settings.
    client = HTTPSConnection('api.credits.fm', timeout=timeout)
    try:
        client.request('GET', '/v1/isrc/' + code + '?contribute=false', headers={
            **({'x-api-key': key} if key else {}), 'Accept': 'application/json', 'User-Agent': 'MusicManager/0.3 (https://github.com/Bidaboh/music-manager)'})
        with client.getresponse() as response:
            status = response.status
            if status != 200:
                providers.http_status(PROVIDER, status, response.getheader('Retry-After'))
                if status == 404:
                    return None
                raise LookupUnavailable('Credits.fm could not complete this lookup. See System for provider status.')
            raw = response.read(MAX_BYTES + 1)
            if len(raw) > MAX_BYTES:
                raise ValueError
            return project(json.loads(raw.decode('utf-8')), code)
    finally:
        client.close()


@sensitive_variables()
def preview(code):
    if not code or normalize(code) != code:
        raise ValueError('Choose a current ISRC.')
    key = hashlib.sha256(('creditsfm:isrc:v1:' + code).encode()).hexdigest()
    cached = ProviderCache.objects.filter(pk=key, provider=PROVIDER, expires_at__gt=timezone.now()).first()
    if cached:
        try:
            data = project(cached.response, code)
        except ValueError:
            pass
        else:
            providers.cache_probe(PROVIDER, True)
            return {'data': data, 'cached': True, 'expires': cached.expires_at}
    providers.cache_probe(PROVIDER, False)
    if MaintenanceEvent.objects.filter(kind='restore', state__in=['queued', 'running']).exists():
        return {'error': 'Wait for database restore to finish.'}
    config = effective()
    try:
        from .provider_keys import read
        credential, state = read(PROVIDER)
        if state.startswith('Unreadable'):
            return {'error': 'Replace or clear the unreadable Credits.fm key in Settings.'}
        delay = providers.reserve(PROVIDER, 1 if credential else 5)
        if delay:
            return {'error': f'Please wait {math.ceil(delay)} seconds before another lookup.'}
        if not connection.in_atomic_block and connection.get_autocommit():
            connection.close()
        data = fetch(code, config['PROVIDER_REQUEST_TIMEOUT_SECONDS'], credential)
    except providers.ProviderWait:
        return {'error': 'Credits.fm requested a delay. Check System before trying again.'}
    except LookupUnavailable as exc:
        return {'error': str(exc)}
    except (ValueError, RecursionError):
        providers.observe(PROVIDER, 'invalid response')
        return {'error': 'No usable details with a matching ISRC. Check the original record.'}
    except (OSError, HTTPException):
        providers.observe(PROVIDER, 'unavailable')
        return {'error': 'Credits.fm is unavailable. Try again later.'}
    if data is None:
        return {'error': 'Credits.fm has no result for this ISRC.'}
    providers.observe(PROVIDER, 'ok', code=200)
    expires = timezone.now() + timedelta(seconds=config['PROVIDER_CACHE_TTL_SECONDS'])
    ProviderCache.objects.update_or_create(pk=key, defaults={
        'provider': PROVIDER, 'response': data, 'expires_at': expires})
    return {'data': data, 'cached': False, 'expires': expires}
