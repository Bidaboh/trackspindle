"""One-time installation ownership. Only the singleton supervisor issues codes."""
import hashlib
import logging
import os
import secrets
import stat
import time
from pathlib import Path

from django.contrib.auth import get_user_model
from django.db import transaction

from .models import Control, Event, Job, Location, MaintenanceEvent, Profile, Setting

CODE_FILE = Path('/config/initial-setup-code.txt')
GRANT = 'initial_setup_grant'
log = logging.getLogger(__name__)


def digest(value):
    return hashlib.sha256(value.encode('utf-8')).hexdigest()


def remove_code(expected):
    """Only unlink a regular file containing the exact previously issued code."""
    if not expected:
        return
    try:
        fd = os.open(CODE_FILE, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, 'rb') as stream:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_size > 100:
                return
            if hashlib.sha256(stream.read().strip()).hexdigest() == expected and os.path.samestat(info, CODE_FILE.lstat()):
                CODE_FILE.unlink()
    except FileNotFoundError:
        pass
    except OSError:
        log.warning('Could not remove the obsolete setup file. Its code is no longer valid.')


def deliver(code, previous):
    remove_code(previous)
    try:
        fd = os.open(CODE_FILE, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, 'w', encoding='ascii') as stream:
            stream.write(code + '\n')
    except OSError:
        log.warning('Private setup file unavailable or occupied. Use the newest app container setup code.')
    # Intentionally bypass Python logging, rotating application logs and audit events.
    print(f'TrackSpindle first setup code (private, one use, 30 minutes): {code}', flush=True)


def initialize():
    if not Control.objects.filter(pk=1).exists():
        existing = any(model.objects.exists() for model in
                       (get_user_model(), Profile, Event, MaintenanceEvent, Job, Location, Setting))
        Control.objects.get_or_create(pk=1, defaults={
            'paused': True, 'setup_phase': 'ready' if existing else 'owner'})
    return renew(startup=True)


def renew(startup=False):
    state = Control.objects.only('setup_phase', 'setup_access').get(pk=1)
    if state.setup_phase != 'owner':
        return state.setup_phase
    with transaction.atomic():
        state = Control.objects.select_for_update().get(pk=1)
        if state.setup_phase != 'owner':
            return state.setup_phase
        old = state.setup_access
        previous = old.get('code')
        now = int(time.time())
        if get_user_model().objects.exists():
            # Trusted console provisioning closes the browser claim too.
            state.setup_phase = 'basics'
            state.setup_access = {}
            transaction.on_commit(lambda: remove_code(previous))
        elif startup or old.get('expires', 0) <= now:
            code = secrets.token_urlsafe(24)
            state.setup_access = {'code': digest(code), 'expires': now + 1800}
            # Optional independent secret is accepted only in its first issuance window.
            configured = os.environ.get('INITIAL_SETUP_SECRET', '')
            if not old and configured:
                if 32 <= len(configured) <= 256 and configured.strip() == configured:
                    state.setup_access['alternative'] = digest(configured)
                else:
                    log.warning('INITIAL_SETUP_SECRET ignored. Use 32–256 random characters without surrounding spaces.')
            transaction.on_commit(lambda: deliver(code, previous))
        else:
            return state.setup_phase
        state.paused = True
        state.save(update_fields=['setup_phase', 'setup_access', 'paused', 'updated_at'])
    return state.setup_phase


def restoring():
    return MaintenanceEvent.objects.filter(kind='restore', state__in=['queued', 'running']).exists()


def claim(request):
    supplied = digest(request.POST.get('code', '').strip()[:257])
    with transaction.atomic():
        row = Control.objects.select_for_update().get(pk=1)
        data = row.setup_access
        if (row.setup_phase != 'owner' or not data.get('code')
                or restoring() or get_user_model().objects.exists()):
            return False
        now = int(time.time())
        if data['expires'] <= now or now < data.get('retry', 0):
            return False
        if not (secrets.compare_digest(supplied, data['code']) or
                secrets.compare_digest(supplied, data.get('alternative', ''))):
            failures = data.get('failures', 0) + 1
            data.update(failures=failures, retry=now + min(60, 2 ** min(6, failures - 1)))
            row.save(update_fields=['setup_access'])
            return False
        grant = secrets.token_urlsafe(32)
        row.setup_access = {'grant': digest(grant), 'expires': now + 900}
        row.save(update_fields=['setup_access'])
        transaction.on_commit(lambda: remove_code(data['code']))
    request.session.cycle_key()
    request.session[GRANT] = grant
    return True


def authorized(request, row):
    data = row.setup_access
    return (row.setup_phase == 'owner' and data.get('expires', 0) > time.time()
            and secrets.compare_digest(digest(request.session.get(GRANT, '')), data.get('grant', ''))
            and not get_user_model().objects.exists())
