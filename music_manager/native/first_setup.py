"""Browser provisioning for a new catalog and the one-time processing decision."""
import hashlib
import json
from zoneinfo import available_timezones

from django import forms
from django.contrib.auth import get_user_model, login
from django.contrib.auth.decorators import login_required
from django.contrib.auth.forms import UserCreationForm
from django.core import signing
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.http import HttpResponseForbidden
from django.shortcuts import redirect, render
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_http_methods

from . import configuration, setup_access
from .models import Control, Event, MaintenanceEvent, Setting


class Basics(forms.Form):
    TIMEZONE = forms.CharField(label='Display timezone', max_length=128,
                               widget=forms.TextInput(attrs={'list': 'zones', 'autocomplete': 'off'}))
    NUMBER_OF_WORKERS = forms.IntegerField(label='Worker count', min_value=0)

    def clean_TIMEZONE(self):
        return configuration.validate('TIMEZONE', self.cleaned_data['TIMEZONE'])

    def clean_NUMBER_OF_WORKERS(self):
        return configuration.validate('NUMBER_OF_WORKERS', self.cleaned_data['NUMBER_OF_WORKERS'])


def identity(request, row, config):
    # No configuration values or credentials in the ticket.
    fingerprint = hashlib.sha256(json.dumps(config, sort_keys=True, default=str).encode()).hexdigest()
    return [request.user.pk, request.session.session_key, row.setup_phase, row.pause_revision, fingerprint]


def ticket_matches(token, state):
    try:
        return signing.loads(token, salt='native.initial.review', max_age=900) == state
    except signing.BadSignature:
        return False


def screen(request, step, **context):
    if step in ('review', 'start'):
        from .processing_display import job_policy
        context['job_policy'] = job_policy(context['config'])
    return render(request, 'registration/setup.html', {'step': step, **context})


@sensitive_post_parameters()
@never_cache
@require_http_methods(['GET', 'POST'])
def onboarding(request):
    row = Control.objects.get(pk=1)
    if row.setup_phase != 'owner':
        if not request.user.is_authenticated:
            return redirect('login')
        if row.setup_phase == 'basics' and request.user.is_superuser:
            return basics(request, row)
        return redirect('dashboard')
    if request.user.is_authenticated or get_user_model().objects.exists():
        return redirect('dashboard' if request.user.is_authenticated else 'login')
    action = request.POST.get('action') if request.method == 'POST' else ''
    if action == 'claim':
        if setup_access.claim(request):
            return redirect('first-setup')
        return screen(request, 'owner', error='Code unavailable, expired or entered too quickly. Wait up to one minute and use the latest code.')
    if not setup_access.authorized(request, row):
        return screen(request, 'owner', error='Access expired. Use the latest setup code.' if action else '')
    form = UserCreationForm(request.POST if action == 'create' else None)
    if action == 'create' and form.is_valid():
        user = form.save(commit=False)
        user.is_active = user.is_staff = user.is_superuser = True
        try:
            with transaction.atomic():
                locked = Control.objects.select_for_update().get(pk=1)
                if not setup_access.authorized(request, locked) or setup_access.restoring():
                    return redirect('first-setup')
                user.save(force_insert=True)
                locked.setup_access = {}
                locked.setup_phase = 'basics'
                locked.paused = True
                locked.save(update_fields=['setup_access','setup_phase','paused','updated_at'])
                Event.objects.create(kind='initial_owner', message='First superuser created', data={'actor': user.pk})
        except IntegrityError:
            return redirect('login')
        request.session.pop(setup_access.GRANT, None)
        login(request, user)
        return redirect('first-setup')
    return screen(request, 'admin', form=form)


def active_actor(request, *, owner=False):
    actors = get_user_model().objects.select_for_update().filter(
        pk=request.user.pk, is_active=True, is_staff=True)
    if owner:
        actors = actors.filter(is_superuser=True)
    return actors.exists()


def destinations(config):
    return [(role.capitalize() if role != 'raw' else 'Raw', config[key])
            for role, key in configuration.ROLES.items()]


