"""Conservative known-track replacement; journal before any visible change."""
import os
import stat
import uuid
from pathlib import Path
from django.db import transaction
from django.utils import timezone
from . import retention, queue
from .discovery import checked_path, path_key, signature, portable_signature
from .models import AudioAsset, FileOperation, Location, Edition, Event

def eligible_lossless(asset):
    # Historical GENUINE assets already have a validated eligibility projection.
    # New INCONCLUSIVE assets must have passed a real scan and precision checks.
    q=asset.quality
    lossless=q.get('lossless',{})
    return (not q.get('publication_derivative') and lossless.get('album_eligible') is True
            and (lossless.get('verdict')=='GENUINE' and lossless.get('verified_genuine') is True
                 or lossless.get('verdict')=='INCONCLUSIVE' and lossless.get('scan_validated') is True
                 and lossless.get('screen_passed') is True and lossless.get('verified_genuine') is False))

def verified_genuine(asset):
    return (eligible_lossless(asset) and asset.quality['lossless'].get('verified_genuine') is True)

def authenticity_downgrade(new,old):
    return verified_genuine(old) and not verified_genuine(new)

def lossless_marker(asset):
    if eligible_lossless(asset):
        return 'TRUE' if verified_genuine(asset) else 'INCONCLUSIVE'
    return 'NOT_APPLICABLE' if lossy(asset) else None

def same_lossless_pcm(a,b):
    """Exact decoded samples at the same eligible effective resolution, not tag lineage.
    Call only after the exact track placement has independently been accepted.
    """
    if not a.pcm_sha256 or a.pcm_sha256!=b.pcm_sha256:
        return False
    for asset in (a,b):
        if not eligible_lossless(asset):
            return False
    x,y=a.technical,b.technical
    return all(x.get(k) and x.get(k)==y.get(k) for k in ('sample_rate','channels','effective_bit_depth'))

def lossy(asset):
    q=asset.quality
    return q.get('audio',{}).get('format_family') in ('mp3','aac','ogg','opus','wma','mpc','ac3') and q.get('quality',{}).get('rank') is not None

def positive(value):
    return type(value) is int and value>0


def matched_lossy_quality(new, old):
    """Quality parity is not audio identity or permission to clean up."""
    if not (lossy(new) and lossy(old)):
        return False
    a,b = new.technical,old.technical
    q,r = new.quality['quality'],old.quality['quality']
    return bool(a.get('codec') and a['codec']==b.get('codec')
                and q.get('estimated') is False and r.get('estimated') is False
                and q['rank']==r['rank']
                and all(positive(a.get(k)) and a[k]==b.get(k)
                        for k in ('sample_rate','channels','bitrate','duration_ms')))


def quality_summary(asset):
    technical = asset.technical
    quality = asset.quality.get('quality') or {}
    return dict(codec=str(technical.get('codec') or '')[:32],
                estimated=quality.get('estimated'), rank=quality.get('rank'),
                **{k:technical.get(k) for k in ('sample_rate','channels','bitrate','duration_ms','effective_bit_depth')})


def comparison(new,old):
    """Compare the candidate to the retained asset on an accepted placement."""
    if new.pk==old.pk:return False,'Identical file bytes'
    if same_lossless_pcm(new,old):return False,'Same decoded samples at the same resolution'
    a,b=new.technical,old.technical
    if not all(positive(t.get(k)) for t in (a,b) for k in ('channels','duration_ms','sample_rate')):
        return False,'Missing channel count, duration or sample rate'
    if a['channels']!=b['channels']:return False,'Different channel counts'
    if abs(a['duration_ms']-b['duration_ms'])>2000:return False,'Durations differ by more than two seconds'
    if authenticity_downgrade(new,old):return False,'Would replace verified genuine audio with weaker evidence'
    rate=a['sample_rate']-b['sample_rate']
    if eligible_lossless(new) and eligible_lossless(old):
        x,y=a.get('effective_bit_depth'),b.get('effective_bit_depth')
        if not positive(x) or not positive(y):return False,'Effective precision is unknown'
        if (x-y)*rate<0:return False,'One source has higher precision and the other a higher sample rate'
        if x<y or rate<0:return False,'Lower effective precision or sample rate'
        if x>y and rate>0:return True,'Higher effective precision and sample rate'
        if x>y:return True,'Higher effective precision at the same sample rate'
        if rate>0:return True,'Higher sample rate at the same effective precision'
        return False,'Equal resolution without confirmed identical samples'
    if rate<0:return False,'Lower sample rate'
    if eligible_lossless(new) and lossy(old):return True,'Eligible lossless replacement for lossy playback'
    if eligible_lossless(old) or not (lossy(new) and lossy(old)):
        return False,'No confirmed lossless or comparable playback upgrade'
    qa,qb=new.quality['quality'],old.quality['quality']
    if not a.get('codec') or a['codec']!=b.get('codec'):return False,'Different or unknown lossy codecs'
    if qa.get('estimated') or qb.get('estimated'):return False,'Estimated quality cannot establish an upgrade'
    if not all(positive(t.get('bitrate')) for t in (a,b)):return False,'Missing bitrate evidence'
    if qa['rank']<qb['rank'] and a['bitrate']>=b['bitrate']:
        return True,'Higher confirmed quality for the same lossy codec'
    return False,'No confirmed quality advantage for this codec'


