"""Independent naming policies with an explicit, signed one-role decision."""
import hashlib
import json
import os

from django.contrib.auth.decorators import login_required
from django.core import signing
from django.core.exceptions import ValidationError
from django.http import Http404, HttpResponseForbidden
from django.shortcuts import redirect, render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from . import configuration, naming
from .catalog_views import maintenance, maintenance_blockers
from .models import Control, Event, Setting
from .naming_examples import (DEFAULT_PROFILE, FILENAMES, FOLDERS, LABELS,
                              PROFILES, SAMPLES, STARTERS, comparison, example)


def fallback(role):
    key = naming.KEYS[role]
    origin = 'Environment' if key in os.environ else 'Default'
    try:
        return naming.validate(os.environ.get(key, naming.LEGACY)), origin
    except (TypeError, ValueError, RecursionError):
        # A saved override can mask an invalid environment policy.
        return None, origin


def snapshot(role):
    config = configuration.effective()
    keys = [*naming.KEYS.values(), *(configuration.ROLES[r] for r in LABELS), 'DISCOVERY_EXCLUDE_GLOBS']
    records = Setting.objects.in_bulk(keys)

    def effective(key):
        # Render labels, roots and revisions from one read of the relevant overrides.
        value = records[key].value if key in records else os.environ.get(key, configuration.DEFAULTS[key])
        return configuration.validate(key, value)

    cards = []
    for name, label in LABELS.items():
        key = naming.KEYS[name]
        record = records.get(key)
        origin = 'Saved override' if record else 'Environment' if key in os.environ else 'Default'
        rule = effective(key)
        card = {'role': name, 'label': label, 'rule': rule, 'origin': origin,
                'root': effective(configuration.ROLES[name])}
        cards.append(card)
        if name == role:
            active = card
            stamp = record.updated_at.isoformat() if record else None
    config['DISCOVERY_EXCLUDE_GLOBS'] = effective('DISCOVERY_EXCLUDE_GLOBS')
    revision = hashlib.sha256(json.dumps([active, stamp, config['DISCOVERY_EXCLUDE_GLOBS']], sort_keys=True).encode()).hexdigest()
    return active, revision, cards, config


def blockers():
    control = Control.objects.filter(pk=1).first()
    return maintenance_blockers(control) if control else ['Processing state unavailable. Reload before saving.']


def proposal(role, active, draft, clear):
    if not clear:
        return naming.validate(draft), 'Saved override'
    if active['origin'] != 'Saved override':
        raise ValueError('There is no saved override to clear.')
    rule, origin = fallback(role)
    if rule is None:
        raise ValueError('The environment policy is invalid. Correct it before clearing the override.')
    return rule, origin


def commit(request, role, revision, draft, profile, salt):
    clear = request.POST.get('clear') == '1'
    with maintenance(request.user.pk):
        active, now, _, _ = snapshot(role)
        reviewed = signing.loads(request.POST.get('ticket', ''), salt=salt, max_age=900)
        if now != revision:
            raise ValueError('The naming policy, destination root or discovery exclusions changed. Review the current policy again.')
        rule, origin = proposal(role, active, draft, clear)
        if reviewed != [role, now, draft, profile, clear, rule, origin]:
            raise ValueError('The draft, profile or fallback changed. Review again before saving.')
        key = naming.KEYS[role]
        if clear:
            Setting.objects.filter(pk=key).delete()
        else:
            Setting.objects.update_or_create(pk=key, defaults={'value': rule})
        Event.objects.create(kind='naming_setting', message='Output naming changed without moving existing files',
                             data={'role': role, 'old': active['rule'], 'new': rule,
                                   'actor': request.user.pk, 'cleared': clear})


@login_required
@never_cache
@require_http_methods(['GET', 'POST'])
def settings(request, role):
    if role not in LABELS:
        raise Http404
    post = request.method == 'POST'
    if post and not request.user.is_staff:
        return HttpResponseForbidden()
    active, revision, cards, config = snapshot(role)
    current = active['rule']
    action = request.POST.get('action', '') if post else ''
    profile = (request.POST if post else request.GET).get('profile', DEFAULT_PROFILE)
    invalid_profile = profile not in PROFILES
    if invalid_profile:
        profile = DEFAULT_PROFILE
    draft = {'preset': current['preset'], 'folder': current['folder'] or naming.DEFAULT_CUSTOM['folder'],
             'filename': current['filename'] or naming.DEFAULT_CUSTOM['filename']}
    if post:
        draft = {key: request.POST.get(key, '') for key in draft}
    context = {'section': 'settings', 'active': active, 'role': role, 'label': LABELS[role],
               'current': current, 'cards': cards, 'expected': revision, 'draft': draft,
               'profile': profile, 'profiles': PROFILES, 'writes': config['MEDIA_WRITE_ENABLED'],
               'samples': [row[0] for row in SAMPLES], 'folder_tokens': FOLDERS,
               'filename_tokens': FILENAMES, 'starters': STARTERS}
    salt = f'native.naming.workspace.v1.{request.user.pk}.{request.session.session_key}'
    error = ''
    proposed = None
    if post:
        try:
            if invalid_profile:
                raise ValueError('Choose a supported Share example profile.')
            if request.POST.get('expected') != revision:
                raise ValueError('The policy, root or discovery exclusions changed. Reload and compare the current settings again.')
            if action == 'save':
                commit(request, role, revision, draft, profile, salt)
                request.session['naming_saved'] = role
                return redirect('naming-settings', role=role)
            if action not in ('illustrate', 'preview', 'preview_clear', 'back'):
                raise ValueError('Review a layout before saving.')
            clear = action == 'preview_clear'
            proposed, origin = proposal(role, active, draft, clear)
            if action in ('preview', 'preview_clear'):
                token = signing.dumps([role, revision, draft, profile, clear, proposed, origin],
                                      salt=salt, compress=True)
                context.update(ticket=token, clearing=clear, proposed=proposed,
                               proposed_origin=origin, blockers=blockers(),
                               rows=comparison(role, current, proposed, profile, config))
                return render(request, 'native/naming_review.html', context)
        except signing.BadSignature:
            error = 'The confirmation expired or was invalid. Review again before saving.'
        except (ValidationError, ValueError, TypeError) as exc:
            error = str(exc)
    elif request.user.is_staff:
        proposed = current

    context.update(error=error, rows=comparison(role, current, proposed, profile, config))
    for card in cards:
        card['examples'] = [example(card['role'], card['rule'], profile, sample, config) for sample in SAMPLES]
    if action == 'illustrate':
        return render(request, 'native/naming_paths.html', context)
    if request.user.is_staff:
        context['blockers'] = blockers()
        if active['origin'] == 'Saved override':
            context['fallback'], context['fallback_origin'] = fallback(role)
    context['saved'] = not post and request.session.get('naming_saved') == role
    if context['saved']:
        request.session.pop('naming_saved', None)
    return render(request, 'native/naming.html', context)
