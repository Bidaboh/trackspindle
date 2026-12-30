"""Display and review one installation setting at a time. Keep credentials separate."""
import hashlib
import json
import os
import re
import stat
from pathlib import Path

from django.core import signing
from django.core.exceptions import ValidationError
from django.db import connection, transaction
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
        if key in cfg.LIMIT_WARNINGS.values():continue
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
        if key in cfg.LIMIT_WARNINGS and values.get(cfg.LIMIT_WARNINGS[key]):
            row['help'] = 'Invalid configured value. The safe fallback is shown. Correct the setting. ' + row['help']
        if key in ('DISCOVERY_INTERVAL_SECONDS', 'BACKUP_INTERVAL_HOURS'):
            row['maximum'] = cfg.interval_maxima()[key]
        if key == 'LOG_RETENTION_DAYS':
            row['minimum'], row['maximum'] = 1, cfg.interval_maxima()[key]
            row['help'] += f" Enter 1 to {row['maximum']:,} days."
            if values.get('invalid_log_retention'):
                row['help'] = 'Automatic removal of old logs is paused until this value is corrected. ' + row['help']
        if key in cfg.SECONDS_LIMITS:
            row['minimum'], row['maximum'] = 1, cfg.interval_maxima()[key]
            row['help'] += f" Enter 1 to {row['maximum']:,} seconds."
            row['impact'] = 'Next statistics collection' if key == 'STATISTICS_REFRESH_SECONDS' else 'New requests and worker attempts'
        if key == 'MUSICBRAINZ_SERVER_URL' and values.get('invalid_primary_url'):
            row['help'] = 'MusicBrainz requests are disabled until you correct this URL. ' + row['help']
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
        row['changed'] = value != default or bool(values.get(cfg.LIMIT_WARNINGS.get(key)))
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
                if key in cfg.SECONDS_LIMITS:
                    row.update(repairable=True, fallback=display(default), origin='Default')
        row['proposal'] = row['value']
        rows.append(row)
    return list(cfg.settings_groups(rows)), roles


def safe_text(key, value):
    """Only restore ordinary editable text. Never redisplay credentials or tickets."""
    from urllib.parse import unquote
    from .logfiles import diagnostic
    if len(value) > 8192 or not value.isprintable():
        return False
    decoded = unquote(value)
    if (not decoded.isprintable() or diagnostic(decoded) != decoded
            or re.search(r'(?i)(?:password|passwd|secret|credential|token|authorization|'
                         r'cookie|sessionid|ticket|api[_-]?key|(?:app|user|client)[_-]?key|'
                         r'bearer\s|basic\s|[A-Za-z0-9_-]{32,})', decoded)):
        return False
    if key in cfg.MB_BASES:
        return not any(c in decoded for c in '@?#=&')
    if key == 'MUSICBRAINZ_USER_AGENT':
        return not any(c in decoded for c in '@?#=&')
    if key in cfg.PATH_SETTINGS or key in ('DISCOVERY_EXCLUDE_GLOBS', 'PAUSED_JOB_TYPES', 'TIMEZONE'):
        return '://' not in decoded and '@' not in decoded and '=' not in decoded
    return False


def redisplay(post, groups, outputs, name, output, error):
    # Always restart from an unsigned, field-by-field proposal. A failed
    # confirmation contains no trusted edit fields.
    editing = ('ticket' not in post and post.getlist('action') == ['save']
               and post.getlist('name') == [name])
    if output:
        row = next(item for item in outputs if item['name'] == output)
        row['problem'] = error
        if editing and post.getlist('output') == [output]:
            policy.redisplay(row, post)
        return
    row = next(row for _, _, rows in groups for row in rows if row['name'] == name)
    row['problem'] = error
    if not editing or len(post.getlist('value')) != 1:
        return
    value = post['value']
    if row['choices']:
        safe = value in row['choices']
    elif row['numeric']:
        safe = len(value) <= 64 and re.fullmatch(r'-?[0-9]*(?:\.[0-9]+)?', value)
    else:
        safe = safe_text(name, value)
    if safe:
        row.update(proposal=value, redisplayed=True)


RAW = 'RAW_FILES_DIRECTORY_PATH'
EXCLUSIONS = 'DISCOVERY_EXCLUDE_GLOBS'


