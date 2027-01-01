"""Small, uncached provider checks. Never send library content or follow redirects."""
from http.client import HTTPSConnection, HTTPException
import json
import math

from django.core.exceptions import ValidationError
from django.db import connections
from django.views.decorators.debug import sensitive_variables

from . import providers
from .configuration import effective

# Public example identifiers from each provider's own documentation.
TARGETS = {
    'discogs': ('api.discogs.com', '/oauth/identity', 2),
    'acoustid': ('api.acoustid.org', '/v2/lookup?format=json&trackid=9ff43b6a-4f16-427c-93c2-92307ca505e0', 1),
    'creditsfm': ('api.credits.fm', '/v1/layers/resolve', 6),
}
MAX_BYTES = 256 * 1024


def accepted(provider, data):
    if not isinstance(data, dict) or data.get('error'):
        return False
    if provider == 'discogs':
        return type(data.get('id')) is int and data['id'] > 0 and bool(data.get('username'))
    if provider == 'acoustid':
        return data.get('status') == 'ok' and isinstance(data.get('results'), list)
    return (data.get('contract') == 'layers-1' and isinstance(data.get('results'), dict)
            and isinstance(data['results'].get('check'), dict))


def check_user_key(data):
    from .acoustid import rejection_category
    if isinstance(data, dict) and rejection_category(data) == 'user_key_required':
        raise ValidationError('AcoustID requires a user key. Copy your user key into the AcoustID user key field and check again.', code='user_key_required')


@sensitive_variables()
def check(provider, value, user_key):
    host, path, interval = TARGETS[provider]
    timeout = min(6, effective()['PROVIDER_REQUEST_TIMEOUT_SECONDS'])
    headers = {'Accept': 'application/json', 'User-Agent': 'MusicManager/0.3 (https://github.com/Bidaboh/trackspindle)',
               'Cache-Control': 'no-store'}
    body = None
    if provider == 'discogs':
        headers['Authorization'] = 'Discogs token=' + value
    elif provider == 'acoustid':
        headers['Acoustid-App-Key'] = value
        if user_key:
            headers['Acoustid-User-Key'] = user_key
    else:
        # Ordinary identifier lookups may succeed anonymously with an invalid key.
        headers.update({'x-api-key': value, 'Content-Type': 'application/json'})
        body = b'{"items":[{"ref":"check","isrc":"USRC17607839"}]}'
    client = HTTPSConnection(host, timeout=timeout)
    try:
        # Honor shared pacing, but never request a lookup reservation. A
        # credential that passed this probe has not yet been committed.
        delay = providers.reserve(provider, interval)
        if delay:
            raise ValidationError(f'Check delayed. Try again in {math.ceil(delay)} seconds.', code='delay')
        connections.close_all()
        client.request('POST' if body else 'GET', path, body=body, headers=headers)
        with client.getresponse() as response:
            code = response.status
            if code != 200:
                providers.http_status(provider, code, response.getheader('Retry-After'), endpoint='credential')
                if provider == 'acoustid' and code in (400, 401, 403):
                    try:
                        error = json.loads(response.read(MAX_BYTES + 1))
                    except (ValueError, RecursionError, HTTPException, OSError):
                        error = None
                    check_user_key(error)
                if code in (401, 403):
                    raise ValidationError('Authorization denied. Check the credential and account permissions.', code='denied')
                if code == 400 and provider == 'acoustid':
                    raise ValidationError('AcoustID rejected the request. Check the application and user keys.', code='request')
                raise ValidationError(f'Could not confirm authorization (HTTP {code}). Try again later.', code='unconfirmed')
            raw = response.read(MAX_BYTES + 1)
            if len(raw) > MAX_BYTES:
                raise ValueError
            data = json.loads(raw.decode('utf-8'))
            if provider == 'acoustid' and isinstance(data, dict) and data.get('error'):
                providers.observe(provider, 'authorization unconfirmed', endpoint='credential')
                check_user_key(data)
                raise ValidationError('AcoustID rejected these credentials. Check both keys.', code='denied')
            if not accepted(provider, data):
                raise ValueError
    except providers.ProviderWait:
        raise ValidationError('The provider requested a delay. See System for the next request time.', code='delay') from None
    except (ValueError, RecursionError, OverflowError):
        providers.observe(provider, 'authorization unconfirmed', endpoint='credential')
        raise ValidationError('The response did not confirm access. Check your key and try again.', code='unconfirmed') from None
    except (HTTPException, OSError):
        providers.observe(provider, 'unavailable', endpoint='credential')
        raise ValidationError('Could not reach the provider securely. Try again later.', code='unconfirmed') from None
    finally:
        client.close()
    providers.observe(provider, 'ok', code=200, endpoint='credential')
