"""Reset inventory, review and admission. The browser never deletes media."""
from contextlib import contextmanager
import hashlib
import json
import logging
import os
import re
import secrets
import stat
import tempfile
import time
import uuid

from django.contrib.auth import get_user_model
from django.contrib.auth.hashers import check_password
from django.core import signing
from django.db import connections, transaction
from django.utils import timezone
from django.utils.crypto import constant_time_compare, salted_hmac

from . import archive_io, backups, erase_database, erase_paths, erase_policy as policy
from .configuration import effective, ROLES
from .models import (Control, Job, MaintenanceEvent, BulkRetryRequest, MetadataRequest, Reconsideration)


ACTIVE = ('planning','building','ready','queued','running','held')
WINDOW = 900
COOKIE = 'mm_erase'


def current():
    return MaintenanceEvent.objects.filter(kind='erase').order_by('-pk').first()


def _signature(value):
    payload = json.dumps(value,sort_keys=True,separators=(',',':'),default=str)
    return salted_hmac('trackspindle.reset.v1',payload,algorithm='sha256').hexdigest()


def _roots(config):
    return {role:config[key] for role,key in {**ROLES,'backups':'BACKUP_DIRECTORY_PATH'}.items()}


def _name(details):
    key = details['nonce']
    if not re.fullmatch('[a-f0-9]{32}',key):
        raise ValueError('Invalid reset record.')
    return key + '.plan'


@contextmanager
def receipt(details, *, create=False):
    if not details['selected']:
        yield None
        return
    with archive_io.private_directory(policy.PLAN_DIR,create=create) as parent:
        if os.fstat(parent).st_uid != os.geteuid():
            raise ValueError('Reset plan directory must be private and owned by the application.')
        name = _name(details)
        flags = os.O_CREAT|os.O_EXCL|os.O_RDWR if create else os.O_RDONLY
        fd = os.open(name, flags|os.O_NOFOLLOW|os.O_NONBLOCK, 0o600, dir_fd=parent)
        with os.fdopen(fd,'w+b' if create else 'rb') as stream:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                    or info.st_nlink != 1 or info.st_mode & 0o077):
                raise ValueError('Unsafe reset inventory.')
            if create:
                yield stream
                stream.flush()
                os.fsync(fd)
                os.fsync(parent)
            stream.seek(0)
            if create:
                details['digest'] = hashlib.file_digest(stream,'sha256').hexdigest()
            else:
                # Work from an unlinked, authenticated copy. The original must
                # remain available for recovery but cannot change this pass.
                with tempfile.TemporaryFile(dir=policy.PLAN_DIR) as snapshot:
                    digest = hashlib.sha256()
                    while block := stream.read(1024*1024):
                        digest.update(block)
                        snapshot.write(block)
                    if not constant_time_compare(digest.hexdigest(),details['digest']):
                        raise ValueError('Reset inventory changed. Prepare a new preview.')
                    snapshot.seek(0)
                    yield snapshot


def remove_receipt(details):
    if not details.get('selected'):
        return
    try:
        with archive_io.private_directory(policy.PLAN_DIR) as parent:
            name = _name(details)
            info = os.stat(name,dir_fd=parent,follow_symlinks=False)
            if stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid() and info.st_nlink == 1:
                os.unlink(name,dir_fd=parent)
                os.fsync(parent)
    except (OSError,ValueError):
        # An unreachable private inventory is inert without its database authorization.
        pass


def update(event, **changes):
    """Never advance a replaced plan, including after database restore."""
    old = event.state
    state = changes.pop('state',old)
    now = timezone.now()
    data = {**event.details,**changes}
    if not MaintenanceEvent.objects.filter(pk=event.pk,kind='erase',state=old,
            updated_at=event.updated_at,details__nonce=data['nonce']).update(
            state=state,details=data,updated_at=now):
        raise ValueError('Reset changed. Return to Database and review the latest state.')
    event.state, event.updated_at, event.details = state, now, data


