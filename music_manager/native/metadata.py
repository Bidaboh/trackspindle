"""Tag-only staging for newly retained files. Never write into a source inode."""
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import uuid
from pathlib import Path
from django.db import connections
from django.db.models import Q
from django.db.models import Max
from mutagen import MutagenError
from . import worker_runtime, embedded_art, retention, queue, tag_adapter, space, pcm, portable_tags, output_metadata, measurements, metadata_policy
from .models import AudioAsset, MetadataCopy, Track, Location, Evidence, Event, MaintenanceEvent
from .discovery import checked_path, portable_signature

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

def proof(path, *, paired=False):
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
    source=['ffmpeg','-nostdin','-v','error','-xerror',*pcm.LOCAL_INPUT,'-i',str(path)]
    def output(codec, target):
        return ['-map','0:a:0','-vn','-sn','-dn','-c:a',codec,'-f','hash','-hash','sha256',target]

    def parse(raw):
        match=re.fullmatch(rb'SHA256=([a-fA-F0-9]{64})\r?\n?',raw)
        value=match[1].decode('ascii').lower() if match else None
        if not value or value==hashlib.sha256(b'').hexdigest():
            raise ValueError('Invalid audio stream hash')
        return value

    def compute(args, **kwargs):
        return parse(subprocess.run(source+args,capture_output=True,check=True,timeout=600,**kwargs).stdout)

    decoded=output('pcm_f64le','-')
    if paired and os.name=='posix':
        # Distinct outputs keep the two hashes independent of muxer completion
        # order. Only a short digest line goes to the private temporary file.
        try:
            packet=tempfile.TemporaryFile()
        except OSError:
            packet=None
        if packet is not None:
            with packet:
                fd=packet.fileno()
                if fd>2:
                    samples=compute(decoded+output('copy',f'pipe:{fd}'),pass_fds=(fd,))
                    packet.seek(0)
                    return {'parameters':parameters,'decoded_sha256':samples,'packet_sha256':parse(packet.read(128))}
    # Fall back only before a paired run starts. A failed proof is final.
    return {'parameters':parameters,'decoded_sha256':compute(decoded),'packet_sha256':compute(output('copy','-'))}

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


def require_journal(job, record, sha):
    if (record.get('job') != str(job.pk) or record.get('sha256') != sha
            or record.get('track') != job.result.get('track_id')
            or not MaintenanceEvent.objects.filter(pk=record.get('journal'), kind='metadata_stage',
                                                    state='recorded', details=record).exists()):
        raise ValueError('No matching live metadata journal. Inspect the original stage.')


def require_stage_source(job, op, config, source, observed):
    """A verified digest alone cannot turn a substituted stage into an install source."""
    if not source.name.startswith('.mm-metadata-'):
        return
    from .cleanup import confirm_metadata
    record = record_for(job, op.details['role'])
    if (not record or stage_path(config, record) != source
            or record.get('asset') != op.details.get('asset')
            or record.get('track') != op.details.get('track')):
        raise ValueError('Metadata stage does not belong to this operation.')
    require_journal(job, record, op.expected_sha256)
    with retention.open_directory(source.parent) as parent:
        confirm_metadata(parent, source, record, observed)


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
    from .cleanup import verified_metadata
    try:
        with verified_metadata(path,record,asset.sha256) as (_, info):
            if info is not None:
                require_journal(job,record,asset.sha256)
                return asset,path
    except FileNotFoundError:
        # A missing workspace does not invalidate an independently installed copy.
        pass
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


class ScreeningChanged(AudioProofMismatch):
    """A tag-only copy must retain the screening used for this decision."""


def _proof_source_identity(path, stream, label='Original source'):
    """Bind a path-based audio proof to an open regular file."""
    def identity(info):
        return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)

    opened = os.fstat(stream.fileno())
    if (not stat.S_ISREG(opened.st_mode) or path.resolve(strict=True) != path
            or identity(path.lstat()) != identity(opened)):
        raise AudioProofMismatch(label+' changed during metadata preparation')
    return identity(opened)


