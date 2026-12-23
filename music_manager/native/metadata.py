"""Tag-only staging for newly retained files. Never write into a source inode."""
import hashlib
import json
import os
import shutil
import subprocess
import uuid
from pathlib import Path
from django.db import transaction,connections
from django.db.models import Q
from django.db.models import Max
from mutagen import MutagenError
from . import embedded_art, retention, queue, tag_adapter, space, pcm, portable_tags, output_metadata, measurements, metadata_policy
from .models import AudioAsset, MetadataCopy, Track, Location, Evidence, Event, MaintenanceEvent
from .discovery import checked_path

def equivalent_ids(reference_id,track_id,candidate_ids):
    """Only direct verified copies or outputs of one original on this placement."""
    links=MetadataCopy.objects.filter(track_id=track_id)
    parents=links.filter(output_id=reference_id).values('source_id')
    related=links.filter(
        Q(source_id__in=candidate_ids,output_id=reference_id) |
        (Q(output_id__in=candidate_ids) & (Q(source_id=reference_id) | Q(source_id__in=parents)))
    ).values_list('source_id','output_id')
    return {reference_id} | {source if output==reference_id else output for source,output in related}


def equivalent(a,b,track_id):
    # Same decoded PCM alone does not authorize a release placement.
    return a.pk==b.pk or b.pk in equivalent_ids(a.pk,track_id,[b.pk])


def successors(asset_id,track_id):
    return MetadataCopy.objects.filter(source_id=asset_id,track_id=track_id).values_list('output_id',flat=True)

def canonical(track,asset,totals=None):
    from .publication import tags
    from .upgrades import lossless_marker
    if track.edition.local_state == 'draft':
        totals = (None, None)
    if totals is None:
        discs=Track.objects.filter(edition_id=track.edition_id).aggregate(discs=Max('disc'))['discs']
        count=Track.objects.filter(edition_id=track.edition_id,disc=track.disc).count()
        totals=(discs,count)
    result=tags(track,None,totals=totals)
    result['lossless_check']=lossless_marker(asset)
    return {k:str(v) if v is not None else '' for k,v in result.items()}

def proof(path):
    """Full decoded sample hash and compressed audio packet hash, no resampling.
    Double precision preserves integer samples and the decoder's float samples.
    Stream-copy hash detects changed compressed packets even if decoded output
    happens to match. Both signatures must match the source.
    """
    args=['ffprobe','-v','error',*pcm.LOCAL_INPUT,'-show_streams','-of','json',str(path)]
    streams=json.loads(subprocess.run(args,capture_output=True,text=True,check=True,timeout=60).stdout)['streams']
    audio=[s for s in streams if s['codec_type']=='audio']
    if len(audio)!=1 or any(s['codec_type']=='video' and not s.get('disposition',{}).get('attached_pic') for s in streams):
        raise ValueError('Expected one audio stream and no video except embedded cover')
    stream=audio[0]
    parameters={k:stream.get(k) for k in ('codec_name','sample_rate','channels','channel_layout','bits_per_sample','bits_per_raw_sample','sample_fmt')}
    def digest(codec):
        result=subprocess.run(['ffmpeg','-nostdin','-v','error','-xerror',*pcm.LOCAL_INPUT,'-i',str(path),
            '-map','0:a:0','-vn','-sn','-dn','-c:a',codec,'-f','hash','-hash','sha256','-'],capture_output=True,text=True,check=True,timeout=600).stdout.strip()
        if not result.startswith('SHA256=') or len(result)!=71 or result[7:]==hashlib.sha256(b'').hexdigest():
            raise ValueError('Invalid audio stream hash')
        return result[7:]
    return {'parameters':parameters,'decoded_sha256':digest('pcm_f64le'),'packet_sha256':digest('copy')}

def stage_path(config,record, *, create=False):
    role=record['role']
    if role not in ('pre-share','jellyfin'):
        raise ValueError('Invalid metadata staging role')
    root=retention.role_root(config,role)
    if str(root)!=record['root']:
        raise ValueError('Metadata staging root changed')
    name=record['relative']
    if Path(name).name!=name or not name.startswith('.mm-metadata-'+record['job']+'-'):
        raise ValueError('Invalid metadata staging path')
    if record.get('workspace'):
        return retention.workspace_file(config,record['workspace'],name,create=create)
    # Historical journals keep their original role-root staging paths.
    path=retention.safe_path(root,name)
    if path.parent!=root:raise ValueError('Invalid historical metadata staging path')
    return path