def problem(exc):
    if type(exc) is ValueError:
        return str(exc)[:300]
    if isinstance(exc,OSError):
        return 'Storage unavailable or changed. Check permissions, capacity, paths and links before continuing.'
    return 'Reset stopped. Inspect database access, storage and the last completed phase before continuing.'


def _registered_paths(inventory,stream,stop,report):
    """Count advisory catalog matches in bounded batches, including files the scanner ignores."""
    from .discovery import path_key, UnrepresentablePath
    from .models import Location
    from .ownership import location_state
    pending = {}
    last = time.monotonic()

    def flush():
        if stop.is_set():
            raise InterruptedError()
        for row in Location.objects.filter(path_key__in=pending,present=True).only(
                'path_key','role','root','relative_path','asset_id','track_id','managed','present'):
            role, root, name = pending[row.path_key]
            if (row.role,row.root,row.relative_path)==(role,root,name):
                groups = inventory[role]['ownership']
                groups['Unregistered'] -= 1
                groups[location_state(row).label] += 1
        pending.clear()

    for role in ('pre-share','share','jellyfin'):
        inventory[role]['ownership'] = {'Managed':0,'Adopted':0,'Ownership uncertain':0,
                                        'Unregistered':inventory[role]['files']}
    stream.seek(0)
    for line in stream:
        role, parts, _, stamp = json.loads(line)
        if 'ownership' not in inventory[role] or stat.S_ISDIR(stamp[1]):
            continue
        root, name = inventory[role]['path'], '/'.join(parts)
        try:
            pending[path_key(role,root,name)] = (role,root,name)
        except UnrepresentablePath:
            continue
        if len(pending)>=1000:
            flush()
            if time.monotonic()-last >= 1:
                report({'phase':'Checking catalog paths','current':role})
                last = time.monotonic()
    if pending:
        flush()


def build_preview(event,stop):
    update(event,state='building',progress={'phase':'Counting database records'})
    def report(values):
        if stop.is_set():
            raise InterruptedError()
        update(event,progress={'phase':'Inspecting files',**values})
        connections.close_all()
    try:
        config = effective()
        check_policy(event,config)
        database = erase_database.inventory()
        connections.close_all()
        details = dict(event.details)
        with receipt(details,create=True) as stream:
            inventory = erase_paths.inventory(config,details['selected'],stream,report)
            if stream is not None:
                _registered_paths(inventory,stream,stop,report)
        update(event,state='ready',progress={},database=database,inventory=inventory,
               digest=details.get('digest'),expires=int(time.time())+WINDOW)
    except Exception as exc:
        remove_receipt(event.details)
        update(event,state='failed',error=problem(exc))
    finally:
        connections.close_all()


def _settings(options,config,after):
    if not options['keep_settings']:
        return _signature([config,after])
    overrides, profiles = erase_database.validate_settings()
    return _signature(['all-settings-v2',config,after,overrides,
                       {key:[row.enabled,row.options] for key,row in profiles.items()}])


def check_policy(event,config):
    data = event.details
    selected, after = policy.validate(data['options'],config)
    if (list(selected)!=data['selected'] or _roots(config)!=data['paths'] or _roots(after)!=data['after']
            or _settings(data['options'],config,after)!=data['settings']):
        raise ValueError('Settings or reset permissions changed. Prepare a fresh preview.')
    return selected


def _actor(pk):
    actor = get_user_model().objects.select_for_update().filter(
        pk=pk,is_active=True,is_staff=True,is_superuser=True).first()
    if actor is None:
        raise ValueError('An active superuser account is required.')
    return actor


def _admit(control,event=None):
    if backups.reconciliation_pending(backups.latest_restore()):
        raise ValueError('Wait for restored library inventory to finish before resetting.')
    if (not control.paused or control.setup_phase not in ('ready','hold') or control.review_sweeping
            or Job.objects.filter(state='running').exists()):
        raise ValueError('Pause processing and wait for active work to finish.')
    if (MaintenanceEvent.objects.filter(state__in=['queued','running','marking'])
            .exclude(kind='permanent_reconcile').exclude(pk=event.pk if event else None).exists()
            or MetadataRequest.objects.filter(state__in=['queued','running']).exists()
            or BulkRetryRequest.objects.filter(state__in=['preparing','queued','running']).exists()
            or Reconsideration.objects.filter(state__in=['previewing','queuing']).exists()):
        raise ValueError('Finish other maintenance, metadata requests and bulk work first.')