def screening_revision(asset):
    """Bind screening and PCM precision independently of tags, size and cached measurements."""
    from .upgrades import lossless_marker
    keys=('format_family','codec','channels','sample_rate','declared_bit_depth','effective_bit_depth')
    basis=[asset.quality.get('publication_derivative',False),lossless_marker(asset),
           asset.quality.get('lossless'),asset.quality.get('pcm_precision'),
           {key:asset.technical.get(key) for key in keys}]
    return hashlib.sha256(json.dumps(basis,sort_keys=True,separators=(',',':')).encode()).hexdigest()


def same_screening(original,output):
    return (not original.quality.get('publication_derivative')
            and not output.quality.get('publication_derivative')
            and screening_revision(original)==screening_revision(output)
            and not (original.pcm_sha256 and output.pcm_sha256 and original.pcm_sha256!=output.pcm_sha256))


def current_output(job,role,original,output,revision,*,lock=False):
    """Caller fences both digests through admission. Existing intents resume independently."""
    rows=AudioAsset.objects.filter(pk__in=[original.pk,output.pk]).order_by('pk')
    if lock:
        rows=rows.select_for_update()
    assets={row.pk:row for row in rows}
    source=assets.get(original.pk)
    current=assets.get(output.pk)
    record=record_for(job,role) or {}
    if (not source or not current or source.sha256!=original.sha256 or current.sha256!=output.sha256
            or screening_revision(source)!=revision or record.get('screening_revision',revision)!=revision
            or not same_screening(source,current)):
        raise ScreeningChanged('Audio screening or precision changed. Review the original and staged copy before retrying.')
    return current


def validate_raw_stage(job,config,asset,track,source,role,candidates,output,path):
    """Reauthorize a recorded raw stage only before its first installation."""
    record=record_for(job,role)
    if not record or job.kind!='raw':
        return
    from .models import FileOperation
    intents=FileOperation.objects.filter(job=job,details__role=role,state__in=['pending','conflict','done'])
    if intents.filter(state__in=['pending','conflict']).exists():
        # retain_best checks the exact operation, track, asset and expected digest.
        return
    installed = Location.objects.filter(track=track,asset=output,role=role,
        root=str(retention.role_root(config,role)),present=True).values('path_key')
    if intents.filter(state='done',details__track=str(track.pk),details__asset=str(output.pk),
                      expected_sha256=output.sha256,resource_key__in=installed).exists():
        # A completed install can satisfy this role without the original.
        return
    if (record.get('job')!=str(job.pk) or record.get('role')!=role
            or record.get('track')!=str(track.pk) or record.get('source_asset')!=str(asset.pk)
            or record.get('asset')!=str(output.pk) or record.get('sha256')!=output.sha256
            or str(retention.role_root(config,role))!=record.get('root')
            or source is None or retention.digest(source)!=asset.sha256):
        raise ValueError('Unverifiable original or role snapshot')
    original=AudioAsset.objects.get(pk=asset.pk)
    current=Track.objects.select_related('edition__album_artist','recording__artist').get(pk=track.pk)
    placement={**retention.placement(current),'recording':str(current.recording_id)}
    if (current.edition_id!=track.edition_id or not same_screening(original,output)
            or record.get('placement',placement)!=placement):
        raise ValueError('Source classification or placement changed')
    mode=config['LOCAL_AUDIO_ANALYSIS']
    measured=measurements.for_asset(original,source,mode)
    plan=output_metadata.plan(current,original,portable_tags.read(source),role,path=source,
        policy=metadata_policy.for_output(role),candidates=candidates,analysis_mode=mode,measured=measured)
    if (plan['report'].get('ancillary',{}).get('blocked')
            or record.get('tag_signature')!=plan['signature']
            or not MetadataCopy.objects.filter(source=original,output=output,track=current,
                                               tag_signature=plan['signature']).exists()
            or not output_metadata.matches(path,plan) or retention.digest(path)!=output.sha256
            or retention.digest(source)!=original.sha256):
        raise ValueError('Staged metadata no longer verified')


