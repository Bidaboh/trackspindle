"""Explicit metadata maintenance in the common queue, never adopt-time writes."""
from . import worker_runtime
import os
import uuid
from django.core.exceptions import ObjectDoesNotExist
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from . import metadata,retention,queue,upgrades,portable_tags,output_metadata,artwork,metadata_policy,measurements
from .models import AudioAsset,Control,Edition,Event,FileOperation,Job,Location,Track,MaintenanceEvent
from .discovery import checked_path

def managed(config):
    return Location.objects.filter(managed=True,present=True,asset__isnull=False,track__isnull=False).filter(
        Q(role='pre-share',root=config['PRE_SHARE_DIRECTORY_PATH'])|Q(role='jellyfin',root=config['JELLYFIN_MUSIC_LIBRARY_DIRECTORY_PATH']))

def observation(loc):
    from .identification_evidence import digest
    return digest([str(loc.pk), str(loc.track_id), str(loc.track.edition_id), str(loc.asset_id),
                   loc.generation, loc.role, loc.root, loc.relative_path, loc.signature])


def selection(location, config, *, lock=False):
    from .identification_evidence import digest
    locations = managed(config).select_related('track')
    jobs = Job.objects.filter(kind='metadata_update', state__in=['queued','running','blocked','failed'])
    if lock:
        locations = locations.select_for_update(of=('self',))
        jobs = jobs.select_for_update()
    anchor = locations.get(pk=location)
    rows = list(locations.filter(track_id=anchor.track_id, asset_id=anchor.asset_id).order_by('pk'))
    active = jobs.filter(result__track_id=str(anchor.track_id), result__asset_id=str(anchor.asset_id)
                        ).order_by('-created_at','-pk').first()
    prior = [str(active.pk), active.state, active.updated_at.isoformat(),
             active.result.get('request_id')] if active else None
    scope = digest([observation(anchor), [observation(row) for row in rows], prior])
    return anchor, rows, active, scope


def preview(location, shown):
    from .configuration import effective
    from .restore_dispatch import blocked
    if blocked():
        raise ValueError('Wait for restore and inventory to finish. Then reopen Audio Catalog.')
    anchor, rows, active, scope = selection(location, effective())
    if shown != observation(anchor):
        raise ValueError('This file changed. Reopen Audio Catalog and select it again.')
    choices = [('Track ID', str(anchor.track_id)), ('Source asset', str(anchor.asset_id))]
    choices.extend((row.role, f'{row.root}/{row.relative_path} · generation {row.generation}') for row in rows)
    if active:
        choices.append(('Existing update', f'{active.pk} · {active.state}'))
    return scope, choices


@transaction.atomic
def enqueue(location,config,actor,restart=False,*,expected=None,planned=None):
    Control.objects.select_for_update().get(pk=1)
    if not config['MEDIA_WRITE_ENABLED']:
        raise ValueError('Media writes are disabled')
    from .configuration import effective
    from .restore_dispatch import blocked, staff_allowed
    # A direct file selection is a new staff action. Dispatchers expand
    # previously admitted requests against their own recorded observations.
    if planned is None:
        if not staff_allowed(actor,config,reconciled=True):
            raise ValueError('Staff access, inventory or settings changed. Reopen the selection.')
    elif blocked() or config != effective():
        raise ValueError('Inventory or settings changed. Reopen the selection after reconciliation.')
    anchor, rows, active, scope = selection(location, config, lock=True)
    if planned is not None:
        if planned != (anchor.track_id, anchor.track.edition_id, anchor.asset_id, anchor.generation):
            raise ValueError('The planned managed file changed. Select the current copy again.')
    elif not expected or expected != scope:
        raise ValueError('The managed files or previous update changed. Review the selection again.')
    track=anchor.track
    if active:
        if active.state in ('queued','running') or not restart:
            return active
        if FileOperation.objects.filter(job=active,state__in=['pending','conflict']).exists():
            raise ValueError('Cancel or complete every outstanding intent before requesting again')
        queue.record_request_outcome(active,active.state,active.finished_at)
        active.state='superseded';active.finished_at=timezone.now();active.save(update_fields=['state','finished_at','updated_at'])
        Event.objects.create(job=active,kind='metadata_superseded',message='Administrator requested fresh metadata correction; previous bytes and history retained',data={'actor':actor})
    if FileOperation.objects.filter(details__track=str(track.pk),state__in=['pending','conflict']).exists():
        raise ValueError('Resolve existing file operations first')
    targets=[{'id':str(r.pk),'generation':r.generation,'role':r.role,'root':r.root,'relative':r.relative_path,'signature':r.signature} for r in rows]
    if not targets:raise ValueError('No managed permanent files')
    job,created=Job.objects.get_or_create(location=anchor,generation=anchor.generation,kind='metadata_update',
        defaults={'signature':anchor.signature,'edition_id':track.edition_id,'priority':5})
    if not created:
        queue.record_request_outcome(job,job.state,job.finished_at)
        # The same observation may need a later catalog correction after an
        # already-canonical no-op. Keep previous attempts and result history.
        Event.objects.create(job=job,kind='metadata_previous_result',message='Previous metadata maintenance result',data=job.result)
    job.result={'asset_id':str(anchor.asset_id),'track_id':str(track.pk),'targets':targets,'actor':actor,'request_id':uuid.uuid4().hex}
    job.edition_id=track.edition_id;job.step='metadata_queued';job.state='queued';job.finished_at=None;job.priority=5
    job.retry_baseline=job.attempts;job.available_at=timezone.now();job.error='';job.progress=0
    job.save()
    Event.objects.create(job=job,kind='metadata_requested',message='Explicit metadata update of manager-installed same-byte locations',data={'actor':actor,'targets':targets})
    return job