def _locked(event):
    row = MaintenanceEvent.objects.select_for_update().filter(pk=event.pk,kind='erase').first()
    if not row or row.updated_at!=event.updated_at or row.state!=event.state or row.details!=event.details:
        raise ValueError('This preview has changed. Reload the reset page.')
    return row


@transaction.atomic
def plan(request, options):
    control = Control.objects.select_for_update().get(pk=1)
    _actor(request.user.pk)
    _admit(control)
    if MaintenanceEvent.objects.filter(kind='erase',state__in=ACTIVE).exists():
        raise ValueError('Review or discard the existing reset first.')
    config = effective()
    selected, after = policy.validate(options,config)
    return MaintenanceEvent.objects.create(kind='erase',state='planning',details={
        'actor':request.user.pk,'session':_signature(request.session.session_key),
        'nonce':uuid.uuid4().hex,'options':options,'paths':_roots(config),'after':_roots(after),
        'selected':list(selected),'pause':control.pause_revision,'settings':_settings(options,config,after),
        'progress':{'phase':'Waiting for preview'}})


@transaction.atomic
def discard(request,event):
    control = Control.objects.select_for_update().get(pk=1)
    _actor(request.user.pk)
    row = _locked(event)
    if row.state not in ('planning','ready','held'):
        raise ValueError('This reset cannot be discarded now.')
    if row.details.get('started'):
        # Files already unlinked cannot be rolled back by cancelling. Invalidate
        # old first-start confirmations and require a full inventory before claims.
        control.setup_phase = 'hold'
        control.setup_access = {'incomplete_reset':True}
        control.paused = True
        control.pause_revision += 1
        control.adoption_scanned = False
        control.save(update_fields=['setup_phase','setup_access','paused','pause_revision',
                                    'adoption_scanned','updated_at'])
    update(row,state='cancelled',discarded_by=request.user.pk)
    transaction.on_commit(lambda: remove_receipt(row.details))


def _review(request,event):
    return [request.user.pk, _signature(request.session.session_key),event.pk,event.state,
            event.updated_at.isoformat(),_signature(event.details)]


def ticket(request,event):
    if event.state not in ('ready','held'):
        raise ValueError('Wait for the preview before confirming.')
    return signing.dumps(_review(request,event),salt='native.erase.confirm')


def approve(request,event,token,password,phrase,raw_phrase,backup_phrase):
    encoded = request.user.password
    if not password or not check_password(password,encoded):
        raise ValueError('Check your current password.')
    try:
        reviewed = signing.loads(token,salt='native.erase.confirm',max_age=WINDOW)
    except signing.BadSignature:
        raise ValueError('Review expired. Reload the reset page.') from None
    with transaction.atomic():
        control = Control.objects.select_for_update().get(pk=1)
        actor = _actor(request.user.pk)
        row = _locked(event)
        d = row.details
        if (row.state not in ('ready','held') or reviewed!=_review(request,row)
                or actor.password!=encoded or actor.pk!=d['actor'] or control.pause_revision!=d['pause']
                or (row.state=='ready' and (time.time()>d['expires'] or d['session']!=reviewed[1]))):
            raise ValueError('Reset review expired or no longer matches. Discard it and prepare a new preview.')
        _admit(control,row)
        check_policy(row,effective())
        options = d['options']
        if (phrase != policy.phrase(options) or raw_phrase != ('DELETE RAW FILES' if options['raw'] else '')
                or backup_phrase != ('DELETE BACKUPS' if options['backups'] else '')):
            raise ValueError('Enter every confirmation phrase exactly as shown.')
        secret = secrets.token_urlsafe(32)
        update(row,state='queued',error='',approved=int(time.time()),authority=_signature([actor.pk,encoded]),
               capability=hashlib.sha256(secret.encode()).hexdigest(),
               progress={'phase':'Waiting for exclusive maintenance'})
    return secret


