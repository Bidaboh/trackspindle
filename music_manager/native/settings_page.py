"""Display and review one installation setting at a time. Keep credentials separate."""
import os
from pathlib import Path

from django.core import signing
from django.core.exceptions import ValidationError
from django.db import connection
from django.shortcuts import redirect
from django.template.response import TemplateResponse
from django.urls import reverse

from . import configuration as cfg, metadata_policy as policy, naming
from .models import Control, Event, FileOperation, Job, MaintenanceEvent, Review, Setting

OUTPUT = 'METADATA_OUTPUT_POLICY'


def display(value):
    if isinstance(value, bool):
        return 'true' if value else 'false'
    return str(value)


def fallback(key):
    return cfg.validate(key, os.environ.get(key, cfg.DEFAULTS[key]))


def path_blocks():
    from .metadata_requests import active
    reasons = []
    if not Control.objects.filter(pk=1, paused=True).exists() or Job.objects.filter(state='running').exists():
        reasons.append('Pause processing and allow running jobs to finish.')
    if MaintenanceEvent.objects.filter(state__in=['queued', 'running']).exclude(kind='permanent_reconcile').exists():
        reasons.append('Wait for maintenance to finish.')
    if FileOperation.objects.filter(state__in=['pending', 'conflict']).exists():
        reasons.append('Resolve pending or conflicting file operations in System.')
    if active().exists():
        reasons.append('Finish or stop active metadata requests.')
    holds = Review.objects.filter(state__in=['pending','preparing','approved','retrying'],
                                  held_location__isnull=False).exists()
    return {key: reasons + (['Resolve active review holds before changing pre-share.']
                            if holds and key == 'PRE_SHARE_DIRECTORY_PATH' else [])
            for key in cfg.PATH_SETTINGS}


def describe(values, staff):
    saved = set(Setting.objects.filter(name__in=cfg.DEFAULTS).values_list('name', flat=True))
    blocks = path_blocks() if staff else {}
    rows, roles = [], []
    for key, value in values.items():
        source = 'Saved override' if key in saved else 'Environment' if key in os.environ else 'Default'
        if key in naming.KEYS.values():
            role = next(role for role, name in naming.KEYS.items() if key == name)
            roles.append(dict(role=role, name=key, source=source, preset=value['preset']))
            continue
        choices = {}
        if key in cfg.identification.CHOICES:
            choices = cfg.identification.CHOICES[key]
        elif key == 'ADAPTIVE_WORKER_PROFILE':
            choices = cfg.WORKER_PROFILES
        elif key == 'LOCAL_AUDIO_ANALYSIS':
            choices = policy.ANALYSIS_MODES
        elif key == 'REVIEW_RETENTION':
            choices = {'hold':'Hidden pre-share hold', 'raw':'Raw only'}
        elif isinstance(value, bool):
            choices = {'true':'Enabled', 'false':'Disabled'}
        impact = {'PROCESSING_AUTO_START':'First start requires confirmation',
                  'MEDIA_WRITE_ENABLED':'Startup only', 'NUMBER_OF_WORKERS':'Live worker limit',
                  'FLACCHECK_DETAILED_ANALYSIS':'Future analyses',
                  'LOCAL_AUDIO_ANALYSIS':'Future analyses'}.get(key, 'Installation')
        if key in cfg.identification.FIELDS:
            impact = 'New worker attempts'
        row = dict(name=key, source=source, saved=key in saved, value=display(value),
                   editable=key in cfg.EDITABLE, help=cfg.HELP.get(key, ''), choices=choices,
                   impact='Pause and drain' if key in cfg.PATH_SETTINGS else impact,
                   blocked=blocks.get(key, []), numeric=type(value) is int)
        if key.startswith('MUSICBRAINZ_'):
            row['impact'] = 'New requests and worker attempts'
        if key == 'MUSICBRAINZ_SELF_HOSTED_RPS':
            row['minimum'], row['maximum'] = 1, 20
        if key in cfg.identification.FIELDS:
            row['current_label'] = choices.get(display(value), display(value))
            if value == 'inherit':
                row['current_label'] += ' · ' + cfg.identification.QUALITY[values['QUALITY_REVIEW_ACTION']]
            if key in cfg.identification.RANGES:
                row['minimum'], row['maximum'] = cfg.identification.RANGES[key]
        default = cfg.DEFAULTS.get(key, False)
        row['default'] = choices.get(display(default), display(default))
        row['current_label'] = row.get('current_label', choices.get(display(value), display(value)))
        row['changed'] = value != default
        if key in ('NUMBER_OF_WORKERS', 'ADAPTIVE_WORKERS', 'ADAPTIVE_WORKER_PROFILE', 'PAUSED_JOB_TYPES', 'MAX_CONCURRENT_CONVERSIONS'):
            row['impact'] = 'Live'
        elif key in cfg.identification.ACTIONS or key in ('IDENTIFY_WATCH_RETRY', 'AUTOMATIC_ALBUM_COMPLETION'):
            row['impact'] = 'Automatic action' if key != 'IDENTITY_REVIEW_ACTION' else 'Future reviews'
        elif key == 'BACKUP_INTERVAL_HOURS':
            row['impact'] = 'Scheduled' if value else 'Schedule disabled'
        elif key == 'PERMANENT_RESCAN_INTERVAL_SECONDS' and not value:
            row['impact'] = 'Schedule disabled'
        elif key == 'REVIEW_RETENTION':
            row['impact'] = 'Future reviews'
        if staff and key in cfg.EDITABLE:
            row['origin'] = 'Environment' if key in os.environ else 'Default'
            try:
                row['fallback'] = display(fallback(key))
            except ValidationError:
                row['invalid_environment'] = True
        rows.append(row)
    return list(cfg.settings_groups(rows)), roles