def record_for(job,role=None):
    # Legacy single-copy jobs keep their original recorded intent. New jobs
    # have independent role snapshots; never substitute another role's bytes.
    if 'metadata_copies' in job.result:
        if role is None:
            raise ValueError('A role is required for policy-specific metadata recovery')
        return job.result['metadata_copies'].get(role)
    return job.result.get('metadata_copy')


def resolve(job,config,role=None):
    """Resolve the already verified normalized source without depending on raw."""
    record=record_for(job,role)
    if not record:
        raise ValueError('No verified metadata stage for this role')
    asset=AudioAsset.objects.get(pk=record['asset'])
    if not MetadataCopy.objects.filter(source_id=record.get('source_asset',job.result['asset_id']),output=asset,track_id=job.result['track_id']).exists():
        raise ValueError('Metadata source lineage missing')
    for loc in Location.objects.filter(track_id=job.result['track_id'],asset=asset,role__in=['pre-share','jellyfin'],present=True).iterator():
        try:
            path=checked_path(loc,config)
            if retention.digest(path)==asset.sha256:
                return asset,path
        except (ValueError,OSError):
            continue
    path=stage_path(config,record)
    if path.is_file() and not path.is_symlink() and retention.digest(path)==asset.sha256:
        return asset,path
    # Pending installs can already have reached the final path.
    from .models import FileOperation
    for op in FileOperation.objects.filter(job=job,expected_sha256=asset.sha256,state__in=['pending','done']):
        try:
            root=retention.role_root(config,op.details['role'])
            dest=retention.safe_path(root,str(Path(op.destination).relative_to(root)))
            if dest.is_file() and not dest.is_symlink() and retention.digest(dest)==asset.sha256:
                return asset,dest
            if op.details.get('kind')=='track_upgrade':
                from .upgrades import intent_paths
                stage=intent_paths(op,config)[2]
                if stage.is_file() and not stage.is_symlink() and retention.digest(stage)==asset.sha256:
                    return asset,stage
        except (OSError,ValueError,KeyError):
            continue
    raise ValueError('Verified normalized audio is missing; retain recorded intent for recovery')

def role_status(job,role):
    return job.result.get('metadata_role_results',{}).get(role,{}).get('status',job.result.get('metadata_status',''))


def note(job,role,status,report=None,signature=None,error=None,record=None):
    result=dict(job.result)
    entries=dict(result.get('metadata_role_results',{}))
    entry={'status':status}
    if report is not None:entry['report']=report
    if signature is not None:entry['signature']=signature
    if error:entry['error']=error
    entries[role]=entry
    result['metadata_role_results']=entries
    result['metadata_status']=status
    errors=[v['error'] for v in entries.values() if v.get('error')]
    if errors:result['metadata_error']='; '.join(dict.fromkeys(errors))
    else:result.pop('metadata_error',None)
    if record:
        copies=dict(result.get('metadata_copies',{}))
        copies[role]=record
        result['metadata_copies']=copies
        # Compatibility for existing queue/recovery history queries. Actual
        # role resolution uses metadata_copies, not this last-copy pointer.
        result['metadata_copy']=record
    queue.checkpoint(job,'retaining',85,result)


class AudioProofMismatch(ValueError):
    """Only fixed comparisons, never the source path or media/tag payload."""