def startup():
    """Never resume a destructive request merely because the container restarted."""
    for event in MaintenanceEvent.objects.filter(kind='erase',state__in=ACTIVE):
        if event.state in ('running','held') or event.details.get('started'):
            Control.objects.filter(pk=1).update(paused=True,setup_phase='hold')
            update(event,state='held',error=event.details.get('error') or
                   'Reset interrupted. Review the remaining work and confirm again. Deleted files cannot be restored here.')
        else:
            update(event,state='failed',error='Preview cancelled at restart. Prepare a new reset.')
            remove_receipt(event.details)


def status(request):
    """Read-only, short-lived status survives invalidation of all login sessions."""
    secret = request.COOKIES.get(COOKIE,'')
    if not secret:
        return None
    event = current()
    if not event:
        return None
    d = event.details
    if (time.time() - d.get('finished',d.get('approved',0)) > 86400
            or not constant_time_compare(hashlib.sha256(secret.encode()).hexdigest(),d.get('capability',''))):
        return None
    return {'state':event.state,'progress':d.get('progress',{}),'summary':d.get('summary',{}),
            'error':d.get('error','')}


def _authorize(event, control, require_owner):
    require_owner()
    _locked(event)
    d = event.details
    if event.state not in ('queued','running') or control.pause_revision != d['pause']:
        raise ValueError('Processing or maintenance changed. Review a fresh preview.')
    actor = _actor(d['actor'])
    if _signature([actor.pk,actor.password]) != d['authority']:
        raise ValueError('Account changed. Request a new preview.')
    _admit(control,event)
    config = effective()
    check_policy(event,config)
    return config


def _safety_backup(event,config,report):
    """Verify the signed archive before the first unlink. Reuse it across recovery."""
    data = event.details
    saved = data.get('backup_id')
    identifier = saved or data.get('backup_request') or uuid.uuid4().hex
    last = 0
    def progress(_,count,total=None):
        nonlocal last
        now = time.monotonic()
        if now-last >= 1 or count == total:
            report(phase,{'bytes':count})
            last = now
    try:
        # A crash between archive publication and journal update leaves the
        # original UUID reserved. Never overwrite an existing pair.
        if not saved:
            phase = 'Creating database safety backup'
            report(phase)
            if not data.get('backup_request'):
                update(event,backup_request=identifier)
            existing = backups.paths(config,identifier,create=True)
            if not any(os.path.lexists(item) for item in existing):
                written = backups.create(config,progress=progress,identifier=identifier)
                update(event,backup_signature=_signature(written))
            elif not data.get('backup_request'):
                raise ValueError
        phase = 'Verifying database safety backup'
        report(phase)
        archive,_,manifest,stamp = backups.checked_pair(config,identifier,full=True,progress=progress)
        archive.close()
        signature = _signature(manifest)
        expected = event.details.get('backup_signature')
        if (backups.require_supported(manifest)!=backups.SCHEMA
                or (expected or saved) and signature!=expected):
            raise ValueError
        update(event,backup_id=identifier,backup_signature=signature)
        return stamp
    except Exception as exc:
        raise ValueError('Safety backup failed. Check private backup storage, signing key, free space and database access.') from exc


def _check_backup(event,config,stamp):
    if stamp is None:
        return
    try:
        stream,_,manifest,current = backups.checked_pair(config,event.details['backup_id'],full=False)
        stream.close()
        if current!=stamp or _signature(manifest)!=event.details['backup_signature']:
            raise ValueError
    except (OSError,ValueError) as exc:
        raise ValueError('The verified safety backup changed. Inspect backup storage before continuing.') from exc