def finish(job,state,step,**extra):
    with transaction.atomic():
        row=queue.owned(job);row.step=step;row.progress=100;row.result={**row.result,**extra}
        queue.finish_locked(row,state,extra.get('metadata_error',''))

def validate_target(spec,asset,track,config,*,hash_file=True):
    from .discovery import observation_matches
    loc=managed(config).select_related('asset').get(pk=spec['id'])
    if (str(loc.track_id)!=str(track.pk) or loc.asset_id!=asset.pk or loc.generation!=spec['generation']
        or loc.signature!=spec['signature'] or loc.root!=spec['root'] or loc.role!=spec['role'] or loc.relative_path!=spec['relative']):
        raise ValueError('Selected permanent observation changed; reconcile and request again')
    from .naming import require_discoverable
    require_discoverable(loc.relative_path,config)
    path=checked_path(loc,config)
    if (not observation_matches(path.lstat(),loc.signature,loc.portable_signature)
            or hash_file and retention.digest(path)!=asset.sha256):
        raise ValueError('Permanent file changed; reconcile before editing')
    return loc,path


def review_unchanged(job,track,specs,candidates,*,witness=None):
    """Prove unmodified copies against the current output plan outside transactions."""
    from mutagen import MutagenError
    from .configuration import effective
    from .discovery import observation_matches
    if not specs:
        return ''
    config=effective()
    current=Track.objects.select_related('edition__album_artist','recording__artist').get(pk=track.pk)
    original=AudioAsset.objects.get(pk=job.result['asset_id'])
    mode=config['LOCAL_AUDIO_ANALYSIS']
    albums={}
    for spec in specs:
        role=spec['role']
        previous=job.result.get('metadata_role_results',{}).get(role,{})
        try:
            if current.edition_id!=track.edition_id or previous.get('status')!='already_canonical':
                return role
            loc,path=validate_target(spec,original,current,config)
            policy=metadata_policy.for_output(role)
            if role not in albums and metadata_policy.includes(policy,'analysis'):
                entry=measurements.permanent_album_entry(current.edition,role,config,'none',read_only=True)
                albums[role]=entry.get('values',{})
            measured=measurements.for_asset(original,path,mode)
            plan=output_metadata.plan(current,original,portable_tags.read(path),role,policy=policy,
                path=path,candidates=candidates,analysis_mode=mode,measured=measured,album=albums.get(role))
            if (plan['report'].get('ancillary',{}).get('blocked')
                    or previous.get('signature')!=plan['signature'] or not output_metadata.matches(path,plan)
                    or not observation_matches(path.lstat(),loc.signature,loc.portable_signature)):
                return role
            if witness is not None:
                witness[spec['id']]=(mode,policy,path.lstat())
        except (Location.DoesNotExist,OSError,ValueError,KeyError,TypeError,RuntimeError,MutagenError):
            return role
    return ''


def changed_copy(job,role):
    return finish(job,'blocked','metadata_catalog_changed',metadata_error=(
        f'The unchanged {role} copy or its desired metadata could not be verified. '
        'Check the managed file and request a fresh correction.'))