def prepare(job,config,asset,track,source,role,candidates=(),album=None):
    if record_for(job,role):
        return resolve(job,config,role)
    # Once file operations exist, their expected hashes are immutable; resume
    # the existing intent rather than generate different tagged bytes.
    from .models import FileOperation
    existing=FileOperation.objects.filter(job=job,state__in=['pending','done'],details__role=role)
    if job.kind=='metadata_update':existing=existing.filter(details__metadata_request=job.result['request_id'])
    if existing.exists():
        # A no-op source may have been installed before restart. Any changed
        # expected digest without a verified stage is a recovery conflict.
        if existing.exclude(expected_sha256=asset.sha256).exists():
            raise ValueError('Missing role-specific verified metadata intent')
        if source is None:
            raise ValueError('Original bytes missing for recorded operation')
        return asset,source
    try:
        if source is None:raise ValueError('Original source unavailable for this role')
        if retention.digest(source)!=asset.sha256:raise ValueError('Source bytes changed')
        inv=portable_tags.read(source)
        policy=metadata_policy.for_output(role)
        measured=measurements.for_asset(asset,source,config['LOCAL_AUDIO_ANALYSIS'])
        plan=output_metadata.plan(track,asset,inv,role,policy=policy,path=source,candidates=candidates,
                                  analysis_mode=config['LOCAL_AUDIO_ANALYSIS'],measured=measured,album=album)
        if plan['report'].get('ancillary',{}).get('blocked'):
            # An unsupported container layout is neither a quality verdict
            # nor an ordinary removable chunk. Do not create a doomed stage.
            layout=plan['report']['ancillary']
            message='Container metadata layout requires manual resolution; original bytes preserved'
            if 'delta_bytes' in layout:
                message+=(f". {layout['container']} header implies {layout['declared_bytes']:,} bytes, "
                          f"file contains {layout['actual_bytes']:,} bytes "
                          f"({layout['delta_bytes']:+,} {'byte' if abs(layout['delta_bytes'])==1 else 'bytes'}). "
                          f"{layout['blocked'][0]}.")
            note(job,role,'original_preserved',plan['report'],plan['signature'],error=message)
            return asset,source
        already=output_metadata.matches(source,plan)
        del inv
    except embedded_art.ArtworkPolicyError as exc:
        note(job,role,'original_preserved',error=str(exc))
        return asset,source
    except (OSError,ValueError,TypeError,RuntimeError,MutagenError):
        note(job,role,'original_preserved',error='Safe portable metadata plan unavailable; original bytes preserved')
        return asset,source
    if already:
        note(job,role,'already_canonical',plan['report'],plan['signature'])
        return asset,source
    root=retention.role_root(config,role)
    suffix=Path(source).suffix.lower()
    relative='.mm-metadata-'+str(job.pk)+'-'+uuid.uuid4().hex+suffix
    record={'job':str(job.pk),'role':role,'root':str(root),'relative':relative,'source_asset':str(asset.pk),'track':str(track.pk),
            'workspace':str(retention.workspace_root(config))}
    stage=stage_path(config,record,create=True)
    # Journal before touching disk. An interrupted/unverified copy is never used.
    journal=MaintenanceEvent.objects.create(kind='metadata_stage',state='staging',details=record)
    phase='Metadata staging storage reservation'
    try:
        with space.reserve(config,path=stage.parent,media=asset.size+sum(len(p["data"]) for p in plan["pictures"])+2*1024*1024):
            phase='Original source byte validation'
            if retention.digest(source)!=asset.sha256:
                raise AudioProofMismatch('Original source bytes changed before metadata copy')
            connections.close_all()
            phase='Original audio stream proof'
            before=proof(source)
            phase='Private metadata staging copy'
            with source.open('rb') as inp,stage.open('xb') as out:
                shutil.copyfileobj(inp,out,1024*1024)
                out.flush();os.fsync(out.fileno())
            phase='Staged artwork and text write'
            output_metadata.write(stage,plan)
        phase='Staged tag inventory read-back'
        written_tags=portable_tags.read(stage).values
        phase='Staged audio stream proof'
        after=proof(stage)
        phase='Audio preservation comparison'
        differences=[]
        if before['parameters']!=after['parameters']:differences.append('audio stream parameters')
        if before['decoded_sha256']!=after['decoded_sha256']:differences.append('decoded audio samples')
        if before['packet_sha256']!=after['packet_sha256']:differences.append('audio packet bytes')
        if before!=after and not differences:differences.append('other audio proof evidence')
        if retention.digest(source)!=asset.sha256:differences.append('original source bytes')
        if differences:
            raise AudioProofMismatch('Changed after staged metadata edit: '+', '.join(differences))
        phase='Verified stage flush and digest'
        with stage.open('rb') as stream:
            os.fsync(stream.fileno())
        fd=os.open(stage.parent,os.O_RDONLY|os.O_DIRECTORY)
        try:os.fsync(fd)
        finally:os.close(fd)
        sha=retention.digest(stage)
        if sha==asset.sha256:
            note(job,role,'already_canonical',plan['report'],plan['signature'])
            stage.unlink()
            journal.state='cleaned';journal.save(update_fields=['state','updated_at'])
            return asset,source
        signature=plan['signature']
        proof_data={'method':'decoded_f64le_and_audio_packet_sha256','audio':before,
                    'portable_metadata_signature':signature,'metadata_report':plan['report']}
        phase='Verified metadata lineage recording'
        with transaction.atomic():
            queue.owned(job)
            output,created=AudioAsset.objects.get_or_create(sha256=sha,defaults={'size':stage.stat().st_size,'technical':{**asset.technical,'size':stage.stat().st_size},
                'quality':asset.quality,'pcm_sha256':asset.pcm_sha256})
            # Never overwrite existing evidence or grant derivative bytes a
            # source classification from a conflicting historical record.
            from .upgrades import lossless_marker,eligible_lossless
            if (output.quality.get('publication_derivative')
                    or eligible_lossless(output)!=eligible_lossless(asset)
                    or lossless_marker(output)!=lossless_marker(asset)):
                raise ValueError('Existing output asset has conflicting quality evidence')
            # Maintain a direct root lineage alongside the immediate edge so
            # repeated tag corrections remain equivalent to the original raw.
            ancestor=MetadataCopy.objects.filter(output=asset,track=track,proof__audio=before).order_by('created_at','pk').first()
            origin_id=ancestor.proof.get('origin_asset',str(ancestor.source_id)) if ancestor else str(asset.pk)
            proof_data['origin_asset']=origin_id
            MetadataCopy.objects.get_or_create(source=asset,output=output,track=track,tag_signature=signature,defaults={'proof':proof_data})
            if origin_id not in (str(asset.pk),str(output.pk)):
                MetadataCopy.objects.get_or_create(source_id=origin_id,output=output,track=track,tag_signature=signature,defaults={'proof':proof_data})
            record={**record,'asset':str(output.pk),'sha256':sha,'journal':journal.pk,
                    'observed_tags':{k:v for k,v in written_tags.items() if k not in ('lyrics','syncedlyrics','lyrics_detail','timed_lyrics','musicnotes')},
                    'tag_signature':signature}
            journal.state='recorded';journal.details=record;journal.save(update_fields=['state','details','updated_at'])
            Evidence.objects.create(job=job,kind='metadata_copy',payload={'source_asset':str(asset.pk),'output_asset':str(output.pk),'track':str(track.pk),**proof_data})
            note(job,role,'verified_tag_only_copy',plan['report'],signature,record=record)
        if measured:measurements.persist(output,measured)
        return output,stage
    except (OSError,ValueError,TypeError,RuntimeError,MutagenError,subprocess.SubprocessError) as exc:
        # Do not publish or install an unsanitized fallback after strict text
        # policy failure. Preserve the source and recorded stage for recovery.
        # Only messages constructed by these internal diagnostic types may be
        # shown; external exception arguments can include paths or tag data.
        detail=str(exc) if isinstance(exc,(output_metadata.OutputWriteError,AudioProofMismatch,portable_tags.SafeMetadataError)) else phase+' failed ('+type(exc).__name__+')'
        message=detail+'; original bytes preserved'
        journal.state='abandoned';journal.details={**record,'error':message,'failure_phase':phase};journal.save(update_fields=['state','details','updated_at'])
        note(job,role,'original_preserved',plan['report'],plan['signature'],error=message)
        return asset,source

