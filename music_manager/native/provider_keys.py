"""Write-only staff credentials. Keep ciphertext out of the normal settings context."""
from base64 import urlsafe_b64encode
import os
import re

from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from django.conf import settings
from django.core import signing
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import connection, transaction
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


def _keys(provider):
    return (provider, 'acoustid_user') if provider == 'acoustid' else (provider,)


def _marker(provider):
    # Keep the last change visible even if a saved key was added and
    # cleared between two requests and the form originally showed no key.
    return 'credential-revision.v1.' + provider


def _snapshot(provider):
    return Setting.objects.in_bulk([*(name(k) for k in _keys(provider)), _marker(provider)])


def _revision(provider, saved):
    names = [*(name(k) for k in _keys(provider)), _marker(provider)]
    return {key: saved[key].updated_at.isoformat() if key in saved else None for key in names}


def _salt(request):
    return f'provider-credential.v1.{request.user.pk}.{request.session.session_key}'


def acoustic_revision():
    return _revision('acoustid', _snapshot('acoustid'))


def lock_acoustic_revision(*, write=False):
    """Fence even the first saved key without locking unrelated settings or workers."""
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_xact_lock(hashtextextended('native-acoustid-settings',0))"
                       if write else
                       "SELECT pg_advisory_xact_lock_shared(hashtextextended('native-acoustid-settings',0))")


@sensitive_variables()
def acoustic_pair(*, with_revision=False):
    # Read both halves of a credential update from the same database snapshot.
    saved = _snapshot('acoustid')
    pair = tuple(_unseal(kind, saved.get(name(kind)))[0] for kind in _keys('acoustid'))
    return (*pair, _revision('acoustid', saved)) if with_revision else pair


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
def update(provider, action, value, user_key='', *, request):
    from .credential_check import check
    from .first_setup import active_actor
    if provider not in LABELS or action not in ('clear', 'save', 'clear_user'):
        raise ValidationError('Choose Save or Clear.')
    acoustic = provider == 'acoustid'
    if not acoustic and (user_key or action == 'clear_user'):
        raise ValidationError('Choose the correct provider.')
    try:
        ticket = signing.loads(request.POST.get('credential_revision', ''), salt=_salt(request), max_age=900)
    except signing.BadSignature:
        raise ValidationError('The credential form expired or is invalid. Refresh and try again.') from None

    def reviewed_snapshot():
        saved = _snapshot(provider)
        if ticket != {'provider': provider, 'revision': _revision(provider, saved)}:
            raise ValidationError('Another administrator changed this credential. Refresh and try again.')
        return saved

    previous = reviewed_snapshot()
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
            value = value or _unseal(provider, previous.get(name(provider)))[0]
            if not value:
                raise ValidationError('Enter the AcoustID application key too.')
            if not user_key:
                user_key, state = _unseal('acoustid_user', previous.get(name('acoustid_user')))
                if state.startswith('Unreadable'):
                    raise ValidationError('Replace or clear the unreadable user key.')
        check(provider, value, user_key)
    with transaction.atomic():
        if acoustic:
            lock_acoustic_revision(write=True)
        Control.objects.select_for_update().get(pk=1)
        # A provider check can outlast the administrator's access.
        if not active_actor(request):
            raise PermissionDenied('Active staff access is required.')
        if MaintenanceEvent.objects.filter(kind='restore', state__in=['queued','running']).exists():
            raise ValidationError('Wait for restore to finish.')
        if acoustic:
            # Serialize the new revision with live recovery decisions.
            limit=ProviderLimit.objects.select_for_update().filter(pk=provider).first()
            if limit and limit.health.pop('circuit',None):
                limit.save(update_fields=['health'])
            from .provider_outage import wake
            transaction.on_commit(lambda: wake('acoustid'), robust=True)
        reviewed_snapshot()
        if action != 'save':
            target = name('acoustid_user' if action == 'clear_user' else provider)
            if target not in previous:
                raise ValidationError('There is no saved credential to clear.')
            Setting.objects.filter(pk=target).delete()
        for key, encrypted in replacements.items():
            Setting.objects.update_or_create(pk=key, defaults={'value': encrypted})
        Setting.objects.update_or_create(pk=_marker(provider), defaults={'value': True})


def status(provider):
    value, state = read(provider)
    return bool(value), state


def rows(request):
    limits = ProviderLimit.objects.in_bulk()
    for provider, (label, help_text) in LABELS.items():
        saved = _snapshot(provider)
        state = _unseal(provider, saved.get(name(provider)))[1]
        revision = signing.dumps({'provider': provider, 'revision': _revision(provider, saved)}, salt=_salt(request))
        limit = limits.get(provider)
        health = limit.health if limit else {}
        yield {'user_state': _unseal('acoustid_user', saved.get(name('acoustid_user')))[1] if provider == 'acoustid' else '',
               'revision': revision,
               'id': provider, 'url': LINKS[provider][0], 'link': LINKS[provider][1], 'label': label, 'help': help_text, 'state': state,
               'saved': state == 'Saved' or state.startswith('Unreadable'),
               'status': health.get('status', 'No response yet'), 'requests': health.get('requests', 0),
               'wait': limit.next_request if limit and limit.next_request > now() else None}