def completed_target(job, op, original, output, track, config, *, observations=None):
    """Rebind a finished replacement to the exact selected location and move."""
    from .discovery import observation_matches, portable_signature
    d = op.details
    specs = [item for item in job.result['targets'] if item['id'] == d.get('old_location')]
    if len(specs) != 1:
        raise ValueError('Completed replacement has no unique reviewed target')
    spec = specs[0]
    dest, old, stage, archive = upgrades.intent_paths(op, config)
    upgrades.require_completed_moves(op, dest, old, stage, archive)
    if (op.state != 'done' or op.job_id != job.pk or d.get('metadata_only') is not True
            or d.get('metadata_request') != job.result['request_id']
            or d.get('old_asset') != str(original.pk) or d.get('old_sha') != original.sha256
            or d.get('old_generation') != spec['generation'] or d.get('placement') != retention.placement(track)
            or d.get('track') != str(track.pk) or job.edition_id != track.edition_id
            or d.get('asset') != str(output.pk) or op.expected_sha256 != output.sha256
            or any(d.get(k) != spec[k] for k in ('role', 'root', 'relative'))):
        raise ValueError('Completed metadata move differs from the selected target. Inspect before continuing.')
    loc = managed(config).filter(pk=spec['id'], path_key=op.resource_key,
        track=track, asset=output, generation=spec['generation'] + 1,
        role=spec['role'], root=spec['root'], relative_path=spec['relative']).first()
    if not loc or checked_path(loc, config) != dest:
        raise ValueError('Completed metadata target is missing or no longer managed')
    with retention.open_directory(dest.parent) as parent:
        info = upgrades._verified_file(parent, dest.name, output.sha256)
        if (not os.path.samestat(os.fstat(parent), dest.parent.lstat())
                or not observation_matches(info, loc.signature, loc.portable_signature)
                or portable_signature(info) != upgrades.arrival_signature(op,'install')):
            raise ValueError('Completed metadata installation changed. No further replacements authorized.')
    if observations is not None:
        observations[loc.pk] = (loc, dest, info)
    return loc


def verify_targets(job, track, original, ops, sources, untouched, witness):
    """Verify every sibling outside transactions, then recheck the first after the last digest."""
    from .configuration import effective
    from .discovery import signature
    from .naming import require_discoverable
    config = effective()
    if not config['MEDIA_WRITE_ENABLED']:
        raise ValueError('Media writes disabled during metadata maintenance.')
    observations = {}
    for op in ops:
        role = op.details['role']
        require_discoverable(op.details['relative'], config)
        completed_target(job, op, original, sources[role][0], track, config, observations=observations)
    for spec in untouched:
        loc, path = validate_target(spec, original, track, config, hash_file=False)
        mode, policy, info = witness[spec['id']]
        if mode != config['LOCAL_AUDIO_ANALYSIS'] or policy != metadata_policy.for_output(loc.role):
            raise ValueError('Metadata policy changed during maintenance.')
        observations[loc.pk] = (loc, path, info)
    if len(observations) != len(job.result['targets']) or len(observations) != len(ops) + len(untouched):
        raise ValueError('Reviewed target list changed.')
    for loc, path, info in observations.values():
        current = checked_path(loc, config).lstat()
        if signature(info) != signature(current) or info.st_ctime_ns != current.st_ctime_ns:
            raise ValueError('Permanent file changed during maintenance.')
    return observations


