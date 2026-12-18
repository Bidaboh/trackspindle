"""Explicit managed review-hold cleanup, never raw or unknown music."""
from django.db import transaction
from . import retention
from .discovery import checked_path
from .models import Control, Event, Location, Review, Job
from pathlib import Path

def remove_hold(location,config,actor):
    if not config['MEDIA_WRITE_ENABLED']:
        raise ValueError('Media writes are disabled')
    root=retention.role_root(config,'hold')
    if location.role!='hold' or location.root!=str(root) or not Path(location.relative_path).parts or Path(location.relative_path).parts[0]!='.review-hold' or not location.asset_id:
        raise ValueError('Not a managed review hold')
    path=retention.safe_path(root,location.relative_path)
    with retention.resource_lock('native-destination:'+str(path)):
        if Review.objects.filter(held_location=location,state__in=['pending','preparing','approved','retrying']).exists():
            raise ValueError('A review still needs this held audio')
        if not Review.objects.filter(held_location=location,state='resolved').exists():
            raise ValueError('Hold has not been resolved')
        from .models import MetadataCopy
        from django.db.models import Q
        # A resolved hold may point to an untagged asset; use only explicit
        # verified lineage and the resolved track, never a fuzzy audio match.
        from django.db.models import Exists,OuterRef
        track_ids=[v for v in Review.objects.filter(held_location=location,state='resolved').values_list('job__result__track_id',flat=True) if v]
        lineage=MetadataCopy.objects.filter(source_id=location.asset_id,track_id=OuterRef('track_id'),output_id=OuterRef('asset_id'))
        copies=Location.objects.filter(present=True,role__in=['pre-share','jellyfin']).filter(Q(asset_id=location.asset_id)|Q(track_id__in=track_ids)&Q(Exists(lineage))).select_related('asset')
        verified=False
        for copy in copies:
            try:
                candidate=checked_path(copy,config)
                if retention.digest(candidate)==copy.asset.sha256:
                    verified=True
                    break
            except (OSError,ValueError):
                pass
        if not verified:
            raise ValueError('No verified permanent copy; hold retained')
        if path.exists():
            if path.is_symlink() or not path.is_file() or retention.digest(path)!=location.asset.sha256:
                raise ValueError('Held bytes changed; not removed')
            path.unlink()
        with transaction.atomic():
            Location.objects.filter(pk=location.pk).update(present=False)
            Event.objects.create(kind='review_hold_cleanup',message='Resolved hold released; permanent copy verified',data={'location':str(location.pk),'actor':actor})

def _exact(path,sha):
    return not path.is_symlink() and path.is_file() and retention.digest(path)==sha

def _managed(root,value):
    path=Path(value)
    if not path.is_absolute() or not path.is_relative_to(root):
        raise ValueError('Recovery path outside configured role')
    return retention.safe_path(root,str(path.relative_to(root)))

def _manifest_files(path,manifest):
    expected={}
    for item in manifest:
        name=item['name']
        if Path(name).name!=name or name in ('.','..') or name in expected:
            raise ValueError('Invalid recovery manifest')
        expected[name]=item['sha256']
    if path.is_symlink() or not path.is_dir():
        raise ValueError('Recovery directory missing or unsafe')
    for file in path.iterdir():
        if file.name not in expected or not _exact(file,expected[file.name]):
            raise ValueError('Unknown or changed recovery content; nothing removed')
    return expected