def better(new,old):
    return comparison(new,old)[0]


def preference_issue(new,old,track_id):
    from .metadata import equivalent
    if authenticity_downgrade(new,old):return 'Would replace verified genuine audio with weaker evidence'
    if equivalent(new,old,track_id):return ''
    upgrade,reason=comparison(new,old)
    return '' if upgrade else reason


def same(path,sha):
    return not path.is_symlink() and path.is_file() and retention.digest(path)==sha

@transaction.atomic
def plan(job,old,source,asset,role,relative,config,track,metadata_only=False):
    queue.owned(job)
    if not old.managed or old.track_id!=track.pk or not old.present or not old.asset_id:
        raise ValueError('Previous path is not an explicitly manager-installed current track')
    if metadata_only:
        from .metadata import equivalent
        if relative!=old.relative_path or not equivalent(asset,old.asset,track.pk):
            raise ValueError('Metadata replacement requires same path and verified audio lineage')
    root=retention.role_root(config,role)
    key=path_key(role,root,relative)
    if FileOperation.objects.filter(resource_key__in=[key,old.path_key],state__in=['pending','conflict']).exists():
        raise ValueError('Destination already reserved')
    if Location.objects.filter(path_key=key,track__isnull=False).exclude(track=track).exists():
        raise ValueError('Destination belongs to another track')
    uid=uuid.uuid4()
    dest=root/relative
    work=retention.workspace_root(config,create=True)
    return FileOperation.objects.create(id=uid,job=job,resource_key=key,source=str(source),destination=str(dest),expected_sha256=asset.sha256,
        details={'kind':'track_upgrade','role':role,'root':str(root),'relative':relative,'track':str(track.pk),
                 'asset':str(asset.pk),'old_location':str(old.pk),'old_asset':str(old.asset_id),'old_sha':old.asset.sha256,
                 'old_relative':old.relative_path,'metadata_only':metadata_only,'metadata_request':job.result.get('request_id') if metadata_only else None,'old_generation':old.generation,
                 'workspace':str(work),'staged':str(work/('.mm-upgrade-'+str(uid)+'-new')),
                 'archived':str(work/('.mm-upgrade-'+str(uid)+'-old'))})

def intent_paths(op,config, *, create=False):
    """Resolve both new private-workspace and historical sibling intents."""
    d=op.details;root=retention.role_root(config,d['role'])
    if str(root)!=d['root']:
        raise ValueError('Upgrade root changed')
    dest=retention.safe_path(root,d['relative'],create=create)
    oldpath=retention.safe_path(root,d['old_relative'])
    stage_name='.mm-upgrade-'+str(op.pk)+'-new'
    archive_name='.mm-upgrade-'+str(op.pk)+'-old'
    if d.get('workspace'):
        stage=retention.workspace_file(config,d['workspace'],stage_name,create=create)
        archive=retention.workspace_file(config,d['workspace'],archive_name)
    else:
        stage=retention.safe_path(root,str((dest.parent/stage_name).relative_to(root)))
        archive=retention.safe_path(root,str((oldpath.parent/archive_name).relative_to(root)))
    if str(dest)!=op.destination or str(stage)!=d['staged'] or str(archive)!=d['archived']:
        raise ValueError('Invalid upgrade intent')
    return dest,oldpath,stage,archive