def confirm_targets(row, job, track, original, ops, observations):
    """Short, locked catalog check. No hashing or media work while holding row locks."""
    if (row.edition_id != track.edition_id
            or any(row.result.get(k) != job.result.get(k) for k in ('request_id','targets','asset_id','track_id'))
            or retention.placement(Track.objects.select_for_update().get(pk=track.pk)) != retention.placement(track)):
        raise ValueError('Metadata request or placement changed.')
    moves = FileOperation.objects.select_for_update().filter(
        job=row, details__metadata_request=row.result['request_id']).order_by('pk')
    expected = {op.pk: op for op in ops}
    for current in moves:
        op = expected.pop(current.pk, None)
        if (op is None or current.state != 'done' or current.details != op.details
                or current.resource_key != op.resource_key or current.expected_sha256 != op.expected_sha256
                or current.destination != op.destination or current.source != op.source):
            raise ValueError('Completed metadata receipt changed.')
    rows = Location.objects.select_for_update().filter(pk__in=observations).order_by('pk')
    current = {loc.pk: loc for loc in rows}
    if expected or current.keys() != observations.keys():
        raise ValueError('Metadata receipt or target missing.')
    for key, (loc, _, _) in observations.items():
        now = current[key]
        if (not now.present or not now.managed or now.track_id != track.pk
                or any(getattr(now, k) != getattr(loc, k) for k in (
                    'asset_id','generation','root','relative_path','role','path_key','signature','portable_signature'))):
            raise ValueError('Metadata target changed.')
    assets = {original.pk: original.sha256}
    assets.update({uuid.UUID(op.details['asset']): op.expected_sha256 for op in ops})
    if dict(AudioAsset.objects.select_for_update().filter(pk__in=assets).order_by('pk').values_list('pk','sha256')) != assets:
        raise ValueError('Metadata asset changed.')
    # Row locks may have waited after the full media proofs.
    from .discovery import signature
    for _, path, info in observations.values():
        with retention.open_directory(path.parent) as parent:
            final = retention.entry_info(parent,path.name)
            if not final or signature(final)!=signature(info) or final.st_ctime_ns!=info.st_ctime_ns:
                raise ValueError('Metadata target changed during final admission.')