def remove_archive(op,config,actor):
    """Remove only a recorded former version after proving current successor bytes.
    A retry can finish partial deletion using the same manifest. History remains."""
    from .models import AudioAsset, FileOperation, Publication, Track
    from . import upgrades, publication, metadata
    if not config['MEDIA_WRITE_ENABLED'] or op.state!='done':
        raise ValueError('Completed operation and writable media required')
    d=op.details
    if d.get('archive_cleaned'):
        return
    if d.get('kind')=='track_upgrade':
        root=retention.role_root(config,d['role'])
        _,_,_,archive=upgrades.intent_paths(op,config)
        old=AudioAsset.objects.get(pk=d['old_asset'])
        if old.sha256!=d['old_sha']:
            raise ValueError('Archive asset differs from recorded content')
        current=Location.objects.filter(track_id=d['track'],role=d['role'],root=str(root),present=True,asset__isnull=False).select_related('asset')
        valid=False
        for row in current.iterator():
            if (upgrades.better(row.asset,old) or (d.get('metadata_only') and not upgrades.authenticity_downgrade(row.asset,old) and metadata.equivalent(row.asset,old,d['track']))) and _exact(checked_path(row,config),row.asset.sha256):
                valid=True
                break
        if not valid:
            raise ValueError('No verified non-downgrading current permanent version; old audio retained')
        if archive.exists():
            if not _exact(archive,d['old_sha']):
                raise ValueError('Archived track changed; not removed')
            archive.unlink()
    elif d.get('old_manifest') and d.get('archive'):
        root=retention.role_root(config,'share')
        dest=_managed(root,op.destination)
        previous=publication.recorded_directory(root,d.get('old_directory',str(dest)),d['profile'])
        archive=_managed(root,d['archive'])
        if archive!=previous.parent/('.mm-previous-'+str(op.pk)):
            raise ValueError('Archive path differs from managed intent')
        pub=Publication.objects.get(edition_id=d['edition'],profile_id=d['profile'])
        latest=pub.details.get('manifest') or []
        current=publication.recorded_directory(root,pub.details['directory'],d['profile'])
        if not latest or not publication.check_directory(current,latest):
            raise ValueError('Current published album cannot be verified')
        before={v['track']:v['source_asset'] for v in d['old_manifest'] if v.get('track')}
        after={v['track']:v['source_asset'] for v in latest if v.get('track')}
        if not before or before.keys()!=after.keys():
            raise ValueError('Current edition differs from archived edition')
        assets=AudioAsset.objects.in_bulk(set(before.values())|set(after.values()))
        assets={str(k):v for k,v in assets.items()}
        for track,old in before.items():
            new=after[track]
            if old!=new and (upgrades.authenticity_downgrade(assets[new],assets[old])
                    or (not upgrades.better(assets[new],assets[old]) and not metadata.equivalent(assets[new],assets[old],track))):
                raise ValueError('Current publication does not establish a non-downgrading successor')
        if archive.exists():
            _manifest_files(archive,d['old_manifest'])
            for file in archive.iterdir():
                file.unlink()
            archive.rmdir()
    else:
        raise ValueError('Operation has no managed recovery archive')
    with transaction.atomic():
        row=FileOperation.objects.select_for_update().get(pk=op.pk,state='done')
        row.details={**row.details,'archive_cleaned':True}
        row.save(update_fields=['details','updated_at'])
        Event.objects.create(job=op.job,kind='archive_cleanup',message='Verified successor; managed recovery copy released',data={'operation':str(op.pk),'actor':actor})

def remove_stage(event,config,actor):
    """Only delete known completed outputs; unrecorded bytes are never guessed."""
    from .models import MaintenanceEvent,FileOperation
    if not config['MEDIA_WRITE_ENABLED'] or event.kind!='publication_stage' or event.state not in ('staging','abandoned'):
        raise ValueError('No abandoned managed staging directory')
    d=event.details
    root=retention.role_root(config,'share')
    stage=_managed(root,d['stage'])
    if not stage.name.startswith('.mm-publish-'+d['job']+'-'):
        raise ValueError('Invalid staging directory name')
    if Job.objects.filter(pk=d['job'],state='running').exists() or FileOperation.objects.filter(state='pending',details__stage=str(stage)).exists():
        raise ValueError('Staging is still needed for a running or pending operation')
    if stage.exists():
        _manifest_files(stage,d.get('manifest',[]))
        for file in stage.iterdir():
            file.unlink()
        stage.rmdir()
    event.state='cleaned';event.save(update_fields=['state','updated_at'])
    Event.objects.create(job_id=d['job'],kind='staging_cleanup',message='Managed abandoned staging released',data={'actor':actor,'maintenance':event.pk})