def execute(job,op,config,source_override=None):
    from .publication import install_directory
    d=op.details;root=retention.role_root(config,d['role'])
    dest,oldpath,stage,archive=intent_paths(op,config,create=True)
    with retention.resource_lock('native-destination:'+str(dest)):
        # Validate catalog ownership before the first filesystem move.
        previous=Location.objects.get(pk=d['old_location'])
        if not previous.managed or not previous.present or str(previous.asset_id)!=d['old_asset'] or str(previous.track_id)!=d['track'] or previous.generation!=d.get('old_generation',previous.generation):
            raise ValueError('Previous catalog ownership or observation changed')
        if Location.objects.filter(path_key=op.resource_key,track__isnull=False).exclude(track_id=d['track']).exists():
            raise ValueError('Destination belongs to another track')
        if not same(dest,op.expected_sha256):
            if dest!=oldpath and os.path.lexists(dest):
                raise ValueError('Unknown upgrade destination occupied')
            if not same(stage,op.expected_sha256):
                if os.path.lexists(stage):
                    raise ValueError('Unknown upgrade staging occupied')
                source=Path(source_override) if source_override is not None else Path(op.source)
                parent=next((retention.role_root(config,r) for r in ('raw','pre-share','jellyfin') if source.is_relative_to(retention.role_root(config,r))),None)
                if parent is None or retention.safe_path(parent,str(source.relative_to(parent)))!=source or not same(source,op.expected_sha256):
                    raise ValueError('Upgrade source missing or changed')
                os.link(source,stage,follow_symlinks=False)
            if not same(archive,d['old_sha']):
                if os.path.lexists(archive) or not same(oldpath,d['old_sha']):
                    raise ValueError('Old track changed; no replacement')
                install_directory(oldpath,archive)
            elif os.path.lexists(oldpath):
                raise ValueError('Old path unexpectedly occupied')
            install_directory(stage,dest)
        if not same(dest,op.expected_sha256) or not same(archive,d['old_sha']):
            raise ValueError('Upgrade recovery bytes do not match intent')
        with transaction.atomic():
            queue.owned(job)
            previous=Location.objects.select_for_update().get(pk=d['old_location'])
            if str(previous.asset_id)!=d['old_asset'] or str(previous.track_id)!=d['track']:
                raise ValueError('Catalog ownership changed during upgrade')
            if previous.path_key!=op.resource_key:
                previous.present=False;previous.managed=False;previous.save(update_fields=['present','managed','updated_at'])
            loc,created=Location.objects.select_for_update().get_or_create(path_key=op.resource_key,defaults={
                'role':d['role'],'root':str(root),'relative_path':d['relative'],'signature':signature(dest.stat()),
                'stable_since':timezone.now(),'last_scan':uuid.uuid4()})
            if loc.track_id and str(loc.track_id)!=d['track']:
                raise ValueError('Destination owned by another track')
            loc.asset_id=d['asset'];loc.track_id=d['track'];loc.present=True;loc.managed=True
            normalized=job.result.get('metadata_copies',{}).get(d['role'],{}) if 'metadata_copies' in job.result else job.result.get('metadata_copy',{})
            if normalized.get('asset')==d['asset']:loc.observed_tags=normalized.get('observed_tags',{})
            elif job.result.get('asset_id')==d['asset']:loc.observed_tags=(job.result.get('analysis') or {}).get('tags',{})
            else:loc.observed_tags={}
            info=dest.stat()
            loc.signature=signature(info)
            loc.portable_signature=portable_signature(info)
            if not created:loc.generation+=1
            loc.save()
            op.state='done';op.save(update_fields=['state','updated_at'])
            if not d.get('metadata_only') or d['role']=='pre-share':
                Edition.objects.filter(track__pk=d['track']).update(publication_dirty=True)
            if d['role']=='pre-share':
                from .models import Track
                track=Track.objects.select_for_update().get(pk=d['track'])
                if track.provenance.get('preferred_pre_share_asset')==d['old_asset']:
                    track.provenance={**track.provenance,'preferred_pre_share_asset':d['asset']}
                    track.save(update_fields=['provenance'])
            Event.objects.create(job=job,kind='metadata_updated' if d.get('metadata_only') else 'track_upgraded',message=d['role'],data={'old_asset':d['old_asset'],'new_asset':d['asset']})
        # Keep old known bytes hidden until a separate explicit managed cleanup.
        # Never unlink an unknown file or a raw source.
        return loc