@worker_runtime.decorate('Update managed metadata')
def process(job,config):
    if not config['MEDIA_WRITE_ENABLED']:
        return finish(job,'blocked','metadata_writes_disabled')
    original=AudioAsset.objects.get(pk=job.result['asset_id'])
    track=Track.objects.select_related('edition__album_artist','recording__artist').get(pk=job.result['track_id'])
    with retention.resource_lock('native-edition:'+str(track.edition_id)),retention.resource_lock('native-track:'+str(track.pk)):
        track.refresh_from_db()
        ops=list(FileOperation.objects.filter(job=job,details__metadata_request=job.result['request_id']).order_by('created_at','pk'))
        if any(op.state in ('cancelled','conflict') for op in ops):
            return finish(job,'blocked','metadata_operation_cancelled',metadata_error='A replacement was cancelled or conflicts; inspect System. No further paths changed.')
        if FileOperation.objects.filter(details__track=str(track.pk),state__in=['pending','conflict']).exclude(job=job).exists():
            return finish(job,'blocked','metadata_other_operation',metadata_error='Another job owns a pending operation for this track')
        cover_candidates=None;cover_status=''
        if not ops:
            original=AudioAsset.objects.get(pk=original.pk)
            screening=metadata.screening_revision(original)
            targets=[validate_target(spec,original,track,config) for spec in job.result['targets']]
            if not targets:return finish(job,'blocked','metadata_no_targets')
            policies={loc.role:metadata_policy.for_output(loc.role) for loc,path in targets}
            rules=[p['artwork']['front'] for p in policies.values()]
            cover_candidates,cover_status=artwork.candidates(track.edition,config,
                targets=any(metadata_policy.artwork_target(r) and (r['size_kb'] or r['dimensions']) for r in rules))
            evidence={role:measurements.permanent_album_entry(track.edition,role,config,config['LOCAL_AUDIO_ANALYSIS'])
                    for role,policy in policies.items() if metadata_policy.includes(policy,'analysis')}
            albums={role:entry.get('values',{}) for role,entry in evidence.items()}
            prepared={}
            for loc,path in targets:
                if loc.role not in prepared:
                    prepared[loc.role]=metadata.prepare(job,config,original,track,path,loc.role,cover_candidates,
                                                        albums.get(loc.role),screening=screening)
            changed=[]
            for loc,path in targets:
                output,source=prepared[loc.role]
                if output.pk==original.pk:
                    if metadata.role_status(job,loc.role)=='already_canonical':continue
                    return finish(job,'blocked','metadata_original_preserved',metadata_error=(
                        job.result.get('metadata_role_results',{}).get(loc.role,{}).get('error')
                        or 'No safe metadata update. All original target bytes preserved.'))
                # Verify the prepared snapshot against current canonical facts
                # and the same original input before reserving any paths.
                from .models import MetadataCopy
                policy=metadata_policy.for_output(loc.role)
                measured=measurements.for_asset(original,path,config['LOCAL_AUDIO_ANALYSIS'])
                plan=output_metadata.plan(track,original,portable_tags.read(path),loc.role,policy=policy,path=path,
                    candidates=cover_candidates,analysis_mode=config['LOCAL_AUDIO_ANALYSIS'],measured=measured,album=albums.get(loc.role))
                if not output_metadata.matches(source,plan):
                    return finish(job,'blocked','metadata_catalog_changed',
                        metadata_error='Staged tags or artwork no longer match current policy. Preserve the stage and request a fresh correction.')
                if 'metadata_copies' in job.result:
                    tag_signature=plan['signature']
                else:
                    # A legacy proof must also satisfy current content policy.
                    import hashlib,json
                    desired=metadata.canonical(track,original)
                    tag_signature=hashlib.sha256(json.dumps(desired,sort_keys=True).encode()).hexdigest()
                if not MetadataCopy.objects.filter(source=original,output=output,track=track,tag_signature=tag_signature).exists():
                    return finish(job,'blocked','metadata_catalog_changed',metadata_error='Catalog or output policy changed after staging; preserve stage and request a fresh correction')
                changed.append((loc,source,output))
            if changed:
                replacing={str(loc.pk) for loc,_,_ in changed}
                untouched=[spec for spec in job.result['targets'] if spec['id'] not in replacing]
                stale=review_unchanged(job,track,untouched,cover_candidates)
                if stale:return changed_copy(job,stale)
            for role in {loc.role for loc,_,_ in changed}:
                if evidence.get(role) and measurements.permanent_album_entry(
                        track.edition,role,config,'none',read_only=True)!=evidence[role]:
                    return finish(job,'blocked','metadata_catalog_changed',
                        metadata_error='Album membership or audio changed during preparation. Request a fresh correction.')
            # Reauthorize all changed copies before reserving even the first
            # destination. Existing immutable operations resume below.
            outputs={loc.role:output for loc,_,output in changed}
            with retention.screening_guard(original.sha256,*(output.sha256 for output in outputs.values())), transaction.atomic():
                queue.owned(job)
                try:
                    current={role:metadata.current_output(job,role,original,output,screening,lock=True)
                             for role,output in outputs.items()}
                except metadata.ScreeningChanged as exc:
                    return finish(job,'blocked','metadata_catalog_changed',metadata_error=str(exc))
                for loc,source,_ in changed:
                    output=current[loc.role]
                    locked=Location.objects.select_for_update().get(pk=loc.pk)
                    if locked.generation!=loc.generation or locked.asset_id!=original.pk or not locked.managed:
                        raise ValueError('Selected observation changed during preparation')
                    op=upgrades.plan(job,locked,source,output,loc.role,loc.relative_path,config,track,metadata_only=True)
                    if evidence.get(loc.role):
                        op.details={**op.details,'album_measurements':evidence[loc.role]}
                        op.save(update_fields=['details','updated_at'])
                    ops.append(op)
        # Recover exactly the role-specific output digest in each operation.
        # Every changed path was reserved before the first replacement.
        completed=[]
        sources={}
        # Never move a pending sibling before checking every completed receipt.
        for op in sorted(ops, key=lambda item: item.state != 'done'):
            role=op.details['role']
            if role not in sources:
                sources[role]=metadata.resolve(job,config,role)
            output,source=sources[role]
            if output.sha256!=op.expected_sha256 or str(output.pk)!=op.details['asset']:
                raise ValueError('Role metadata stage does not match recorded replacement')
            if op.state=='done':
                loc=completed_target(job, op, original, output, track, config)
            else:
                entry=op.details.get('album_measurements')
                if entry:
                    # An archived original is already in flight. Its immutable
                    # replacement must be recoverable even with a missing path.
                    _,_,_,archive=upgrades.intent_paths(op,config)
                    if not os.path.lexists(archive) and measurements.permanent_album_entry(
                            track.edition,role,config,'none',read_only=True)!=entry:
                        return finish(job,'blocked','metadata_catalog_changed',
                            metadata_error='Album measurements no longer match. Inspect the pending replacement before requesting a fresh correction.')
                loc=upgrades.execute(job,op,config,source_override=source)
            completed.append(str(loc.pk))
            sources[role]=(output,checked_path(loc,config))
            queue.checkpoint(job,'metadata_installing',85+round(14*len(completed)/len(ops)),{**job.result,'updated_locations':completed})
        # Resume recorded replacements exactly as journaled before checking
        # siblings that did not need a replacement. No new intent on drift.
        replaced={op.details['old_location'] for op in ops}
        untouched=[spec for spec in job.result['targets'] if spec['id'] not in replaced]
        if untouched and cover_candidates is None:
            rules=[metadata_policy.for_output(role)['artwork']['front']
                   for role in {spec['role'] for spec in job.result['targets']}]
            cover_candidates,cover_status=artwork.candidates(track.edition,config,
                targets=any(metadata_policy.artwork_target(r) and (r['size_kb'] or r['dimensions']) for r in rules))
        witness={}
        stale=review_unchanged(job,track,untouched,cover_candidates,witness=witness)
        if stale:return changed_copy(job,stale)
        folder=None
        if any(spec['role']=='jellyfin' for spec in job.result['targets']):
            folder=artwork.folder_outcome(track.edition,config,cover_candidates,cover_status)
        # Stage removal can itself take time and change a linked file's ctime.
        # Re-prove the complete selection after it before marking the job successful.
        for final in ((False, True) if ops else (True,)):
            try:
                observations = verify_targets(job, track, original, ops, sources, untouched, witness)
                with transaction.atomic():
                    row = queue.owned(job)
                    confirm_targets(row, job, track, original, ops, observations)
                    if final:
                        if not ops:
                            return finish(job,'succeeded','metadata_already_correct',artwork=folder)
                        return finish(job,'succeeded','metadata_updated',updated_locations=completed,artwork=folder)
            except (ObjectDoesNotExist, OSError, KeyError, TypeError, ValueError):
                return finish(job, 'blocked', 'metadata_catalog_changed', metadata_error=(
                    'A selected file, placement or installation record changed. Inspect every target before retrying.'))
            metadata.release_stage(job,config)