def hold_observation(record, values, mode):
    """Require this job's hidden alternative. A raw or permanent fallback cannot prove a hold."""
    from . import retention, reviews
    from .discovery import observation_matches, path_key
    root = retention.role_root(values, 'hold')
    relative = record['held_location__relative_path']
    asset = record['held_location__asset_id']
    expected = record['held_location__asset__sha256']
    recorded = record['job__result__asset_id']
    digest = record['job__result__analysis__sha256']
    if (not asset or not expected or asset != record['job__location__asset_id']
            or (recorded and recorded != str(asset)) or (digest and digest != expected) or not (recorded or digest)
            or record['held_location__role'] != 'hold' or not record['held_location__present']
            or record['held_location__root'] != str(root)
            or not relative or Path(relative).parts[:1] != ('.review-hold',)
            or record['held_location__path_key'] != path_key('hold', root, relative)):
        raise ValueError('Missing review hold evidence')
    if mode == 'preview':
        return
    path = retention.safe_path(root, relative)
    if mode == 'verify':
        audit = reviews._SourceAudit(values)
        if not audit.verify(path, expected):
            raise ValueError('Review hold is unavailable or changed')
    with retention.open_directory(path.parent) as parent:
        info = retention.entry_info(parent, path.name)
        if (not info or not stat.S_ISREG(info.st_mode) or not observation_matches(
                info, record['held_location__signature'], record['held_location__portable_signature'])):
            raise ValueError('Review hold observation changed')
        stamp = reviews.file_stamp(info)
        if mode == 'verify' and stamp != audit.stamp:
            raise ValueError('Review hold changed after hashing')
        return stamp


def protect_review_inputs(key, proposed, values, *, mode):
    """Stream affected cases in the same order for verification and admission."""
    from django.db.models import F
    from .discovery import exclusion_patterns, excluded_path
    # Only consider observations the current change would retire. Restoring
    # an earlier directory or removing an exclusion must remain possible.
    active = Review.objects.filter(state__in=['pending','preparing','approved','retrying'],
        job__kind='raw', job__location__role='raw', job__location__root=values[RAW],
        job__location__generation=F('job__generation')).order_by('pk').values(
            'pk', 'state', 'job_id', 'job__location_id', 'job__generation', 'job__signature',
            'job__location__relative_path', 'job__location__asset_id',
            'job__result__asset_id', 'job__result__analysis__sha256',
            'held_location_id', 'held_location__role', 'held_location__root', 'held_location__relative_path',
            'held_location__path_key', 'held_location__present', 'held_location__generation',
            'held_location__signature', 'held_location__portable_signature',
            'held_location__asset_id', 'held_location__asset__sha256')
    before = exclusion_patterns(values[EXCLUSIONS])
    after = exclusion_patterns(proposed) if key == EXCLUSIONS else None
    proof = hashlib.sha256()
    cursor = None
    affected = False
    while True:
        page = list((active.filter(pk__gt=cursor) if cursor else active)[:100])
        if not page:
            return proof.digest() if affected else None
        if mode != 'preview':
            # Do not keep a server cursor or pool slot across audio reads.
            connection.close()
        for record in page:
            path = record['job__location__relative_path']
            if after is not None and (not excluded_path(path, after) or excluded_path(path, before)):
                continue
            affected = True
            try:
                stamp = hold_observation(record, values, mode)
            except (OSError, RuntimeError, TypeError, ValueError):
                raise ValidationError(
                    f"Review {record['pk']} needs its original raw source. Keep the current directory and "
                    "include the file, or restore the hidden review copy and check access. "
                    "If a scan is waiting, restore the previous directory and exclusions.") from None
            proof.update(json.dumps([record, stamp], sort_keys=True, default=str).encode())
        cursor = page[-1]['pk']


def source_revision(*, lock=False):
    with connection.cursor() as cursor:
        cursor.execute('SELECT revision FROM native_review_inputs WHERE singleton' +
                       (' FOR UPDATE SKIP LOCKED' if lock else ''))
        row = cursor.fetchone()
        if not row:
            raise ValidationError('Review sources are changing or unavailable. Review again.')
        return row[0]


def lock_discovery():
    token = int.from_bytes(hashlib.sha256(b'native-discovery-settings').digest()[:8], 'big', signed=True)
    with connection.cursor() as cursor:
        cursor.execute('SELECT pg_try_advisory_xact_lock(%s)', [token])
        if not cursor.fetchone()[0]:
            raise ValidationError('A discovery scan is active. Retry after the scan finishes.')