def retain_best(job,source,role,relative,asset,config,track,reasons,comparisons=None):
    pending=FileOperation.objects.filter(job=job,state='pending',details__kind='track_upgrade',details__role=role).first()
    if pending:
        if pending.expected_sha256!=asset.sha256 or pending.details.get('track')!=str(track.pk):
            raise ValueError('Pending upgrade intent does not match verified role source')
        return execute(job,pending,config,source_override=source),'upgraded'
    pending_link=FileOperation.objects.filter(job=job,state='pending',details__role=role).exclude(details__kind='track_upgrade').first()
    if pending_link:
        if pending_link.expected_sha256!=asset.sha256 or pending_link.details.get('track')!=str(track.pk):
            raise ValueError('Pending retention intent does not match verified source')
        with retention.resource_lock('native-destination:'+pending_link.destination):
            return retention.execute(job,pending_link,config,source_override=source),'retained'
    rows=list(Location.objects.filter(track=track,role=role,root=str(retention.role_root(config,role)),present=True).select_related('asset'))
    if len(rows)>1:
        from .metadata import equivalent
        if all(v.asset_id and equivalent(v.asset,asset,track.pk) for v in rows):
            for row in rows:
                if (not eligible_lossless(asset) or eligible_lossless(row.asset)) and same(checked_path(row,config),row.asset.sha256):
                    return row,'already_retained'
        return None,'competing_versions'
    if rows and not rows[0].asset_id:
        return None,'destination_conflict'
    if not rows:
        return retention.retain(job,source,role,relative,asset,config,track),'retained'
    old=rows[0]
    oldpath=checked_path(old,config)
    if not same(oldpath,old.asset.sha256):
        raise ValueError('Existing catalog file changed')
    from .metadata import equivalent
    if old.asset_id==asset.pk or equivalent(old.asset,asset,track.pk):
        # A previously ineligible separate tag revision cannot satisfy newly
        # eligible retention merely through lineage. Keep its bytes protected.
        if eligible_lossless(asset) and not eligible_lossless(old.asset):
            reasons[role]='The related copy lacks validated lossless eligibility. A shared source alone cannot establish quality.'
            return None,'quality_conflict'
        return old,'already_retained'
    # This already-identified placement has one current, byte-verified role
    # source. Identical decoded lossless audio is not a competing version
    # merely because a different original container/tag revision was ingested.
    # Never install it or claim a metadata lineage between independent inputs.
    if same_lossless_pcm(asset,old.asset):
        if FileOperation.objects.filter(job=job,state='conflict',details__role=role).exists():
            return None,'destination_conflict'
        return old,'already_retained_exact_pcm'
    if comparisons is not None:
        comparisons[role] = {'incoming':quality_summary(asset), 'existing':quality_summary(old.asset)}
    upgrade,reasons[role]=comparison(asset,old.asset)
    if upgrade:
        if not old.managed:
            reasons[role]='Existing file is adopted and protected against replacement'
            return None,'adopted_version_protected'
        # Layout changes are not relocation authority. Keep the previous managed
        # basename and folder for ordinary quality upgrades (actual extension may change).
        relative=str(Path(old.relative_path).with_suffix(Path(relative).suffix))
        # Only a catalog-owned old path and no unknown new target can be replaced.
        dest=retention.safe_path(retention.role_root(config,role),relative)
        if dest!=oldpath and os.path.lexists(dest):
            return None,'destination_conflict'
        prefix=dest.name.split(' - ',1)[0]+' - '
        if dest.parent.is_dir() and any(p.name.startswith(prefix) and p not in (oldpath,dest) for p in dest.parent.iterdir()):
            return None,'destination_conflict'
        return execute(job,plan(job,old,source,asset,role,relative,config,track),config,source_override=source),'upgraded'
    keep,reason=comparison(old.asset,asset)
    if keep:
        reasons[role]='Retained source kept. '+reason
        return None,'better_version_exists'
    if matched_lossy_quality(asset,old.asset):
        reasons[role]='Same confirmed lossy quality and duration. File identity is unproven. Both sources were kept.'
        return None,'equal_lossy_quality'
    if reason != reasons[role]:
        reasons[role] += '. Reverse comparison: '+reason
    return None,'quality_conflict'
