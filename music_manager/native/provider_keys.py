"""Write-only staff credentials. Keep ciphertext out of the normal settings context."""
from base64 import urlsafe_b64encode
import os
import re

from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils.timezone import now
from django.views.decorators.debug import sensitive_variables

from .models import Control, MaintenanceEvent, ProviderLimit, Setting

LABELS = {
    'discogs': ('Discogs personal access token', 'Enables temporary release comparisons in pending reviews.'),
    'creditsfm': ('Credits.fm API key', 'Optional for ISRC comparisons. Without a key, anonymous limits apply.'),
    'acoustid': ('AcoustID client key', 'Enables fingerprint lookups. Clearing a saved key restores the environment setting.'),
}


LINKS = {
    'discogs': ('https://www.discogs.com/settings/developers', 'Generate or copy a personal token'),
    'creditsfm': ('https://credits.fm/api', 'Generate a key under Get an API key'),
    'acoustid': ('https://acoustid.org/my-applications', 'Copy an application key'),
}


def name(provider):
    if provider not in LABELS and provider != 'acoustid_user':
        raise ValidationError('Unknown provider.')
    return 'credential.v1.' + provider


@sensitive_variables()
def cipher(provider):
    key = HKDF(algorithm=hashes.SHA256(), length=32, salt=None,
               info=('music-manager/' + name(provider)).encode()).derive(settings.SECRET_KEY.encode())
    return Fernet(urlsafe_b64encode(key))


@sensitive_variables()
def read(provider):
    return _unseal(provider, Setting.objects.filter(pk=name(provider)).only('value').first())


@sensitive_variables()
def acoustic_pair():
    # Read both halves of a credential update from the same database snapshot.
    kinds = ('acoustid', 'acoustid_user')
    saved = Setting.objects.in_bulk([name(kind) for kind in kinds])
    return tuple(_unseal(kind, saved.get(name(kind)))[0] for kind in kinds)


@sensitive_variables()
def _unseal(provider, row):
    if row is None:
        if provider == 'acoustid':
            return os.environ.get('ACOUSTID_CLIENT_KEY', ''), 'Environment' if os.environ.get('ACOUSTID_CLIENT_KEY') else 'Not configured'
        return '', 'Anonymous' if provider == 'creditsfm' else 'Not configured'
    try:
        return cipher(provider).decrypt(row.value.encode('ascii')).decode('ascii'), 'Saved'
    except (AttributeError, TypeError, UnicodeError, InvalidToken):
        return '', 'Unreadable — replace or clear'


@sensitive_variables()
def update(provider, action, value, user_key=''):
    from .credential_check import check
    if provider not in LABELS or action not in ('clear', 'save', 'clear_user'):
        raise ValidationError('Choose Save or Clear.')
    acoustic = provider == 'acoustid'
    if not acoustic and (user_key or action == 'clear_user'):
        raise ValidationError('Choose the correct provider.')
    keys = [name(provider)]
    if acoustic:
        keys.append(name('acoustid_user'))

    def versions():
        return dict(Setting.objects.filter(pk__in=keys).values_list('name', 'updated_at'))

    previous = versions()
    replacements = {}
    if action == 'save':
        if not value and not user_key:
            raise ValidationError('Enter a new credential.')
        for kind, secret in ((provider, value), ('acoustid_user', user_key)):
            if not secret:
                continue
            if not re.fullmatch(r'[A-Za-z0-9._~+/=-]{1,512}', secret):
                raise ValidationError('Enter a valid key without spaces.')
            replacements[name(kind)] = cipher(kind).encrypt(secret.encode('ascii')).decode('ascii')
        if acoustic:
            value = value or read(provider)[0]
            if not value:
                raise ValidationError('Enter the AcoustID application key too.')
            if not user_key:
                user_key, state = read('acoustid_user')
                if state.startswith('Unreadable'):
                    raise ValidationError('Replace or clear the unreadable user key.')
        check(provider, value, user_key)
    with transaction.atomic():
        Control.objects.select_for_update().get(pk=1)
        if MaintenanceEvent.objects.filter(kind='restore', state__in=['queued','running']).exists():
            raise ValidationError('Wait for restore to finish.')
        if previous != versions():
            raise ValidationError('Another administrator changed this credential. Refresh and try again.')
        if action != 'save':
            Setting.objects.filter(pk=name('acoustid_user' if action == 'clear_user' else provider)).delete()
        for key, encrypted in replacements.items():
            Setting.objects.update_or_create(pk=key, defaults={'value': encrypted})


def status(provider):
    value, state = read(provider)
    return bool(value), state


def rows():
    limits = ProviderLimit.objects.in_bulk()
    for provider, (label, help_text) in LABELS.items():
        state = status(provider)[1]
        limit = limits.get(provider)
        health = limit.health if limit else {}
        yield {'user_state': status('acoustid_user')[1] if provider == 'acoustid' else '',
               'id': provider, 'url': LINKS[provider][0], 'link': LINKS[provider][1], 'label': label, 'help': help_text, 'state': state,
               'saved': state == 'Saved' or state.startswith('Unreadable'),
               'status': health.get('status', 'No response yet'), 'requests': health.get('requests', 0),
               'wait': limit.next_request if limit and limit.next_request > now() else None}