def schedule_album_requests(config):
    """One bounded expansion per maintenance tick. Restart resumes cursor.
    Children are ordinary independent jobs; the request tracks expansion,
    not successful completion of the files.
    """
    request=MaintenanceEvent.objects.filter(kind='album_metadata_request',state__in=['queued','running']).order_by('pk').first()
    if not request:return
    d=request.details
    if not config['MEDIA_WRITE_ENABLED']:
        request.state='failed';request.details={**d,'error':'Media writes disabled'};request.save();return
    if MaintenanceEvent.objects.filter(kind='restore',state__in=['queued','running']).exists():return
    # A deterministic anchor per group, ordered by track and asset UUID.
    rows=managed(config).filter(track__edition_id=d['edition'],updated_at__lte=request.created_at)
    cursor=d.get('cursor')
    if cursor:
        rows=rows.filter(Q(track_id__gt=cursor[0])|Q(track_id=cursor[0],asset_id__gt=cursor[1]))
    groups=list(rows.values('track_id','asset_id').order_by('track_id','asset_id').distinct()[:50])
    if not groups:
        with transaction.atomic():
            Control.objects.select_for_update().get(pk=1)
            row=MaintenanceEvent.objects.select_for_update().get(pk=request.pk)
            if row.state in ('queued','running'):
                row.state='succeeded';row.details={**row.details,'phase':'queue expansion complete'};row.save()
        return
    for group in groups:
        with transaction.atomic():
            Control.objects.select_for_update().get(pk=1)
            if MaintenanceEvent.objects.filter(kind='restore',state__in=['queued','running']).exists():return
            request=MaintenanceEvent.objects.select_for_update().get(pk=request.pk)
            if request.state not in ('queued','running'):return
            d=request.details
            anchor=managed(config).filter(**group,updated_at__lte=request.created_at).order_by('pk').first()
            try:
                if not anchor:raise ValueError('Group no longer available')
                job=enqueue(anchor.pk,config,d['actor'],planned=(group['track_id'],anchor.track.edition_id,group['asset_id'],anchor.generation))
                if job.state in ('queued','running'):
                    d['queued']+=1
                else:
                    d['skipped']+=1
                Event.objects.create(job=job,kind='album_metadata_member',message='Album metadata request group',data={'request':request.pk,'state_at_submission':job.state})
            except (ValueError,Location.DoesNotExist) as exc:
                d['skipped']+=1
                Event.objects.create(kind='album_metadata_skipped',message=str(exc),data={'request':request.pk,'track':str(group['track_id']),'asset':str(group['asset_id'])})
            d['cursor']=[str(group['track_id']),str(group['asset_id'])]
            request.state='running';request.details=d;request.save(update_fields=['state','details','updated_at'])