def release_stage(job,config):
    records=list(job.result.get('metadata_copies',{}).values()) if 'metadata_copies' in job.result else [job.result.get('metadata_copy')]
    for record in records:
        if record:release_record(job,config,record)


def exact_duplicate_retained(job,config,record,asset):
    """Only a completed ingestion's recorded, current same-role successor.
    This is redundant staging cleanup, not metadata-write authorization.
    """
    from .upgrades import same_lossless_pcm
    from .models import FileOperation
    if (job.kind!='raw' or job.state!='succeeded' or job.result.get('track_id')!=record.get('track')
            or job.result.get('retention_outcomes',{}).get(record['role'])!='already_retained_exact_pcm'):
        return False
    if FileOperation.objects.filter(job=job,state__in=['pending','conflict']).exists():
        return False
    rows=Location.objects.filter(pk__in=job.result.get('retained',[]),track_id=record['track'],
        role=record['role'],root=str(retention.role_root(config,record['role'])),present=True,
        asset__isnull=False).select_related('asset')
    for loc in rows:
        if same_lossless_pcm(asset,loc.asset):
            try:
                if retention.digest(checked_path(loc,config))==loc.asset.sha256:
                    return True
            except (ValueError,OSError):
                continue
    return False


def release_record(job,config,record):
    try:stage=stage_path(config,record)
    except (ValueError,OSError):return
    asset=AudioAsset.objects.get(pk=record['asset'])
    # Before completion require exact normalized bytes, so interrupted jobs
    # can still resolve their staged source on retry. After duplicate success
    # the recorded same-role exact-PCM successor may suffice; raw and all
    # permanent files remain untouched.
    verified=exact_duplicate_retained(job,config,record,asset)
    if not verified:
        for loc in Location.objects.filter(track_id=job.result['track_id'],asset=asset,role__in=['pre-share','jellyfin'],present=True).iterator():
            try:
                if retention.digest(checked_path(loc,config))==asset.sha256:
                    verified=True
                    break
            except (OSError,ValueError):
                continue
    if not verified:
        return
    try:
        if os.path.lexists(stage):
            if stage.is_symlink() or not stage.is_file() or retention.digest(stage)!=asset.sha256:
                return
            stage.unlink()
        MaintenanceEvent.objects.filter(pk=record['journal'],state='recorded').update(state='cleaned')
    except (OSError,ValueError):
        return