def check_running(values, proposed):
    from .discovery import exclusion_patterns, excluded_path
    before = exclusion_patterns(values[EXCLUSIONS])
    after = exclusion_patterns(proposed)
    paths = Job.objects.filter(kind='raw', state='running', location__root=values[RAW]
                              ).values_list('location__relative_path', flat=True)
    if any(excluded_path(path, after) and not excluded_path(path, before) for path in paths):
        raise ValidationError('A running raw job uses a newly excluded path. Wait for it to finish.')


def check_path(key, proposed, values):
    reasons = path_blocks()[key]
    if reasons:
        raise ValidationError(reasons)
    connection.close()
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


def review_change(request, name, output, *, admission=None):
    """Preflight outside locks. Repeat only cheap checks during final admission."""
    final = admission is not None
    if final:
        control, checked, revision = admission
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
    settings = Setting.objects.select_for_update() if final else Setting.objects
    stored = settings.filter(pk=key).first()
    if clear and not stored:
        raise ValidationError('There is no longer a saved override.')
    origin = 'Environment' if not is_policy and key in os.environ else 'Default'
    copy_from = ''
    values = None
    preflight = None
    if is_policy:
        current = policy.for_output(output)
        if action == 'copy':
            copy_from = previous['copy_from'] if previous else request.POST.get('copy_from')
            if copy_from not in policy.OUTPUTS or copy_from == output:
                raise ValidationError('Select a different source output.')
            source = settings.filter(pk=policy.SETTING_PREFIX + copy_from).first()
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
        if clear:
            try:
                proposed = fallback(key)
            except ValidationError:
                if key not in cfg.SECONDS_LIMITS:
                    raise
                origin = 'Default (invalid environment)'
                proposed = cfg.DEFAULTS[key]
        else:
            proposed = cfg.validate(key, raw)
        if not final:
            if key in cfg.PATH_SETTINGS:
                check_path(key, proposed, values)
            if not previous and key in (RAW, EXCLUSIONS) and proposed != current:
                protect_review_inputs(key, proposed, values, mode='preview')
        elif key in cfg.PATH_SETTINGS or key == EXCLUSIONS:
            if checked != values:
                raise ValidationError('Settings changed during the source check. Review again.')
            if key in cfg.PATH_SETTINGS:
                reasons = path_blocks()[key]
                if reasons:
                    raise ValidationError(reasons)
            if key in (RAW, EXCLUSIONS) and proposed != current:
                if key == EXCLUSIONS:
                    check_running(values, proposed)
                if source_revision(lock=True) != revision:
                    raise ValidationError('Review sources changed during the check. Review again.')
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
    if not final:
        from .first_setup import active_actor
        from django.http import HttpResponseForbidden
        proof = None
        if key in (RAW, EXCLUSIONS) and proposed != current:
            preflight = source_revision()
            proof = protect_review_inputs(key, proposed, values, mode='verify')
            # Re-read the narrow case records and file identities after all
            # slow hashing. The revision below fences concurrent review and
            # location changes through commit without a scan under Control.
            if proof is not None and (source_revision() != preflight or
                    protect_review_inputs(key, proposed, values, mode='recheck') != proof):
                raise ValidationError('Review sources changed during the check. Review again.')
        with transaction.atomic():
            if key in cfg.PATH_SETTINGS or key == EXCLUSIONS:
                lock_discovery()
            control = Control.objects.select_for_update(skip_locked=proof is not None).filter(pk=1).first()
            if not control:
                raise ValidationError('Processing settings are busy. Check the review sources again.')
            if not active_actor(request):
                return HttpResponseForbidden('Active staff access is required.')
            if MaintenanceEvent.objects.filter(kind='restore', state__in=['queued','running']).exists():
                raise ValidationError('Restore is queued or running')
            return review_change(request, name, output, admission=(control, values, preflight))
    if key.startswith('MUSICBRAINZ_'):
        # A health response for an old endpoint cannot announce recovery
        # across a settings change. The reader locks the same provider row.
        from .models import ProviderLimit
        ProviderLimit.objects.select_for_update().filter(pk='musicbrainz').first()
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
        if key == EXCLUSIONS and current != proposed:
            from .publication import record_visibility
            record_visibility(effective, previous=current)
        if key in cfg.identification.FIELDS:
            Event.objects.create(kind='identification_policy', message='Identification or review setting changed',
                data={'actor':request.user.pk, 'setting':key, 'before':current, 'after':proposed, 'action':action})
        if key in cfg.PATH_SETTINGS:
            if key != 'BACKUP_DIRECTORY_PATH':
                if current != proposed:
                    from .statistics import record_root_change
                    record_root_change([key])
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