def basics(request, row):
    config = configuration.effective()
    state = identity(request, row, config)
    initial = {key: config[key] for key in Basics.base_fields}
    action = request.POST.get('action', '')
    form = Basics(request.POST if action in ('review','edit','finish') else None, initial=initial)
    error = ''
    if action in ('review','finish') and form.is_valid():
        values = form.cleaned_data
        reviewed = state + [values]
        if action == 'review' and ticket_matches(request.POST.get('ticket',''), state):
            return screen(request, 'review', values=values, paths=destinations(config), config=config,
                          ticket=signing.dumps(reviewed, salt='native.initial.review'))
        if action == 'finish':
            with transaction.atomic():
                locked = Control.objects.select_for_update().get(pk=1)
                if locked.setup_phase != 'basics':
                    return redirect('dashboard')
                if not active_actor(request, owner=True) or setup_access.restoring():
                    return HttpResponseForbidden('Setup unavailable during restore or after an access change.')
                fresh = configuration.effective()
                if ticket_matches(request.POST.get('ticket', ''), identity(request, locked, fresh) + [values]):
                    changes = {key: value for key, value in values.items() if value != fresh[key]}
                    for key, value in changes.items():
                        Setting.objects.update_or_create(name=key, defaults={'value': value})
                    from .statistics import record_root_change
                    record_root_change(changes)
                    locked.setup_phase = 'hold'
                    locked.paused = True
                    locked.save(update_fields=['setup_phase','paused','updated_at'])
                    Event.objects.create(kind='initial_settings', message='Setup completed with processing paused',
                                         data={'actor': request.user.pk, 'changes': changes})
                    return redirect('dashboard')
        error = 'This review expired or settings changed. Check the current values and review again.'
    return screen(request, 'basics', form=form, zones=sorted(available_timezones()), config=config,
                  error=error, ticket=signing.dumps(state, salt='native.initial.review'),
                  sources={key: configuration.source(key) for key in initial})


def start_blocker(config):
    from . import backups
    if MaintenanceEvent.objects.filter(kind='erase',state='held').exists():
        return 'An interrupted reset needs review in Database before starting.'
    if not config['NUMBER_OF_WORKERS']:
        return 'Set a positive worker count in Worker Manager before starting.'
    if MaintenanceEvent.objects.filter(kind__in=['erase','restore','source_check','hold_cleanup','recovery_cleanup',
            'catalog_merge','operation_recovery'], state__in=['queued','running']).exists():
        return 'Wait for maintenance to finish before starting.'
    if backups.reconciliation_pending(backups.latest_restore()):
        return 'Wait for restored inventory to finish before starting.'
    return ''


@login_required
@never_cache
@require_http_methods(['GET', 'POST'])
def first_start(request):
    if not request.user.is_staff:
        return HttpResponseForbidden()
    error = ''
    if request.method == 'POST':
        with transaction.atomic():
            locked = Control.objects.select_for_update().get(pk=1)
            if locked.setup_phase != 'hold' or not locked.paused:
                return redirect('dashboard')
            if not active_actor(request):
                return HttpResponseForbidden()
            config = configuration.effective()
            error = start_blocker(config)
            if not error and request.POST.get('action') == 'start' and ticket_matches(
                    request.POST.get('ticket',''), identity(request, locked, config)):
                locked.setup_phase = 'ready'
                locked.setup_access = {}
                locked.paused = False
                locked.adoption_scanned = False
                locked.save(update_fields=['setup_phase','setup_access','paused','adoption_scanned','updated_at'])
                Event.objects.create(kind='control', message='First processing start confirmed',
                                     data={'actor': request.user.pk})
                return redirect('dashboard')
            if not error:
                error = 'Settings changed or the review expired. Confirm the current settings again.'
    row = Control.objects.get(pk=1)
    if row.setup_phase != 'hold':
        return redirect('dashboard')
    config = configuration.effective()
    return screen(request, 'start', config=config, paths=destinations(config), error=error,
                  incomplete_reset=bool(row.setup_access.get('incomplete_reset')),
                  blocker=start_blocker(config),
                  ticket=signing.dumps(identity(request, row, config), salt='native.initial.review'))