def check_path(key, proposed, values, lock):
    import hashlib
    reasons = path_blocks()[key]
    if reasons:
        raise ValidationError(reasons)
    if lock:
        token = int.from_bytes(hashlib.sha256(b'native-discovery-settings').digest()[:8], 'big', signed=True)
        with connection.cursor() as cursor:
            cursor.execute('SELECT pg_try_advisory_xact_lock(%s)', [token])
            if not cursor.fetchone()[0]:
                raise ValidationError('A discovery scan is active. Retry after the scan finishes.')
    path = Path(proposed)
    try:
        if not path.is_dir() or path.resolve(strict=True) != path:
            raise ValidationError('Choose an existing canonical directory.')
    except (OSError, RuntimeError, ValueError):
        raise ValidationError('The directory could not be inspected.') from None
    for other in cfg.PATH_SETTINGS - {key}:
        root = Path(values[other])
        if path.is_relative_to(root) or root.is_relative_to(path):
            raise ValidationError('Music and backup directories must be separate and must not overlap.')


def review_change(request, control, name, output):
    """Caller holds the control row lock. Recompute the proposal on both requests."""
    is_policy = name == OUTPUT
    key = policy.SETTING_PREFIX + output if is_policy else name
    anchor = 'policy-' + output if is_policy else 'setting-' + key
    salt = f'settings.review.v1.{request.user.pk}.{request.session.session_key}'
    ticket = request.POST.get('ticket')
    previous = signing.loads(ticket, salt=salt, max_age=900) if ticket else None
    if previous and previous['key'] != key:
        raise ValidationError('Review the selected setting again.')
    action = previous['action'] if previous else request.POST.get('action')
    if action not in ('save','clear') and not (is_policy and action == 'copy'):
        raise ValidationError('Choose a setting action.')
    clear = action == 'clear'
    stored = Setting.objects.select_for_update().filter(pk=key).first()
    if clear and not stored:
        raise ValidationError('There is no longer a saved override.')
    origin = 'Environment' if not is_policy and key in os.environ else 'Default'
    copy_from = ''
    if is_policy:
        current = policy.for_output(output)
        if action == 'copy':
            copy_from = previous['copy_from'] if previous else request.POST.get('copy_from')
            if copy_from not in policy.OUTPUTS or copy_from == output:
                raise ValidationError('Select a different source output.')
            source = Setting.objects.select_for_update().filter(pk=policy.SETTING_PREFIX + copy_from).first()
            proposed = policy.for_output(copy_from)
        elif clear:
            proposed = policy.default_policy()
        elif previous:
            proposed = policy.validate_policy(previous['proposed'])
        else:
            proposed = policy.parse_form(request.POST)
        before, after = policy.policy_fields(current), policy.policy_fields(proposed)
        changes = [(label, old, after[label]) for label, old in before.items() if old != after[label]]
    else:
        values = cfg.effective()
        current = values[key]
        raw = previous['proposed'] if previous else request.POST.get('value', '')
        proposed = fallback(key) if clear else cfg.validate(key, raw)
        if key in cfg.PATH_SETTINGS:
            check_path(key, proposed, values, bool(previous))
        changes = [('Value', display(current), display(proposed))]
    state = dict(key=key, action=action, proposed=proposed, current=current, origin=origin,
                 revision=stored.updated_at.isoformat() if stored else None)
    if copy_from:
        state.update(copy_from=copy_from, source_revision=source.updated_at.isoformat() if source else None)
    automation = key in cfg.identification.ACTIONS or key=='IDENTIFY_WATCH_RETRY'
    if key in cfg.identification.FIELDS:
        state['policy'] = cfg.identification.snapshot(values)
        labels = cfg.identification.CHOICES.get(key, {})
        changes = [(cfg.identification.FIELDS[key][1], labels.get(current, display(current)),
                    labels.get(proposed, display(proposed)))]
        for field, amount in cfg.identification.limits(values).items():
            revised=cfg.identification.limits({**values,key:proposed})[field]
            if revised!=amount:
                changes.append(('Effective · '+field, str(amount), str(revised)))
        if key.startswith('QUALITY_'):
            for rule in ('QUALITY_SUSPICIOUS_ACTION', 'QUALITY_TRANSCODED_ACTION', 'QUALITY_TECHNICAL_ACTION'):
                def outcome(settings):
                    mode = settings[rule]
                    return cfg.identification.QUALITY[settings['QUALITY_REVIEW_ACTION'] if mode == 'inherit' else mode]
                changes.append(('Effective · ' + cfg.identification.FIELDS[rule][1],
                                outcome(values), outcome({**values, key: proposed})))
    if not previous:
        estimate=None
        if key in ('IDENTIFY_PROFILE','IDENTIFY_CORROBORATION','IDENTIFY_COVERAGE','IDENTIFY_MARGIN',
                   'IDENTIFY_FILENAME_REVIEW','IDENTIFY_REQUIRE_RECORDING','IDENTIFY_REQUIRE_EDITION',
                   'IDENTIFY_REQUIRE_POSITION'):
            from .identification_stats import preview
            estimate=preview(values,{**values,key:proposed})
        return TemplateResponse(request, 'native/settings_review.html', dict(
            section='settings', name=name, output=output, anchor=anchor, clear=clear,
            copy_from=copy_from, estimate=estimate, changes=changes, old_source='Saved override' if stored else origin,
            new_source=origin if clear else 'Saved override', help=cfg.HELP.get(key),
            automation=automation, path=key in cfg.PATH_SETTINGS, ticket=signing.dumps(state, salt=salt, compress=True)))
    if previous != state:
        raise ValidationError('This setting changed. Review the current value again.')
    if clear:
        stored.delete()
    else:
        Setting.objects.update_or_create(pk=key, defaults={'value': proposed})
    if is_policy:
        Event.objects.create(kind='metadata_policy', message='Desired metadata policy saved; no files queued',
                             data={'output':output, 'actor':request.user.pk, 'copy_from':copy_from})
    else:
        effective = cfg.effective()
        if effective[key] != proposed:
            raise ValidationError('The effective value changed. Review this setting again.')
        if key in cfg.identification.FIELDS:
            Event.objects.create(kind='identification_policy', message='Identification or review setting changed',
                data={'actor':request.user.pk, 'setting':key, 'before':current, 'after':proposed, 'action':action})
        if key in cfg.PATH_SETTINGS:
            if key != 'BACKUP_DIRECTORY_PATH':
                control.adoption_scanned = False
                control.adoption_error = ''
                control.save(update_fields=['adoption_scanned','adoption_error','updated_at'])
            Event.objects.create(kind='path_setting', message='Path changed without moving files',
                                 data={'setting':key,'actor':request.user.pk})
    receipt = {'anchor': anchor, 'message': 'Override cleared' if clear else
               'Output policy saved' if is_policy else 'Setting saved'}
    if is_policy:
        receipt['detail'] = 'No files were queued. Existing copies require a separate update.'
    elif key in cfg.identification.FIELDS:
        receipt['detail'] = 'New worker attempts use the saved policy. Existing reviews and approvals were left unchanged.'
    elif key == 'NUMBER_OF_WORKERS':
        receipt['detail'] = f'Worker limit · {current} → {proposed}. Processing pause settings were kept.'
    elif key in cfg.PATH_SETTINGS:
        receipt['detail'] = 'No files were moved.' if key == 'BACKUP_DIRECTORY_PATH' else (
            'No files were moved. Permanent locations will be reconciled.')
    else:
        receipt['detail'] = 'Effective source · ' + (origin if clear else 'Saved override')
    request.session['settings_notice'] = receipt
    return redirect(reverse('settings') + '#' + anchor)
