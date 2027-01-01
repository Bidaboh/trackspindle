"""Superuser reset review. Only the offline supervisor may execute a reset."""
from datetime import datetime, timezone
import time

from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.core import signing
from django.http import HttpResponse, HttpResponseForbidden
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_GET, require_http_methods

from . import erase_policy as policy, erase_service as service
from .configuration import effective
from .models import Control, Job


DISCARD = 'native.erase.discard'
OPTIONS = ('keep_settings', 'backup', 'raw', 'backups')
ROLES = {'raw': 'Raw inputs', 'pre-share': 'Pre-share and holds', 'share': 'Published files',
         'jellyfin': 'Jellyfin and artwork', 'logs': 'Application logs',
         'scratch': 'Temporary work', 'backups': 'Database backups'}


def _fields(request, *allowed, required=()):
    post = request.POST
    if (request.FILES or set(post) - {'csrfmiddlewaretoken', 'decision', *allowed, *required}
            or any(len(values) != 1 for _, values in post.lists())
            or any(post.get(key) != '1' for key in required)):
        raise ValueError('Check the required confirmations and submit the current form.')


def _submit(request, event):
    post = request.POST
    action = post.get('decision')
    if action == 'plan':
        _fields(request, 'mode', *OPTIONS)
        if any(post[key] != '1' for key in OPTIONS if key in post):
            raise ValueError('Invalid reset options.')
        service.plan(request, {'mode': post.get('mode'), **{key: key in post for key in OPTIONS}})
        return redirect('erase')
    if not event or event.state not in ('planning', 'ready', 'held'):
        raise ValueError('Reset state changed. Reload to see the current step.')
    if action == 'discard':
        _fields(request, 'token', required=('acknowledge',) if event.state == 'held' else ())
        try:
            reviewed = signing.loads(post.get('token', ''), salt=DISCARD, max_age=service.WINDOW)
        except signing.BadSignature:
            reviewed = None
        if reviewed != service._review(request, event):
            raise ValueError('The reset changed or this review expired. Reload before discarding.')
        service.discard(request, event)
        return redirect('erase')
    if action != 'approve' or event.state == 'planning':
        raise ValueError('Review a complete preview first.')
    options = event.details['options']
    required = ['exclusive']
    if not options['backup']:
        required.append('skip_confirm')
    _fields(request, 'token', 'password', 'phrase', 'raw_phrase', 'backup_phrase', required=required)
    secret = service.approve(request, event, *(post.get(key, '') for key in
                             ('token', 'password', 'phrase', 'raw_phrase', 'backup_phrase')))
    # The approving page already has the watcher. A redirect could land
    # between the normal web process and the maintenance listener.
    response = (HttpResponse(status=204) if request.headers.get('X-Reset-Watch') == '1'
                else redirect('erase-progress'))
    response.set_cookie(service.COOKIE, secret, max_age=86400, httponly=True, samesite='Strict',
                        secure=settings.SESSION_COOKIE_SECURE or request.is_secure(), path=reverse('erase'))
    return response


def _review(request, event):
    data = event.details
    options = data['options']
    context = {'state': event.state, 'data': data, 'mode': policy.MODES[options['mode']]}
    if event.state in ('planning', 'ready', 'held'):
        context['discard'] = signing.dumps(service._review(request, event), salt=DISCARD)
    if event.state in ('ready', 'held'):
        rows = []
        for role, label in ROLES.items():
            counts = data['inventory'].get(role)
            path = data['paths'].get(role) or (counts or {}).get('path')
            if path:
                rows.append({'label': label, 'path': path, 'after': data['after'].get(role, path),
                             'erase': role in data['selected'], 'counts': counts})
        context.update(rows=rows, phrase=policy.phrase(options))
        owner = request.user.pk == data['actor']
        if event.state == 'ready':
            context['expires'] = datetime.fromtimestamp(data['expires'], timezone.utc)
            owner = (owner and data['session'] == service._signature(request.session.session_key)
                     and time.time() <= data['expires'])
        if owner:
            context['token'] = service.ticket(request, event)
    return context


@never_cache
@sensitive_post_parameters()
@login_required
@require_http_methods(['GET', 'POST'])
def erase(request):
    user = request.user
    if not (user.is_active and user.is_staff and user.is_superuser):
        return HttpResponseForbidden('An active superuser account is required.')
    event = service.current()
    if request.method == 'POST':
        try:
            return _submit(request, event)
        except ValueError as exc:
            return render(request, 'native/erase.html', {'problem': str(exc)}, status=409)
    if event and event.state in service.ACTIVE:
        context = _review(request, event)
    else:
        media = effective()['MEDIA_WRITE_ENABLED']
        paused = Control.objects.filter(pk=1, paused=True).exists()
        running = Job.objects.filter(state='running').exists()
        choices = [(mode, policy.ENABLED[mode.flag], policy.SWITCHES[mode.flag])
                   for mode in policy.MODES.values()]
        context = {'choices': choices, 'paused': paused, 'running': running, 'media': media,
                   'raw_enabled': policy.ENABLED['RAW_ERASE_ENABLED'],
                   'raw_switch': policy.SWITCHES['RAW_ERASE_ENABLED'], 'last': event}
    return render(request, 'native/erase.html', context)


@never_cache
@require_GET
def progress(request):
    # Sessions are erased, including the approving browser's session.
    state = service.status(request)
    if not state:
        return HttpResponseForbidden('Reset progress unavailable. Sign in to review Database.',
                                     headers={'X-Reset-Status': 'unavailable'})
    return render(request, 'native/erase_progress.html', state)