def remove_abandoned_original_stage(event,job,config,actor):
    """Release a failed raw-ingestion stage only if it is a redundant exact source copy.

    Older failures may predate a normalized output manifest. Never infer
    ownership or redundancy of partially rewritten bytes from a filename,
    size, analysis fingerprint or successful retry alone.
    Called under the explicit paused/drained recovery cleanup gate.
    """
    from . import metadata
    from .models import AudioAsset, FileOperation
    from django.db.models import Q
    d=event.details
    if (event.state!='abandoned' or job.state!='succeeded' or job.kind!='raw'
            or not d.get('source_asset') or not d.get('track')
            or job.result.get('asset_id')!=d['source_asset'] or job.result.get('track_id')!=d['track']):
        raise ValueError('Only an abandoned original copy from a successful ingestion can be released without a verified output manifest')
    current=metadata.record_for(job,d['role'])
    if current and current.get('relative')==d['relative'] and current.get('root')==d['root']:
        raise ValueError('Current metadata intent still references this stage')
    path=metadata.stage_path(config,d)
    if FileOperation.objects.filter(state__in=['pending','conflict']).filter(Q(source=str(path))|Q(destination=str(path))|Q(details__staged=str(path))).exists():
        raise ValueError('A pending file operation still references this stage')
    original=AudioAsset.objects.filter(pk=d['source_asset']).first()
    if original is None:
        raise ValueError('Recorded original audio asset is missing')
    if path.exists():
        if not _exact(path,original.sha256):
            raise ValueError('Abandoned stage is not byte-identical to the recorded original; leave it for manual inspection')
        # Only an independently cataloged, currently accessible original
        # with the exact recorded bytes is sufficient. Never count the
        # stage itself or substitute a different container/PCM-equivalent.
        candidates=Location.objects.filter(asset=original,present=True).filter(
            Q(pk=job.location_id)|Q(role='hold',review__job=job)|Q(role__in=['pre-share','jellyfin'],track_id=d['track'])).distinct()
        verified=False
        for candidate in candidates.iterator():
            try:
                source=checked_path(candidate,config)
                if source!=path and _exact(source,original.sha256):
                    verified=True
                    break
            except (OSError,ValueError):
                continue
        if not verified:
            raise ValueError('No separate verified original copy remains; abandoned stage retained')
        if not _exact(path,original.sha256):
            raise ValueError('Abandoned stage changed; not removed')
        path.unlink()
    event.state='cleaned';event.details={**d,'cleanup_basis':'exact_original_copy'}
    event.save(update_fields=['state','details','updated_at'])
    Event.objects.create(job=job,kind='metadata_stage_cleanup',message='Abandoned exact original copy released',data={'actor':actor,'maintenance':event.pk})


def remove_metadata_stage(event,config,actor):
    """Explicit release of redundant verified staging only; never guess bytes."""
    from . import metadata
    from .models import AudioAsset,MetadataCopy,MaintenanceEvent,FileOperation
    if not config['MEDIA_WRITE_ENABLED'] or event.kind!='metadata_stage' or event.state not in ('recorded','abandoned'):
        raise ValueError('Only recorded verified metadata stages may be released')
    d=event.details
    job=Job.objects.filter(pk=d['job']).first()
    if job is None:
        raise ValueError('Recorded metadata job is missing')
    if job.state in ('queued','running','blocked','failed','review') or FileOperation.objects.filter(job=job,state__in=['pending','conflict']).exists():
        raise ValueError('Job or operation may still need this stage')
    if not d.get('sha256') or not d.get('asset') or not d.get('track') or not d.get('source_asset'):
        return remove_abandoned_original_stage(event,job,config,actor)
    path=metadata.stage_path(config,d)
    output=AudioAsset.objects.get(pk=d['asset'],sha256=d['sha256'])
    original=AudioAsset.objects.get(pk=d['source_asset'])
    if not MetadataCopy.objects.filter(source=original,output=output,track_id=d['track']).exists():
        raise ValueError('Verified lineage missing')
    valid=metadata.exact_duplicate_retained(job,config,d,output)
    for loc in Location.objects.filter(track_id=d['track'],role__in=['pre-share','jellyfin'],present=True,asset__isnull=False).select_related('asset').iterator():
        if valid:break
        if not metadata.equivalent(loc.asset,output,d['track']):continue
        try:
            if retention.digest(checked_path(loc,config))==loc.asset.sha256:valid=True;break
        except (OSError,ValueError):continue
    if not valid:raise ValueError('No verified permanent equivalent; stage retained')
    if path.exists():
        if not _exact(path,d['sha256']):raise ValueError('Staged bytes changed; not removed')
        path.unlink()
    event.state='cleaned';event.save(update_fields=['state','updated_at'])
    Event.objects.create(job=job,kind='metadata_stage_cleanup',message='Verified redundant metadata stage released',data={'actor':actor,'maintenance':event.pk})