def _run(event, require_owner, display):
    """The supervisor owns both maintenance locks and has joined every other writer."""
    with transaction.atomic():
        control = Control.objects.select_for_update().get(pk=1)
        config = _authorize(event,control,require_owner)
        if event.state!='queued' or not 0 <= time.time()-event.details['approved'] <= WINDOW:
            raise ValueError('Approval expired. Review the current reset again.')
        update(event,state='running',progress={'phase':'Checking the reviewed scope'})

    d = event.details
    options = d['options']
    mode = policy.MODES[options['mode']]
    selected = d['selected']
    counts = d['database']['counts']
    if erase_database.inventory()['counts'] != counts:
        raise ValueError('Database counts changed since review. Request a new preview.')
    total = sum(d['inventory'][role][key] for role in selected for key in ('files','directories'))
    baseline = None

    def report(phase, values=None):
        nonlocal baseline
        require_owner()
        values = dict(values or {})
        offset = values.pop('offset',None)
        if offset is not None:
            done = values['files'] + values['directories']
            values['remaining'] = max(0,total-done)
            now = time.monotonic()
            if baseline is None:
                baseline = (done,now)
            elif done > baseline[0]:
                values['eta'] = round(values['remaining']*(now-baseline[1])/(done-baseline[0]))
        progress = {'phase':phase,**values}
        update(event,progress=progress,**({'offset':offset,'removed':values} if offset is not None else {}))
        display(progress)

    report('Checking the reviewed scope')
    with receipt(d) as stream:
        stamp = _safety_backup(event,config,report) if options['backup'] else None

        def begin_removal():
            _check_backup(event,config,stamp)
            with transaction.atomic():
                _authorize(event,Control.objects.select_for_update().get(pk=1),require_owner)
                update(event,started=True)
        report('Checking remaining entries')
        def removing(values):
            if 'offset' in values:
                report('Erasing reviewed entries',values)
            else:
                report('Checking files',values)
        removed = erase_paths.erase(config,selected,d['inventory'],stream,d.get('offset',0),removing,
                                    resume=bool(d.get('started')),on_verified=begin_removal)

    _check_backup(event,config,stamp)
    report('Resetting the database',removed)
    summary = {**removed,'mode':mode.key,'kept_users':mode.keep_users,'media':mode.media,
               'users':counts['Users'] if mode.keep_users else 0,'raw_preserved':not options['raw'],
               'backup_id':event.details.get('backup_id'),'kept_settings':options['keep_settings'],
               'backups_erased':options['backups']}

    def completed():
        # Written in the same transaction as TRUNCATE. No previous session,
        # pathname, actor, approval or old catalog payload crosses this point.
        require_owner()
        return MaintenanceEvent.objects.create(kind='erase',state='succeeded',details={
            'nonce':d['nonce'],'capability':d['capability'],'finished':int(time.time()),
            'summary':summary,'progress':{'phase':'Reset complete. Restarting paused.',**removed}})

    erase_database.reset(keep_users=mode.keep_users,keep_settings=options['keep_settings'],
        actor=d['actor'],guard=lambda control:_authorize(event,control,require_owner),completed=completed)
    remove_receipt(d)


def execute(event, require_owner):
    """A failed or ambiguous commit can never be overwritten by a stale event."""
    from . import logfiles, restore_status
    if logfiles.handler:
        logging.getLogger().removeHandler(logfiles.handler)
    try:
        with restore_status.serve(event.details['capability'],reset=True) as display:
            _run(event,require_owner,display)
    except Exception as exc:
        connections.close_all()
        with transaction.atomic():
            control = Control.objects.select_for_update().get(pk=1)
            row = MaintenanceEvent.objects.select_for_update().filter(pk=event.pk,kind='erase',
                state__in=['queued','running'],details__nonce=event.details['nonce']).first()
            if row:
                if row.details.get('started'):
                    control.paused = True
                    control.setup_phase = 'hold'
                    control.save(update_fields=['paused','setup_phase','updated_at'])
                    update(row,state='held',error=problem(exc))
                else:
                    update(row,state='failed',error=problem(exc))
                    transaction.on_commit(lambda: remove_receipt(row.details))
    finally:
        connections.close_all()
