"""Explicit metadata maintenance in the common queue, never adopt-time writes."""
from . import worker_runtime
import uuid
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from . import metadata,retention,queue,upgrades,portable_tags,output_metadata,artwork,metadata_policy,measurements
from .models import AudioAsset,Control,Edition,Event,FileOperation,Job,Location,Track,MaintenanceEvent
from .discovery import checked_path

def managed(config):
    return Location.objects.filter(managed=True,present=True,asset__isnull=False,track__isnull=False).filter(
        Q(role='pre-share',root=config['PRE_SHARE_DIRECTORY_PATH'])|Q(role='jellyfin',root=config['JELLYFIN_MUSIC_LIBRARY_DIRECTORY_PATH']))

@transaction.atomic
def enqueue(location,config,actor,restart=False):
    Control.objects.select_for_update().get(pk=1)
    if not config['MEDIA_WRITE_ENABLED']:
        raise ValueError('Media writes are disabled')
    if MaintenanceEvent.objects.filter(kind='restore',state__in=['queued','running']).exists():
        raise ValueError('Restore is queued or running')
    anchor=managed(config).select_for_update().get(pk=location)
    track=anchor.track
    active=Job.objects.filter(kind='metadata_update',result__track_id=str(track.pk),result__asset_id=str(anchor.asset_id),state__in=['queued','running','blocked','failed']).order_by('-created_at').first()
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
    rows=list(managed(config).filter(track=track,asset=anchor.asset).order_by('pk'))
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

def validate_target(spec,asset,track,config):
    loc=managed(config).select_related('asset').get(pk=spec['id'])
    if (str(loc.track_id)!=str(track.pk) or loc.asset_id!=asset.pk or loc.generation!=spec['generation']
        or loc.signature!=spec['signature'] or loc.root!=spec['root'] or loc.role!=spec['role'] or loc.relative_path!=spec['relative']):
        raise ValueError('Selected permanent observation changed; reconcile and request again')
    path=checked_path(loc,config)
    if retention.digest(path)!=asset.sha256:
        raise ValueError('Permanent file changed; reconcile before editing')
    return loc,path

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
            targets=[validate_target(spec,original,track,config) for spec in job.result['targets']]
            if not targets:return finish(job,'blocked','metadata_no_targets')
            policies={loc.role:metadata_policy.for_output(loc.role) for loc,path in targets}
            rules=[p['artwork']['front'] for p in policies.values()]
            cover_candidates,cover_status=artwork.candidates(track.edition,config,
                targets=any(metadata_policy.artwork_target(r) and (r['size_kb'] or r['dimensions']) for r in rules))
            albums={role:measurements.permanent_album(track.edition,role,config,config['LOCAL_AUDIO_ANALYSIS'])
                    for role,policy in policies.items() if metadata_policy.includes(policy,'analysis')}
            prepared={}
            for loc,path in targets:
                if loc.role not in prepared:
                    prepared[loc.role]=metadata.prepare(job,config,original,track,path,loc.role,cover_candidates,albums.get(loc.role))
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
                if 'metadata_copies' in job.result:
                    policy=metadata_policy.for_output(loc.role)
                    measured=measurements.for_asset(original,path,config['LOCAL_AUDIO_ANALYSIS'])
                    plan=output_metadata.plan(track,original,portable_tags.read(path),loc.role,policy=policy,path=path,
                        candidates=cover_candidates,analysis_mode=config['LOCAL_AUDIO_ANALYSIS'],measured=measured,album=albums.get(loc.role))
                    tag_signature=plan['signature']
                else:
                    # Legacy interrupted single-copy correction.
                    import hashlib,json
                    desired=metadata.canonical(track,original)
                    tag_signature=hashlib.sha256(json.dumps(desired,sort_keys=True).encode()).hexdigest()
                if not MetadataCopy.objects.filter(source=original,output=output,track=track,tag_signature=tag_signature).exists():
                    return finish(job,'blocked','metadata_catalog_changed',metadata_error='Catalog or output policy changed after staging; preserve stage and request a fresh correction')
                changed.append((loc,source,output))
            if not changed:
                folder=None
                if any(loc.role=='jellyfin' for loc,path in targets):
                    folder=artwork.folder_outcome(track.edition,config,cover_candidates,cover_status)
                return finish(job,'succeeded','metadata_already_correct',artwork=folder)
            with transaction.atomic():
                queue.owned(job)
                for loc,source,output in changed:
                    locked=Location.objects.select_for_update().get(pk=loc.pk)
                    if locked.generation!=loc.generation or locked.asset_id!=original.pk or not locked.managed:
                        raise ValueError('Selected observation changed during preparation')
                    ops.append(upgrades.plan(job,locked,source,output,loc.role,loc.relative_path,config,track,metadata_only=True))
        # Recover exactly the role-specific output digest in each operation.
        # Every changed path was reserved before the first replacement.
        completed=[]
        sources={}
        for op in ops:
            role=op.details['role']
            if role not in sources:
                sources[role]=metadata.resolve(job,config,role)
            output,source=sources[role]
            if output.sha256!=op.expected_sha256 or str(output.pk)!=op.details['asset']:
                raise ValueError('Role metadata stage does not match recorded replacement')
            if op.state=='done':
                loc=Location.objects.get(path_key=op.resource_key)
                if not loc.managed or loc.asset_id!=output.pk or retention.digest(checked_path(loc,config))!=output.sha256:
                    raise ValueError('Previously installed metadata copy changed; no further paths replaced')
            else:
                loc=upgrades.execute(job,op,config,source_override=source)
            completed.append(str(loc.pk))
            sources[role]=(output,checked_path(loc,config))
            queue.checkpoint(job,'metadata_installing',85+round(14*len(completed)/len(ops)),{**job.result,'updated_locations':completed})
        folder=None
        if any(op.details['role']=='jellyfin' for op in ops):
            folder=artwork.folder_outcome(track.edition,config,cover_candidates,cover_status)
        metadata.release_stage(job,config)
        finish(job,'succeeded','metadata_updated',updated_locations=completed,artwork=folder)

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
                job=enqueue(anchor.pk,config,d['actor'])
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