def prepare(job,config,asset,track,source,role,candidates=(),album=None,*,screening=None,source_proofs=None,
            premeasured=None):
    if record_for(job,role):
        return resolve(job,config,role)
    # Once file operations exist, their expected hashes are immutable; resume
    # the existing intent rather than generate different tagged bytes.
    from .models import FileOperation
    existing=FileOperation.objects.filter(job=job,state__in=['pending','done'],details__role=role)
    if job.kind=='metadata_update':existing=existing.filter(details__metadata_request=job.result['request_id'])
    if job.kind == 'raw':
        # Old receipts for missing destinations cannot freeze a new install's tag plan.
        current_keys = Location.objects.filter(role=role, root=str(retention.role_root(config, role)),
            present=True, track=track, asset=asset).values('path_key')
        existing = existing.filter(Q(state='pending') | Q(resource_key__in=current_keys,
            details__track=str(track.pk), details__asset=str(asset.pk)))
    if existing.exists():
        # A no-op source may have been installed before restart. Any changed
        # expected digest without a verified stage is a recovery conflict.
        if existing.exclude(expected_sha256=asset.sha256).exists():
            raise ValueError('Missing role-specific verified metadata intent')
        if source is None:
            raise ValueError('Original bytes missing for recorded operation')
        return asset,source
    revision=screening or screening_revision(asset)
    try:
        if source is None:raise ValueError('Original source unavailable for this role')
        if retention.digest(source)!=asset.sha256:raise ValueError('Source bytes changed')
        inv=portable_tags.read(source)
        policy=metadata_policy.for_output(role)
        measured=measurements.for_asset(asset,source,config['LOCAL_AUDIO_ANALYSIS'],premeasured=premeasured)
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
            'workspace':str(retention.workspace_root(config)),'screening_revision':revision}
    if job.kind=='raw':
        record['placement']={**retention.placement(track),'recording':str(track.recording_id)}
    stage=stage_path(config,record,create=True)
    # Journal before touching disk. An interrupted/unverified copy is never used.
    with retention.claim_guard(job):
        journal=MaintenanceEvent.objects.create(kind='metadata_stage',state='staging',details=record)
    phase='Metadata staging storage reservation'
    try:
        with space.reserve(config,path=stage.parent,media=asset.size+sum(len(p["data"]) for p in plan["pictures"])+2*1024*1024):
            phase='Original source byte validation'
            with os.fdopen(os.open(source,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK),'rb') as inp:
                opened=_proof_source_identity(source,inp)
                if retention.digest(source)!=asset.sha256:
                    raise AudioProofMismatch('Original source bytes changed before metadata copy')
                connections.close_all()
                phase='Original audio stream proof'
                key=(job.pk,asset.pk,asset.sha256,revision,source,opened)
                before=source_proofs.get(key) if source_proofs is not None else None
                if before is None:
                    before=proof(source,paired=job.kind=='raw')
                if _proof_source_identity(source,inp)!=opened:
                    raise AudioProofMismatch('Original source changed during audio proof')
                phase='Private metadata staging copy'
                with retention.open_directory(stage.parent) as parent, os.fdopen(
                        os.open(stage.name, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW,
                                0o666, dir_fd=parent), 'wb') as out:
                    shutil.copyfileobj(inp,out,1024*1024)
                    out.flush();os.fsync(out.fileno())
                    created = os.fstat(out.fileno())
                    record.update(stage_parent=os.fstat(parent).st_ino, stage_signature=portable_signature(created))
                with retention.claim_guard(job):
                    journal.details = dict(record)
                    journal.save(update_fields=['details','updated_at'])
                if _proof_source_identity(source,inp)!=opened:
                    raise AudioProofMismatch('Original source changed during metadata copy')
            phase='Staged artwork and text write'
            with output_metadata.private_edit(stage, created, record['stage_parent']) as pinned:
                output_metadata.write(pinned,plan)
        phase='Staged tag inventory read-back'
        with os.fdopen(os.open(stage,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK),'rb') as stream:
            staged=_proof_source_identity(stage,stream,'Staged file')
            verified = os.fstat(stream.fileno())
            if (not os.path.samestat(created, verified) or verified.st_nlink != 1
                    or stage.parent.lstat().st_ino != record['stage_parent']):
                raise AudioProofMismatch('Private staging copy replaced during writing')
            record['stage_signature'] = portable_signature(verified)
            written_tags=portable_tags.read(stage).values
            phase='Staged audio stream proof'
            after=proof(stage,paired=job.kind=='raw')
            phase='Verified stage flush and digest'
            os.fsync(stream.fileno())
            with worker_runtime.timing('Verify file contents'):
                sha=hashlib.file_digest(stream,'sha256').hexdigest()
            size=os.fstat(stream.fileno()).st_size
            if _proof_source_identity(stage,stream,'Staged file')!=staged:
                raise AudioProofMismatch('Staged file changed during verification')
        phase='Audio preservation comparison'
        differences=[]
        if before['parameters']!=after['parameters']:differences.append('audio stream parameters')
        if before['decoded_sha256']!=after['decoded_sha256']:differences.append('decoded audio samples')
        if before['packet_sha256']!=after['packet_sha256']:differences.append('audio packet bytes')
        if before!=after and not differences:differences.append('other audio proof evidence')
        if retention.digest(source)!=asset.sha256:differences.append('original source bytes')
        if differences:
            raise AudioProofMismatch('Changed after staged metadata edit: '+', '.join(differences))
        if source_proofs is not None:
            source_proofs[key]=before
        phase='Verified stage directory flush'
        fd=os.open(stage.parent,os.O_RDONLY|os.O_DIRECTORY)
        try:os.fsync(fd)
        finally:os.close(fd)
        if sha==asset.sha256:
            note(job,role,'already_canonical',plan['report'],plan['signature'])
            from .cleanup import unlink_metadata
            unlink_metadata(stage, record, sha, lambda _: retention.require_claim(job))
            with retention.claim_guard(job):
                journal.state='cleaned';journal.save(update_fields=['state','updated_at'])
            return asset,source
        signature=plan['signature']
        proof_data={'method':'decoded_f64le_and_audio_packet_sha256','audio':before,'screening_revision':revision,
                    'portable_metadata_signature':signature,'metadata_report':plan['report']}
        phase='Verified metadata lineage recording'
        with retention.screening_guard(asset.sha256,sha), retention.claim_guard(job):
            locked={a.sha256:a for a in AudioAsset.objects.select_for_update().filter(
                sha256__in=(asset.sha256,sha)).order_by('pk')}
            original=locked.get(asset.sha256)
            if not original or original.pk!=asset.pk or screening_revision(original)!=revision:
                raise ScreeningChanged('Original screening or precision changed during metadata preparation')
            output=locked.get(sha)
            if output is None:
                output,_=AudioAsset.objects.select_for_update().get_or_create(sha256=sha,defaults={
                    'size':size,'technical':{**original.technical,'size':size},
                    'quality':original.quality,'pcm_sha256':original.pcm_sha256})
            # Never overwrite existing evidence or grant derivative bytes a
            # source classification from a conflicting historical record.
            if not same_screening(original,output):
                raise ScreeningChanged('Existing output asset has conflicting screening or precision')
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
        with retention.claim_guard(job):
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
    completed=job.state=='succeeded'
    try:
        from .cleanup import unlink_metadata
        require_journal(job, record, asset.sha256)
        unlink_metadata(stage, record, asset.sha256, lambda _: retention.require_claim(job, completed=completed))
        with retention.claim_guard(job, completed=completed):
            MaintenanceEvent.objects.filter(pk=record['journal'],state='recorded').update(state='cleaned')
    except (OSError,ValueError):
        return
