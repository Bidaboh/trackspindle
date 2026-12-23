"""Edition jobs in the common queue; complete staged albums installed without overwrite."""
from . import worker_runtime
from contextlib import ExitStack,contextmanager
import ctypes
from collections import Counter
import errno
import hashlib
import json
import logging
import os
import re
import shutil
import stat
import tempfile
import uuid
from datetime import timedelta
from pathlib import Path
from django.db import transaction,connections
from django.db.models import Exists, OuterRef, Q
from django.utils import timezone
from . import conversion, retention, queue, artwork, upgrades, space, local_identity, metadata, portable_tags, output_metadata, metadata_policy, measurements
from .discovery import checked_path,path_key,signature,portable_signature,observation_matches
from .models import MetadataCopy, AudioAsset, Control, Edition, Event, ExternalIdentity, FileOperation, Job, Location, Profile, Publication, Track, MaintenanceEvent, MetadataRequestItem

log=logging.getLogger(__name__)

def source_eligibility_issue(asset):
    """Return the existing publication-screening issue, using recorded evidence only."""
    if not upgrades.eligible_lossless(asset):
        return 'The retained copy lacks valid lossless screening for publication.'
    absent=[label for field,label in (('effective_bit_depth','effective bit depth'),
            ('sample_rate','sample rate'),('channels','channel count')) if not asset.technical.get(field)]
    return 'A screened source lacks ' + ', '.join(absent) + '.' if absent else ''


def catalog_source_choice(track, options, parents):
    """Existing per-placement publication decision. Options are screened, ordered by first location.
    Never inspect live bytes, infer lineage, select a different placement, or modify anything.
    """
    if not options:
        return None, 'No eligible pre-share source is recorded as present in the configured directory.'
    first=next(iter(options.values()))
    if len(options)==1:
        return first, 'Only one eligible byte version is available.'
    preference=track.provenance.get('preferred_pre_share_asset')
    chosen=next((v for v in options.values() if str(v.asset_id)==preference),None)
    preferred=chosen is not None
    if not chosen:
        reference=parents.get((track.pk,first.asset_id),set())
        related=reference | {first.asset_id}
        if all(a in reference or parents.get((track.pk,a),set()) & related
               for a in options if a!=first.asset_id):
            chosen=next((v for v in options.values() if upgrades.verified_genuine(v.asset)),first)
    if not chosen:
        reason=('The saved preference is unavailable or ineligible. ' if preference else 'No preference is set. ')
        return None, reason+f'{len(options)} eligible versions lack a common verified metadata-copy relationship for this track.'
    for candidate in options.values():
        better,upgrade=upgrades.comparison(candidate.asset,chosen.asset)
        if better:
            return None, 'Another version outranks the selected source. '+upgrade+'.'
    if preferred:why='Saved preference. No competing version outranks it.'
    elif upgrades.verified_genuine(chosen.asset):why='Verified genuine audio selected among related metadata copies.'
    else:why='First eligible version among related metadata copies.'
    if preference and not preferred:why='Saved preference unavailable. '+why
    return chosen,why


def source_map(edition,config,*,preview=False,decisions=None):
    """Use the same placement and non-downgrade rules for preview and publication."""
    if edition.local_state == 'draft' and not preview:
        raise ValueError('Confirm the expected tracklist before publication')
    tracks=Track.objects.filter(edition=edition).order_by('disc','position')
    rows=Location.objects.filter(track__edition=edition,role='pre-share',root=config['PRE_SHARE_DIRECTORY_PATH'],present=True,
        asset__quality__lossless__album_eligible=True).select_related('asset').order_by('pk')
    if preview:
        rows=rows.only('track_id','relative_path','asset__technical','asset__quality','asset__pcm_sha256')
    else:
        tracks=tracks.select_related('recording__artist','edition__album_artist')
    tracks=list(tracks)
    by={}
    issues={}
    for loc in rows.iterator():
        key=str(loc.track_id)
        issue=source_eligibility_issue(loc.asset)
        if issue:
            # Preserve prior precedence: missing technical properties replace
            # weaker screening diagnostics, not the reverse.
            if upgrades.eligible_lossless(loc.asset):
                issues[key]=issue
            else:
                issues.setdefault(key,issue)
            continue
        # The first path for identical bytes remains the worker's choice.
        by.setdefault(loc.track_id,{}).setdefault(loc.asset_id,loc)
    competing=[pk for pk,options in by.items() if len(options)>1]
    parents={}
    if competing:
        # Same direct parent, child or sibling proof as metadata.equivalent_ids.
        # Never infer equivalence across placements or through longer chains.
        links=MetadataCopy.objects.filter(track_id__in=competing).values_list('track_id','source_id','output_id')
        for tid,src,out in links.iterator():
            if out in by[tid]:
                parents.setdefault((tid,out),set()).add(src)
    selected={}
    missing=[]
    conflicts=[]
    for track in tracks:
        key=str(track.pk)
        options=by.get(track.pk,{})
        if not options:
            missing.append(key)
            issues.setdefault(key,'No eligible pre-share source is recorded as present in the configured directory.')
            continue
        issues.pop(key,None)
        if decisions is not None:
            decisions[track.pk]={'versions':len(options)}
        chosen,reason=catalog_source_choice(track,options,parents)
        if chosen is not None:
            if decisions is not None:
                decisions[track.pk]['why']=reason
            selected[track.pk]=chosen
            continue
        conflicts.append(key)
        issues[key]=reason
    return tracks,selected,missing,conflicts,issues

@transaction.atomic
def schedule(config):
    if not (config['AUTOMATIC_ALBUM_COMPLETION'] and config['MEDIA_WRITE_ENABLED']):
        return
    control=Control.objects.select_for_update().get(pk=1)
    if MaintenanceEvent.objects.filter(kind='restore',state__in=['queued','running']).exists():return
    if control.paused or not control.adoption_scanned or control.adoption_error or queue.current_jobs().filter(kind='adopt',blocking_adoption=True,state__in=['queued','running','failed']).exists():
        return
    active=Job.objects.filter(edition_id=OuterRef('pk'),kind__in=['publish','metadata_update'],state__in=['queued','running'])
    pending=FileOperation.objects.filter(job__edition_id=OuterRef('pk'),state__in=['pending','conflict'],job__kind__in=['publish','metadata_update'])
    # Do not schedule an edition while its explicit album-wide metadata
    # request is still expanding, even between child job transactions.
    expanding=list(MaintenanceEvent.objects.filter(kind='album_metadata_request',state__in=['queued','running']).values_list('details__edition',flat=True))
    request_active=MetadataRequestItem.objects.filter(kind='edition',edition_id=OuterRef('pk'),outcome='pending',request__state='running')
    ready=(Edition.objects.exclude(local_state="draft").exclude(pk__in=[v for v in expanding if v])
        .filter(~Exists(active),~Exists(pending),~Exists(request_active))
        .only('id','publication_dirty','artwork_retry_at').select_for_update(skip_locked=True))
    # Reserve turns for overdue artwork during sustained imports. Either
    # category can use the other category's unused slots.
    now=timezone.now()
    due=ready.filter(artwork_retry_at__lte=now).order_by('artwork_retry_at','pk')
    editions=list(due[:10])
    more_due=len(editions)==10
    dirty=ready.filter(publication_dirty=True).exclude(pk__in=[e.pk for e in editions])
    editions.extend(dirty.order_by('pk')[:50-len(editions)])
    if more_due and len(editions)<50:
        editions.extend(due.exclude(pk__in=[e.pk for e in editions])[:50-len(editions)])
    if not editions:
        return
    eligible=Location.objects.filter(track_id=OuterRef('pk'),role='pre-share',
        root=config['PRE_SHARE_DIRECTORY_PATH'],present=True,asset__quality__lossless__album_eligible=True)
    expected=Track.objects.filter(edition_id=OuterRef('pk'))
    missing=expected.annotate(has_source=Exists(eligible)).filter(has_source=False)
    prior=Publication.objects.filter(edition_id=OuterRef('pk'),details__has_key='manifest')
    candidates=set(Edition.objects.filter(pk__in=[e.pk for e in editions]).annotate(
        has_tracks=Exists(expected),has_missing=Exists(missing),has_manifest=Exists(prior)
    ).filter(Q(has_manifest=True)|Q(has_tracks=True,has_missing=False)).values_list('pk',flat=True))
    jobs=[]
    for edition in editions:
        edition.publication_dirty=False
        if edition.pk in candidates:
            jobs.append(Job(kind='publish',edition=edition,priority=-10,step='publication_queued'))
            if edition.artwork_retry_at and edition.artwork_retry_at<=timezone.now():
                edition.artwork_retry_at=timezone.now()+timedelta(days=1)
        else:
            edition.artwork_retry_at=None
    Job.objects.bulk_create(jobs)
    Edition.objects.bulk_update(editions,['publication_dirty','artwork_retry_at'])

def lossless_marker(asset,profile):
    """A lossless derivative inherits source screening, not a new scan."""
    if not upgrades.eligible_lossless(asset):
        raise ValueError('Publication source has no eligible lossless evidence')
    return 'NOT_APPLICABLE' if profile.startswith('mp3') else upgrades.lossless_marker(asset)

def album_relative(edition,profile,config=None):
    from . import naming
    if profile not in conversion.PROFILES:raise ValueError('Unknown publication profile')
    if config is not None:
        rule=naming.policy(config,'share')
        if rule['preset']=='custom':return str(Path(profile)/naming.folder(edition,rule))
    if edition.local_state:
        return str(Path(profile) / retention.component(retention.album_artist_name(edition)) /
                   retention.local_folder(edition))
    artist=retention.component(retention.album_artist_name(edition))
    return str(Path(profile)/artist/('('+naming.folder_year(edition)+') '+retention.component(edition.title)))

def external(kind,entity):
    ids=list(ExternalIdentity.objects.filter(provider='musicbrainz',kind=kind,entity_id=entity).values_list('external_id',flat=True).distinct()[:2])
    # Explicit merges may associate several external IDs with one internal identity.
    # Do not arbitrarily label a derivative with one of them.
    return ids[0] if len(ids)==1 else None

def tags(track,tracks,totals=None):
    e=track.edition
    linked = track.recording.provenance.get('local_link') if e.local_state else None
    discs,count=totals if totals is not None else (max(t.disc for t in tracks),sum(t.disc==track.disc for t in tracks))
    return {'title':track.title,'artist':local_identity.track_artist(track),
        'album':e.title,'albumartist':retention.album_artist_name(e),
        'date':e.date,'releasecountry':e.country,'discnumber':str(track.disc),'tracknumber':str(track.position),
        'disctotal':'' if e.local_state == 'draft' else str(discs),
        'tracktotal':'' if e.local_state == 'draft' else str(count),
        'musicbrainz_recordingid':linked['recording'] if linked else external('recording',track.recording_id),
        'musicbrainz_albumid':external('edition',e.pk),'musicbrainz_releasetrackid':external('track',track.pk),
        'musicbrainz_releasegroupid':external('album',e.album_id),
        'musicbrainz_artistid':external('artist',track.recording.artist_id) if track.recording.artist_id and local_identity.track_artist(track)==track.recording.artist.name else None,
        'musicbrainz_albumartistid':external('artist',e.album_artist_id) if e.album_artist_id and e.album_artist and e.album_artist_credit==e.album_artist.name else None}

def sync(path,directory=False):
    fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW|(os.O_DIRECTORY if directory else 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)

def install_directory(source,dest):
    # Linux container API, no filesystem detection or qualification. Ordinary
    # atomic rename with RENAME_NOREPLACE prevents even empty-directory overwrite.
    libc=ctypes.CDLL(None,use_errno=True)
    rename=libc.renameat2
    rename.argtypes=[ctypes.c_int,ctypes.c_char_p,ctypes.c_int,ctypes.c_char_p,ctypes.c_uint]
    rename.restype=ctypes.c_int
    if rename(-100,os.fsencode(source),-100,os.fsencode(dest),1):
        code=ctypes.get_errno()
        if code==errno.EEXIST:
            raise FileExistsError(code,os.strerror(code),str(dest))
        raise OSError(code,os.strerror(code),str(dest))
    sync(dest.parent,True)
    if source.parent!=dest.parent:sync(source.parent,True)

def manifest_hash(manifest):
    return hashlib.sha256(json.dumps(manifest,sort_keys=True,separators=(',',':')).encode()).hexdigest()

def stored_manifest(manifest):
    # JSONB normalizes numeric spellings (notably -0.0 to 0.0). Hash the
    # representation we will actually retrieve after a restart, not the
    # transient Python representation produced by DSP.
    encoded=json.dumps(manifest,sort_keys=True,separators=(',',':'),allow_nan=False)
    with connections['default'].cursor() as cursor:
        cursor.execute('SELECT CAST(%s AS jsonb)::text',[encoded])
        return json.loads(cursor.fetchone()[0])


def check_directory(directory,manifest):
    if directory.is_symlink() or not directory.is_dir():
        return False
    expected={v['name']:v['sha256'] for v in manifest}
    if not expected or len(expected)!=len(manifest) or any(Path(name).name!=name or name in ('.','..') for name in expected):return False
    if set(p.name for p in directory.iterdir())!=set(expected):
        return False
    return all(not (directory/name).is_symlink() and (directory/name).is_file() and retention.digest(directory/name)==sha for name,sha in expected.items())

def state(pub,value,**details):
    pub.state=value
    # Evaluation messages are transient; manifests and ownership evidence are not.
    pub.details={**pub.details,'missing':[],'conflicts':[],'source_issues':{},'error':'',**details}
    pub.save(update_fields=['state','details','updated_at'])

def recorded_directory(root,value,profile):
    path=Path(value)
    if not path.is_absolute() or not path.is_relative_to(root):raise ValueError('Publication path outside configured share root')
    relative=path.relative_to(root)
    if not 2<=len(relative.parts)<=6 or relative.parts[0]!=profile or any(p.startswith('.') for p in relative.parts[1:]):
        raise ValueError('Publication directory is not a safe profile-relative album path')
    return retention.safe_path(root,str(relative))

@contextmanager
def destination_locks(*paths):
    with ExitStack() as stack:
        for path in sorted(set(str(p) for p in paths)):
            stack.enter_context(retention.resource_lock('native-destination:'+path))
        yield

def publication_resource_key(root,directory):
    return path_key('share-album',root,str(directory.relative_to(root)))


def publication_path_intents(root,*directories):
    # Historical ReplayGain staging could accidentally store a tag name as
    # the resource key. The actual recorded destination and old path must
    # also fence other pending operations, including relocations.
    paths=[str(directory) for directory in directories]
    keys=[publication_resource_key(root,directory) for directory in directories]
    return FileOperation.objects.filter(state__in=['pending','conflict']).filter(
        Q(resource_key__in=keys)|Q(destination__in=paths)|Q(details__old_directory__in=paths))


def legacy_measurement_key(op,manifest):
    """Recognize only the historical album-tag loop's overwritten key."""
    if op.resource_key not in measurements.ALBUM_KEYS:
        return False
    audio=[entry for entry in manifest if entry.get('track')]
    return bool(audio) and all(isinstance(entry.get('album_measurements'),dict)
                               and op.resource_key in entry['album_measurements'] for entry in audio)


def ownership_issue(pub,root,old,manifest,verify_legacy_bytes=True):
    """Explain failure to prove a completed manager installation.

    Exact completed operation, catalog placement and current observations
    remain mandatory. Historical overwritten ReplayGain resource keys and
    pre-JSONB digest mismatches require independent matching final stage
    evidence and every installed byte to agree. Pending/conflicting intents
    never use this historical ownership compatibility path.
    """
    if not manifest:return 'No recorded publication manifest'
    key=publication_resource_key(root,old)
    candidates=FileOperation.objects.filter(
        resource_key__in=[key,*measurements.ALBUM_KEYS],state='done',job__kind='publish',job__edition_id=pub.edition_id,
        destination=str(old),details__profile=pub.profile_id,details__edition=str(pub.edition_id),
        details__manifest=manifest,details__manager_installed=True)
    expected_hash=manifest_hash(manifest)
    exact=candidates.filter(resource_key=key,expected_sha256=expected_hash).exists()
    legacy=None
    if not exact:
        for op in candidates.order_by('-created_at','pk').iterator():
            bad_key=op.resource_key!=key
            bad_digest=op.expected_sha256!=expected_hash
            if bad_key and not legacy_measurement_key(op,manifest):
                continue
            # Versioned digests still must match, even if the operation was
            # written by the short-lived version with the ReplayGain key bug.
            if bad_digest and op.details.get('manifest_hash_version') is not None:
                continue
            stage=op.details.get('stage')
            if (not isinstance(stage,str) or op.source!=stage
                    or Path(stage).parent!=old.parent
                    or not Path(stage).name.startswith('.mm-publish-'+str(op.job_id)+'-')
                    or not re.fullmatch(r'[0-9a-f]{64}',op.expected_sha256)):
                continue
            if MaintenanceEvent.objects.filter(kind='publication_stage',state__in=['installed','abandoned','cleaned'],
                    details__job=str(op.job_id),details__stage=stage,details__manifest=manifest).exists():
                legacy=op
                break
        if legacy is None:
            if not candidates.exists():
                return 'No completed manager installation matches the recorded edition, profile, directory and manifest'
            return 'Completed installation has a mismatched resource key or manifest digest without sufficient matching final stage evidence'
    expected={path_key('share',root,str((old/v['name']).relative_to(root))):(v['track'],v['sha256']) for v in manifest if v.get('track')}
    found=list(Location.objects.filter(path_key__in=expected,role='share',root=str(root),present=True,managed=True).values_list('path_key','track_id','asset__sha256','relative_path','signature','portable_signature'))
    if not expected or {key:(str(track),sha) for key,track,sha,_,_,_ in found}!=expected:
        return 'Recorded managed audio locations or track/file hashes do not match the publication manifest'
    for _,_,_,relative,recorded,portable in found:
        try:
            path=retention.safe_path(root,relative)
            if not path.is_file() or not observation_matches(path.stat(),recorded,portable):
                return 'A recorded managed audio location has changed or is missing'
        except (ValueError,OSError):
            return 'A recorded managed audio location is unavailable or unsafe'
    if legacy is not None and verify_legacy_bytes:
        # Keep original operation and digest immutable. The exact completed
        # operation and final stage journal agree, and the current managed
        # directory must still match the full manifest byte for byte.
        if not check_directory(old,manifest):
            return 'Historical publication evidence differs and the installed album is not byte-identical to the recorded manifest'
        log.info('Verified historical publication ownership from completed operation %s and matching final stage journal',legacy.pk)
    return ''


def prior_owned(pub,root,old,manifest,verify_legacy_bytes=True):
    return not ownership_issue(pub,root,old,manifest,verify_legacy_bytes=verify_legacy_bytes)

def catalog_destination_free(root,directory,edition):
    relative=str(directory.relative_to(root))
    return not Location.objects.filter(role='share',root=str(root),relative_path__startswith=relative+'/',
        present=True).exclude(track__edition=edition,track__isnull=False).exists()

@transaction.atomic
def register(job,pub,op,dest,config):
    queue.owned(job)
    manifest=op.details['manifest']
    root=retention.role_root(config,'share')
    for v in manifest:
        if not v.get('track'):
            continue
        file=dest/v['name'];relative=str(file.relative_to(root));key=path_key('share',root,relative)
        asset,_=AudioAsset.objects.get_or_create(sha256=v['sha256'],defaults={'size':v['size'],'technical':v['technical'],
            'quality':{'publication_derivative':True,'lossless':{'album_eligible':False},'source_asset':v['source_asset'],
                       'source_lossless':v.get('source_lossless',{}),'lossless_check':v.get('lossless_check')}})
        if v.get('measurements'):measurements.persist(asset,v['measurements'])
        info=file.stat()
        sig=signature(info);portable=portable_signature(info)
        row,created=Location.objects.select_for_update().get_or_create(path_key=key,defaults={'role':'share','root':str(root),
            'relative_path':relative,'signature':sig,'portable_signature':portable,'stable_since':timezone.now(),'last_scan':uuid.uuid4()})
        if row.track_id and str(row.track_id)!=v['track']:
            raise ValueError('Catalog destination belongs to a different track')
        if not created and (not row.present or not observation_matches(info,row.signature,row.portable_signature)):
            row.generation+=1
            row.signature=sig
        row.asset=asset;row.track_id=v['track'];row.portable_signature=portable;row.present=True
        row.managed=bool(op.details.get('manager_installed'))
        row.save()
    if op.details.get('old_manifest'):
        old=recorded_directory(root,op.details.get('old_directory',str(dest)),pub.profile_id)
        names={v['name'] for v in manifest if v.get('track')}
        for v in op.details['old_manifest']:
            if v.get('track') and (old!=dest or v['name'] not in names):
                relative=str((old/v['name']).relative_to(root))
                Location.objects.filter(path_key=path_key('share',root,relative),track_id=v['track'],asset__sha256=v['sha256']).update(present=False,managed=False)
    reports=[v['metadata_report'] for v in manifest if v.get('track') and 'metadata_report' in v]
    summary={'tracks':len(reports),'estimates':measurements.publication_evidence(manifest),
             'accepted_inconclusive_sources':sum(v.get('source_lossless',{}).get('verdict')=='INCONCLUSIVE'
                                                 for v in manifest if v.get('track')),
             'source_screening_recorded':sum(bool(v.get('source_lossless')) for v in manifest if v.get('track')),
             'unsupported_fields':sorted({k for r in reports for k in r.get('unsupported_fields',[])}),
             'withheld_fields':sorted({k for r in reports for k in r.get('withheld_fields',[])}),
             'withheld_unknown_count':sum(r.get('withheld_unknown_count',0) for r in reports),
             'ancillary_removed_candidates':sum(r.get('ancillary',{}).get('removable',0) for r in reports),
             'artwork_omitted':sum(r.get('artwork',{}).get('omitted_images',0) for r in reports),
             'artwork_reasons':sorted({r['artwork']['omission_reason'] for r in reports if r.get('artwork',{}).get('omission_reason')}),
             'artwork_withheld':sum(r.get('artwork',{}).get('unsafe_images_removed',0) for r in reports),
             'album_measurements':next((v.get('album_measurements',{}) for v in manifest if v.get('track')),{})}
    state(pub,'published',manifest=manifest,source_signature=op.details['source_signature'],directory=str(dest),
          metadata_summary=summary,error='')
    op.state='done';op.save(update_fields=['state','updated_at'])
    # A stage can remain when identical output was already installed. Keep
    # its recorded manifest eligible for explicit verified cleanup.
    stage=Path(op.details['stage'])
    MaintenanceEvent.objects.filter(kind='publication_stage',state='recorded',details__stage=str(stage)).update(state='abandoned' if os.path.lexists(stage) else 'installed')
    Event.objects.create(job=job,kind='profile_published',message=pub.profile_id,data={'publication':pub.pk})

def complete_intent(job,pub,op,dest,config):
    details=op.details
    if op.state!='pending' or str(dest)!=op.destination or details['edition']!=str(job.edition_id) or details['profile']!=pub.profile_id:
        raise ValueError('Publication intent no longer matches destination')
    stage=Path(details['stage'])
    if stage.parent!=dest.parent or not stage.name.startswith('.mm-publish-'+str(job.pk)+'-') or stage.resolve(strict=False)!=stage:
        raise ValueError('Invalid staging directory')
    manifest=details['manifest']
    if manifest_hash(manifest)!=op.expected_sha256:
        raise ValueError('Publication manifest changed')
    old_manifest=details.get('old_manifest')
    root=retention.role_root(config,'share')
    if op.resource_key!=publication_resource_key(root,dest) and not legacy_measurement_key(op,manifest):
        raise ValueError('Publication resource key does not match the recorded destination')
    old=recorded_directory(root,details.get('old_directory',str(dest)),pub.profile_id)
    relocated=old!=dest
    archive=Path(details['archive']) if old_manifest else None
    if relocated and (not old_manifest or not details.get('relocation_approved')):
        raise ValueError('Missing explicit relocation intent')
    # Check actual paths as well as resource keys. A malformed historical
    # key cannot hide a competing pending or conflicting directory intent.
    if publication_path_intents(root,dest,old).exclude(pk=op.pk).exists():
        raise ValueError('Another pending or conflicting publication owns the destination')

    if not catalog_destination_free(root,dest,job.edition) or (old_manifest and not catalog_destination_free(root,old,job.edition)):
        raise ValueError('Publication directory contains another or unresolved catalog placement')
    if archive is not None and not relocated and not os.path.lexists(archive) and check_directory(dest,manifest) and check_directory(dest,old_manifest):
        # Updated reports/signatures alone may differ while every installed
        # file is identical. No archive required for a verified byte no-op.
        if issue:=ownership_issue(pub,root,dest,old_manifest):
            raise ValueError('Previous publication ownership cannot be established: '+issue)
        op.details={**details,'manager_installed':True};op.save(update_fields=['details','updated_at'])
        register(job,pub,op,dest,config)
        return True
    if archive is not None:
        if archive!=old.parent/('.mm-previous-'+str(op.pk)) or archive.is_symlink():
            raise ValueError('Invalid previous publication location')
        if not check_directory(dest,manifest):
            if not check_directory(stage,manifest):
                raise ValueError('Prepared upgrade is missing or changed')
            if not check_directory(archive,old_manifest):
                if os.path.lexists(archive) or not check_directory(old,old_manifest):
                    raise ValueError('Existing published album changed; refusing upgrade')
                if relocated and os.path.lexists(dest):
                    raise ValueError('Replacement target occupied')
                if issue:=ownership_issue(pub,root,old,old_manifest):
                    raise ValueError('Prior manager ownership cannot be established: '+issue)
                install_directory(old,archive)
            elif os.path.lexists(old) or os.path.lexists(dest):
                raise ValueError('Upgrade destination or previous directory unexpectedly occupied')
            install_directory(stage,dest)
            op.details={**details,'manager_installed':True};op.save(update_fields=['details','updated_at'])
        if not check_directory(archive,old_manifest) or (relocated and os.path.lexists(old)):
            raise ValueError('Previous album archive missing or former path occupied during recovery')
    if os.path.lexists(dest):
        if not check_directory(dest,manifest):
            state(pub,'conflict',error='Existing album directory differs; no overwrite performed')
            op.state='conflict';op.save(update_fields=['state','updated_at'])
            return False
    else:
        if not check_directory(stage,manifest):
            raise ValueError('Recorded staging output missing or changed')
        try:
            install_directory(stage,dest)
            op.details={**details,'manager_installed':True};op.save(update_fields=['details','updated_at'])
        except FileExistsError:
            if not check_directory(dest,manifest):
                state(pub,'conflict',error='Destination appeared during install; not overwritten')
                op.state='conflict';op.save(update_fields=['state','updated_at'])
                return False
    if not check_directory(dest,manifest):
        raise ValueError('Installed album does not match intended content')
    register(job,pub,op,dest,config)
    return True

def track_label(track):
    return f'Disc {track.disc}, track {track.position}'


def profile_summary(pid,tracks,selected):
    groups={}
    blocked=0
    for track in tracks:
        loc=selected[track.pk]
        plan=conversion.catalog_plan(pid,loc)
        failed=plan['action']=='INCOMPATIBLE'
        t=loc.asset.technical
        family=t.get('format_family','')
        family=family.upper() if family in ('flac','aiff','wav','alac','wavpack','ape','wv') else 'Audio'
        source=f"{family}, {t.get('effective_bit_depth') or '?'} effective bits, {t.get('sample_rate') or '?'} Hz, {t.get('channels') or '?'} ch"
        reason=conversion.explanation(plan)
        group=groups.setdefault((source,reason),{'source':source,'reason':reason,'blocked':failed,'count':0,'first':track_label(track)})
        group['count']+=1
        if failed:
            if 'track_ids' not in group:
                group.update(group_id=uuid.uuid4().hex,track_ids=[])
            group['track_ids'].append(str(track.pk))
            blocked+=1
            if blocked==1:first=f"{group['first']} ({source}) — {reason}"
    return {'total':len(tracks),'compatible':len(tracks)-blocked,'groups':list(groups.values()),
            'blocked':blocked,'error':f'{blocked} of {len(tracks)} tracks incompatible. {first}' if blocked else ''}


def prior_source_decision(new,old,item,equivalent):
    """Shared catalog-only part of the replacement gate. No file authority."""
    if not old:return 'blocked','Previous source evidence is missing'
    if not isinstance(item.get('source_lossless',{}),dict):
        return 'blocked','Invalid historical screening evidence'
    genuine=item.get('source_lossless',{}).get('verified_genuine') or item.get('lossless_check')=='TRUE'
    if upgrades.authenticity_downgrade(new,old) or (genuine and not upgrades.verified_genuine(new)):
        return 'blocked','Cannot replace a verified genuine source with weaker evidence'
    if not equivalent:
        upgrade,reason=upgrades.comparison(new,old)
        return ('upgrade' if upgrade else 'blocked'),reason
    if any(old.technical.get(k)!=new.technical.get(k) for k in ('effective_bit_depth','sample_rate','channels')):
        return 'blocked','Source precision, rate or channels changed since publication'
    if old.pk==new.pk:return 'same','Same source bytes'
    return 'copy','Verified metadata-copy relationship on this placement'


def compare_manifest(edition,pid,tracks,page):
    """Compare one profile. Fetch only visible assets and placement links."""
    manifest=Publication.objects.filter(edition=edition,profile_id=pid).values_list('details__manifest',flat=True).first()
    if not manifest:return 'No previous track manifest is recorded for this profile.'
    if not isinstance(manifest,list) or any(not isinstance(v,dict) for v in manifest):
        return 'The previous manifest cannot be compared safely.'
    entries=[v for v in manifest if v.get('track')]
    prior={v['track']:v for v in entries if isinstance(v['track'],str)}
    if len(entries)!=len(tracks) or set(prior)!={str(t.pk) for t in tracks}:
        return 'Recorded placements differ from this track list. Resolve the difference before replacing the album.'
    pairs={}
    for row in page.object_list:
        if not row['location']:continue
        tid=row['track'].pk
        item=prior[str(tid)]
        try:old_id=uuid.UUID(str(item.get('source_asset')))
        except ValueError:old_id=None
        pairs[tid]=(row['location'].asset,old_id)
    old_ids={old for _,old in pairs.values() if old}
    assets={a.pk:a for a in AudioAsset.objects.filter(pk__in=old_ids).only('technical','quality','pcm_sha256')}
    endpoints={a.pk for a,old in pairs.values() if old and old!=a.pk}
    parents={}
    if endpoints:
        links=MetadataCopy.objects.filter(track_id__in=pairs.keys(),output_id__in=endpoints|old_ids)
        for tid,src,out in links.values_list('track_id','source_id','output_id').iterator():
            parents.setdefault((tid,out),set()).add(src)
    for row in page.object_list:
        tid=row['track'].pk
        if tid not in pairs:continue
        new,old_id=pairs[tid]
        old=assets.get(old_id)
        current_parents=parents.get((tid,new.pk),set())
        original_parents=parents.get((tid,old_id),set())
        equivalent=(new.pk==old_id or old_id in current_parents or new.pk in original_parents
                    or bool(current_parents & original_parents))
        item=prior[str(tid)]
        change,reason=prior_source_decision(new,old,item,equivalent)
        row.update(change=change,change_reason=reason,previous=old)
    return ''


def prior_issue(pid,tracks,selected,manifest,assets,refresh_only,directory):
    entries=[item for item in manifest if item.get('track')]
    by_track={item['track']:item for item in entries}
    if len(entries)!=len(tracks) or set(by_track)!={str(t.pk) for t in tracks}:
        return 'Track manifest changed. Resolve the track list before replacing this album.'
    ids={v.get('source_asset') for v in entries}
    assets.update({str(a.pk):a for a in AudioAsset.objects.filter(pk__in=ids)})
    for track in tracks:
        item=by_track[str(track.pk)]
        old=assets.get(item.get('source_asset'))
        loc=selected[track.pk]
        new=loc.asset
        prefix=track_label(track)+' — '
        equivalent=bool(old and metadata.equivalent(new,old,track.pk))
        action,reason=prior_source_decision(new,old,item,equivalent)
        if action=='blocked':return prefix+reason
        if action=='upgrade':
            if refresh_only:return prefix+'metadata refresh cannot replace or re-encode audio'
            continue
        info=item.get('technical') or item.get('evidence',{}).get('probe') or {}
        if 'container' not in info:
            info=conversion.probe(directory/item['name'],'ffprobe')
        plan=conversion.catalog_plan(pid,loc)
        if issue:=conversion.output_issue(plan,info):
            return prefix+issue
        if plan['codec']=='mp3' and info.get('audio_bitrate_bps')!=plan['bitrate_kbps']*1000:
            # Some probes estimate the bitrate. Resolve it from the managed frames.
            conversion.mp3_frames(directory/item['name'],plan['bitrate_kbps'],plan['target_sample_rate'])
    return ''


@worker_runtime.decorate('Build and verify publication profile')
def profile_run(job,pub,tracks,selected,config,cover,refresh_only=False):
    root=retention.role_root(config,'share')
    relative=album_relative(job.edition,pub.profile_id,config)
    from . import naming
    naming_rule=naming.policy(config,'share')
    destination=retention.safe_path(root,relative)
    # A new nested custom layout must not create an album beneath an existing album.
    if naming_rule['preset']=='custom':
        for parent in destination.parents:
            if parent in (root,root/pub.profile_id):break
            if parent.is_dir() and any(p.is_file() for p in parent.iterdir()):
                raise ValueError('A parent directory already contains files; choose a non-overlapping layout')
    # Make only parent directories; the album directory is created by atomic rename.
    dest=retention.safe_path(root,str(Path(relative).parent/'placeholder'),create=not refresh_only).parent/Path(relative).name
    destination_key=publication_resource_key(root,dest)
    old=recorded_directory(root,pub.details['directory'],pub.profile_id) if pub.details.get('manifest') and pub.details.get('directory') else dest
    relocated=old!=dest
    approval=(job.result.get('relocation') or {}).get(pub.profile_id,{})
    with destination_locks(dest,old):
        # Refuse a known different edition even if names happen to collide.
        if not catalog_destination_free(root,dest,job.edition):
            state(pub,'conflict',error='Directory belongs to another edition')
            return
        pending=FileOperation.objects.filter(job=job,destination=str(dest),details__profile=pub.profile_id,state='pending').first()
        if pending:
            complete_intent(job,pub,pending,dest,config)
            return
        prior_assets={}
        if refresh_only and (relocated or not pub.details.get('manifest') or not os.path.lexists(old)):
            state(pub,'upgrade_pending',error='Metadata refresh requires the existing unchanged manager-owned album directory')
            return
        # Snapshot the same desired text used by conversion and the read-back
        # check. Per-profile category/inheritance changes affect this signature.
        policy=metadata_policy.for_output(pub.profile_id)
        analysis_mode=config['LOCAL_AUDIO_ANALYSIS']
        family='vorbis' if pub.profile_id.startswith('flac') else 'id3'
        rule=policy['artwork']['front']
        candidates,_=artwork.candidates(job.edition,config,remote=rule['mode'] not in ('ignore','force_remove'),
            targets=bool(metadata_policy.artwork_target(rule) and (rule['size_kb'] or rule['dimensions'])))
        signatures={}
        totals=Counter(t.disc for t in tracks)
        discs=max(totals)
        for t in tracks:
            loc=selected[t.pk];source=checked_path(loc,config)
            if retention.digest(source)!=loc.asset.sha256:
                raise ValueError('Permanent publication source changed')
            inv=portable_tags.read(source)
            tag_plan=output_metadata.plan(t,loc.asset,inv,pub.profile_id,
                family=family,
                policy=policy,derivative=True,marker=lossless_marker(loc.asset,pub.profile_id),
                totals=(discs,totals[t.disc]),path=source,candidates=candidates,analysis_mode=analysis_mode)
            signatures[t.pk]=tag_plan['signature']
            del tag_plan,inv
        sig=manifest_hash([{'track':str(t.pk),'asset':str(selected[t.pk].asset_id),
                            'metadata':signatures[t.pk]} for t in tracks])
        old_manifest=None
        artwork_only=False
        if relocated:
            expected={'old':str(old),'new':str(dest),'manifest':manifest_hash(pub.details['manifest'])}
            if naming_rule['preset']=='custom':expected['naming']=naming_rule
            if approval!=expected:
                state(pub,'upgrade_pending',error='Album naming changed; use the explicit relocation action on the album page')
                return
            if os.path.lexists(dest) or not prior_owned(pub,root,old,pub.details['manifest']) or not catalog_destination_free(root,old,job.edition):
                state(pub,'conflict',error='New path occupied or previous manager installation cannot be established; original preserved')
                return
        if os.path.lexists(old):
            if not pub.details.get('manifest') or not check_directory(old,pub.details['manifest']):
                state(pub,'conflict',error='Existing album not owned by this publication; no overwrite')
                return
            old_manifest=pub.details['manifest']
            if issue:=ownership_issue(pub,root,old,old_manifest):
                state(pub,'upgrade_pending' if refresh_only else 'conflict',error='Previous publication ownership check: '+issue+'; existing files left untouched')
                return
            if issue:=prior_issue(pub.profile_id,tracks,selected,old_manifest,prior_assets,refresh_only,old):
                state(pub,'upgrade_pending',error=issue)
                return
            if not relocated and pub.details.get('source_signature')==sig:
                if not cover or any(v['name']=='cover.jpg' and v['sha256']==retention.digest(cover) for v in old_manifest):
                    state(pub,'published',error='')
                    return
                artwork_only=True
        if (relocated or refresh_only) and not old_manifest:
            state(pub,'conflict',error='Previous publication missing. Cannot relocate or refresh.')
            return
        if publication_path_intents(root,dest,old).exists():
            state(pub,'conflict',error='Another publication owns pending destination')
            return
        old_tracks={v['track']:v for v in (old_manifest or []) if v.get('track')}
        stage=dest.parent/('.mm-publish-'+str(job.pk)+'-'+uuid.uuid4().hex)
        journal=MaintenanceEvent.objects.create(kind='publication_stage',state='staging',details={'job':str(job.pk),'stage':str(stage),'manifest':[]})
        stage.mkdir(mode=0o755)
        manifest=[]
        used_names=set()
        try:
            if artwork_only:
                # Already verified by the existing manifest, no audio encoding.
                for item in old_manifest:
                    if item['name']=='cover.jpg':continue
                    source=old/item['name'];out=stage/item['name']
                    if source.is_symlink() or retention.digest(source)!=item['sha256']:
                        raise ValueError('Existing publication changed during artwork staging')
                    os.link(source,out,follow_symlinks=False)
                    manifest.append(item)
                    journal.details={**journal.details,'manifest':manifest}
                    journal.save(update_fields=['details','updated_at'])
            for track in ([] if artwork_only else tracks):
                loc=selected[track.pk];source=checked_path(loc,config)
                if retention.digest(source)!=loc.asset.sha256:
                    raise ValueError('Permanent source bytes changed: '+loc.relative_path)
                ext=conversion.PROFILES[pub.profile_id][0]
                previous_name=old_tracks.get(str(track.pk),{}).get('name')
                if refresh_only or (previous_name and not relocated):
                    name=previous_name
                elif naming_rule['preset']=='custom':
                    name=naming.filename(track,'.'+ext,naming_rule)
                else:
                    name=f'{track.disc}-{track.position:02d} - '+retention.component(track.title)+'.'+ext
                if not name or name.casefold() in used_names or (stage/name).exists():
                    raise ValueError('Publication filename collision; existing audio preserved')
                used_names.add(name.casefold())
                out=stage/name
                tag_plan=output_metadata.plan(track,loc.asset,portable_tags.read(source),pub.profile_id,
                    family=family,policy=policy,derivative=True,marker=lossless_marker(loc.asset,pub.profile_id),
                    totals=(discs,totals[track.disc]),path=source,candidates=candidates,analysis_mode=analysis_mode)
                if tag_plan['signature']!=signatures[track.pk]:
                    raise ValueError('Source metadata or policy changed during publication')
                connections.close_all()
                prior=old_tracks.get(str(track.pk))
                prior_asset=prior_assets.get(prior['source_asset']) if prior else None
                if prior and prior_asset and metadata.equivalent(loc.asset,prior_asset,track.pk):
                    # Source audio is unchanged. Copy existing derivative to a
                    # private stage and edit only tags; do not encode MP3 again.
                    previous=old/prior['name']
                    if previous.is_symlink() or retention.digest(previous)!=prior['sha256']:
                        raise ValueError('Previous derivative changed during metadata update')
                    plan=conversion.catalog_plan(pub.profile_id,loc)
                    if issue:=conversion.output_issue(plan,conversion.probe(previous,'ffprobe')):
                        raise ValueError(track_label(track)+' — '+issue)
                    if plan['codec']=='mp3':
                        conversion.mp3_frames(previous,plan['bitrate_kbps'],plan['target_sample_rate'])
                    measured=prior.get('measurements',{})
                    if (analysis_mode=='none' or measured.get('version')!=measurements.VERSION
                            or measured.get('mode')!=analysis_mode or 'unavailable' in measured.get('status','')):
                        measured=measurements.measure(previous,analysis_mode,measured)
                    measurements.apply(tag_plan,measured,family,policy)
                    before=metadata.proof(previous)
                    if output_metadata.matches(previous,tag_plan):
                        os.link(previous,out,follow_symlinks=False)
                    else:
                        with space.reserve(config,path=stage,media=previous.stat().st_size+sum(len(p['data']) for p in tag_plan['pictures'])+2*1024*1024):
                            with previous.open('rb') as inp,out.open('xb') as stream:shutil.copyfileobj(inp,stream,1024*1024)
                            output_metadata.write(out,tag_plan)
                    if metadata.proof(out)!=before or retention.digest(previous)!=prior['sha256'] or not output_metadata.matches(out,tag_plan):
                        raise ValueError('Share text correction changed derivative audio or failed read-back')
                    result={k:v for k,v in prior.items() if k not in ('name','sha256','size','track','source_asset','omitted_source_tags')}
                    result['metadata_only_proof']=before
                    result['metadata_report']=tag_plan['report']
                    result['metadata_signature']=tag_plan['signature']
                    result['measurements']=measured
                else:
                    if refresh_only:raise ValueError('Source equivalence changed; refusing explicit share re-encoding')
                    artwork_bytes=sum(len(p['data']) for p in tag_plan['pictures'])
                    with space.conversion(stage,loc.asset,config,artwork_bytes):
                        with tempfile.TemporaryDirectory(prefix='mm-pcm-') as work:
                            result=conversion.build(source,out,loc.asset.technical,pub.profile_id,tag_plan,Path(work),policy,analysis_mode)
                if retention.digest(source)!=loc.asset.sha256:
                    raise ValueError('Source changed during conversion')
                sync(out)
                manifest.append({'name':name,'sha256':retention.digest(out),'size':out.stat().st_size,
                                 'track':str(track.pk),'source_asset':str(loc.asset_id),**result,
                                 'lossless_check':lossless_marker(loc.asset,pub.profile_id),
                                 'source_lossless':dict(loc.asset.quality['lossless'])})
                journal.details={**journal.details,'manifest':manifest}
                journal.save(update_fields=['details','updated_at'])
            if not artwork_only and metadata_policy.includes(policy,'analysis'):
                same_sources=bool(old_tracks) and all(
                    (prior:=old_tracks.get(str(t.pk))) and (old_asset:=prior_assets.get(prior['source_asset']))
                    and metadata.equivalent(selected[t.pk].asset,old_asset,t.pk) for t in tracks)
                album=(next(iter(old_tracks.values())).get('album_measurements',{}) if analysis_mode=='none' and same_sources
                       else measurements.album([stage/v['name'] for v in manifest],
                                               [v['technical'] for v in manifest],analysis_mode))
                for item in manifest:
                    item['album_measurements']=album
                    item['metadata_report']['album_measurements']='measured' if album else 'disabled or incompatible / unavailable'
                    if not album:continue
                    out=stage/item['name']
                    inv=portable_tags.read(out)
                    tags={**inv.values,**{'custom:'+k:v for k,v in inv.unknown.items()}}
                    for measurement_field,value in album.items():
                        vals=[measurements.tag_value(measurement_field,value)]
                        if portable_tags.supported(family,measurement_field,vals):tags[measurement_field]=vals
                    if not portable_tags.matches(inv,tags):
                        # A stage file may be a link to a source or prior
                        # publication. Edit only an independent temporary copy.
                        with space.reserve(config,path=stage,media=out.stat().st_size+2*1024*1024):
                            before=metadata.proof(out)
                            temp=stage/('.mm-album-tags-'+uuid.uuid4().hex+out.suffix)
                            with out.open('rb') as inp,temp.open('xb') as stream:shutil.copyfileobj(inp,stream,1024*1024)
                            portable_tags.write(temp,tags)
                            if metadata.proof(temp)!=before or not portable_tags.matches(portable_tags.read(temp),tags):
                                raise ValueError('Album measurement tags changed audio or failed read-back')
                            sync(temp);os.replace(temp,out);sync(out)
                            item['sha256']=retention.digest(out);item['size']=out.stat().st_size
                    item['metadata_signature']=manifest_hash({'base':item['metadata_signature'],'album':album,'measured':item['measurements']})
                    journal.details={**journal.details,'manifest':manifest}
                    journal.save(update_fields=['details','updated_at'])
            # Use a validated safe master only; if it disappears during
            # staging, fall back to the recorded safe previous cover.
            try:picture=artwork.managed_picture(job.edition,config,cover)
            except artwork.ProtectedCover:picture=None
            if picture:
                out=stage/'cover.jpg';os.link(cover,out,follow_symlinks=False)
                if out.is_symlink() or retention.digest(out)!=hashlib.sha256(picture['data']).hexdigest():raise ValueError('Jellyfin cover changed during staging')
                manifest.append({'name':'cover.jpg','sha256':hashlib.sha256(picture['data']).hexdigest(),'size':len(picture['data'])})
            elif old_manifest and any(v['name']=='cover.jpg' for v in old_manifest):
                prior_cover=next(v for v in old_manifest if v['name']=='cover.jpg')
                previous=old/'cover.jpg'
                if previous.is_symlink() or retention.digest(previous)!=prior_cover['sha256']:
                    raise ValueError('Previous cover changed during publication')
                pic=artwork.read_cover(previous)
                if pic and hashlib.sha256(pic['data']).hexdigest()==prior_cover['sha256']:
                    os.link(previous,stage/'cover.jpg',follow_symlinks=False)
                    linked=stage/'cover.jpg'
                    if linked.is_symlink() or retention.digest(linked)!=prior_cover['sha256']:
                        raise ValueError('Previous cover changed during staging')
                    manifest.append(prior_cover)
                else:raise ValueError('Previous folder cover cannot be safely preserved. Existing publication left untouched.')
            if artwork_only and not any(v['name']=='cover.jpg' for v in manifest):
                # No audio or metadata change was required; do not replace a
                # published album merely because optional cover retrieval failed.
                journal.state='abandoned';journal.save(update_fields=['state','updated_at'])
                state(pub,'published',error='Optional folder cover unavailable; previous publication preserved')
                return
            manifest=stored_manifest(manifest)
            journal.details={**journal.details,'manifest':manifest}
            journal.save(update_fields=['details','updated_at'])
            sync(stage,True);sync(stage.parent,True)
            with transaction.atomic():
                row=queue.owned(job)
                if publication_path_intents(root,dest,old).exists():
                    raise ValueError('Another pending or conflicting publication owns the destination')
                uid=uuid.uuid4()
                op=FileOperation.objects.create(id=uid,job=row,resource_key=destination_key,source=str(stage),destination=str(dest),
                    expected_sha256=manifest_hash(manifest),details={'edition':str(job.edition_id),'profile':pub.profile_id,'stage':str(stage),'manifest':manifest,'manifest_hash_version':2,'source_signature':sig,'old_manifest':old_manifest,'old_directory':str(old) if old_manifest else str(dest),'relocation_approved':relocated,'archive':str(old.parent/('.mm-previous-'+str(uid))) if old_manifest else None})
                journal.state='recorded';journal.save(update_fields=['state','updated_at'])
                state(pub,'installing',error='')
            complete_intent(job,pub,op,dest,config)
        except Exception:
            if journal.state=='staging':
                journal.state='abandoned';journal.save(update_fields=['state','updated_at'])
            # Unknown or partial unrecorded outputs are not removed automatically.
            raise

@worker_runtime.decorate('Publish eligible edition')
def process(job,config):
    if not config['MEDIA_WRITE_ENABLED']:
        with transaction.atomic():
            row=queue.owned(job);row.step='publication_writes_disabled';queue.finish_locked(row,'blocked')
        return
    refresh_only='refresh_profiles' in job.result
    refresh_profiles=job.result.get('refresh_profiles',[])
    if refresh_only and (not isinstance(refresh_profiles,list) or not refresh_profiles or any(v not in conversion.PROFILES for v in refresh_profiles)):
        raise ValueError('Invalid metadata refresh profile selection')
    request_context={k:job.result[k] for k in ('refresh_profiles','metadata_request_id') if k in job.result}
    edition=Edition.objects.select_related('album_artist','album').get(pk=job.edition_id)
    job.edition=edition
    with retention.resource_lock('native-edition:'+str(edition.pk)):
        edition.refresh_from_db()
        if edition.local_state == 'draft':
            with transaction.atomic():
                row = queue.owned(job)
                row.step = 'unconfirmed_tracklist'
                queue.finish_locked(row, 'blocked', 'Confirm the expected tracklist first')
            return
        if FileOperation.objects.filter(job__edition=edition,job__kind='metadata_update',state__in=['pending','conflict']).exists():
            with transaction.atomic():
                row=queue.owned(job);row.step='metadata_update_pending';queue.finish_locked(row,'blocked','Finish the permanent metadata update first')
            return
        # A fresh job consumes notifications accumulated while waiting in the queue.
        # Do this before reading sources; later changes set dirty again. Retries
        # may be recovering older intents, so never consume their follow-up flag.
        if not refresh_only and job.attempts==1 and not FileOperation.objects.filter(job=job).exists():
            Edition.objects.filter(pk=edition.pk).update(publication_dirty=False)
        tracks,selected,missing,conflicts,issues=source_map(edition,config)
        request_context.update(track_count=len(tracks),missing=missing,conflicts=conflicts,source_issues=issues)
        pending_profiles=FileOperation.objects.filter(job=job,state__in=['pending','conflict']).values_list('details__profile',flat=True)
        from django.db.models import Q
        pending_names=list(pending_profiles)
        profiles=Profile.objects.filter(Q(enabled=True)|Q(name__in=pending_names))
        if refresh_only:profiles=profiles.filter(name__in=refresh_profiles)
        profiles=list(profiles.order_by('name'))
        cover=None
        art_result={'status':'not evaluated','message':'Complete eligible sources are required.'}
        if tracks and not missing and not conflicts:
            try:
                if refresh_only:
                    candidate=artwork.cover_path(edition,config)
                    cover=candidate if artwork.managed_picture(edition,config,candidate) else None
                else:cover=artwork.master(edition,config)
                if cover:
                    art_result={'status':'available','path':str(cover)}
                else:
                    art_result={'status':'unavailable','message':'No usable Jellyfin cover or approved exact-release cover was found.'}
            except artwork.FrontDecisionNeeded as exc:
                local=edition.provenance.get('artwork_review',{}).get('choice')=='local'
                art_result={'status':'local only' if local else 'review artwork','message':str(exc)}
            except artwork.ProtectedCover as exc:
                art_result={'status':'protected','message':str(exc)}
            except Exception as exc:
                art_result={'status':'unavailable','message':'Cover retrieval or installation failed. Existing files were preserved.'}
                log.warning('Cover unavailable for %s (%s)',edition.pk,type(exc).__name__)
                Event.objects.create(job=job,kind='artwork_unavailable',message=art_result['message'])
        if not refresh_only:Edition.objects.filter(pk=edition.pk).update(artwork_retry_at=(timezone.now()+timedelta(days=1)) if not edition.local_state and tracks and not missing and not conflicts and not cover and art_result['status']=='unavailable' else None)
        relocation=job.result.get('relocation',{})
        outcomes={};profile_errors={};checks={}
        for i,profile in enumerate(profiles):
            if refresh_only:
                pub=Publication.objects.filter(edition=edition,profile=profile).first()
                if not pub:
                    outcomes[profile.name]='unavailable'
                    profile_errors[profile.name]='No recorded publication for this profile'
                    continue
            else:pub,_=Publication.objects.get_or_create(edition=edition,profile=profile)
            queue.checkpoint(job,'publishing_'+profile.name,round(100*i/max(1,len(profiles))),{**request_context,'profiles':outcomes,'profile_errors':profile_errors,'profile_checks':checks,'relocation':relocation,'artwork':art_result})
            pending=FileOperation.objects.filter(job=job,state='pending',details__profile=profile.name).first()
            check={}
            if tracks and not missing and not conflicts and not pending:
                check=profile_summary(profile.name,tracks,selected)
                checks[profile.name]=check
            pub.details={**pub.details,'profile_check':check}
            if pending:
                root=retention.role_root(config,'share')
                recorded=Path(pending.destination)
                if not recorded.is_absolute() or not recorded.is_relative_to(root):
                    raise ValueError('Recorded publication is outside configured share root')
                dest=recorded_directory(root,str(recorded),profile.name)
                previous=recorded_directory(root,pending.details.get('old_directory',str(dest)),profile.name)
                with destination_locks(dest,previous):
                    complete_intent(job,pub,pending,dest,config)
                try:changed_path=str(dest)!=str(root/album_relative(edition,profile.name,config))
                except ValueError:changed_path=True
                if changed_path:Edition.objects.filter(pk=edition.pk).update(publication_dirty=True)
            elif FileOperation.objects.filter(job=job,state='conflict',details__profile=profile.name).exists():
                state(pub,'conflict',error='Recorded destination conflict; resolve and retry from job details')
            elif not tracks or missing or conflicts:
                state(pub,'incomplete',missing=missing,conflicts=conflicts,source_issues=issues)
            elif check['blocked']:
                state(pub,'incompatible',error=check['error'])
            else:
                try:
                    profile_run(job,pub,tracks,selected,config,cover,refresh_only=refresh_only)
                except Exception as exc:
                    state(pub,'failed',error=str(exc)[:2000])
                    outcomes[profile.name]=pub.state
                    profile_errors[profile.name]=pub.details['error']
                    queue.checkpoint(job,'publishing_'+profile.name,round(100*i/max(1,len(profiles))),
                        {**request_context,'profiles':outcomes,'profile_errors':profile_errors,'profile_checks':checks,'relocation':relocation,'artwork':art_result})
                    raise
            outcomes[profile.name]=pub.state
            if pub.details.get('error'):profile_errors[profile.name]=pub.details['error']
        with transaction.atomic():
            row=queue.owned(job)
            if refresh_only:
                for name in refresh_profiles:
                    if name not in outcomes:
                        outcomes[name]='not_enabled';profile_errors[name]='Profile is no longer enabled'
            blocked=any(v in ('conflict','upgrade_pending','failed') for v in outcomes.values()) or (refresh_only and any(v!='published' for v in outcomes.values()))
            row.step='publication_blocked' if blocked else 'publication_incomplete' if not tracks or missing or conflicts else 'publication_complete' if 'published' in outcomes.values() else 'publication_evaluated'
            if refresh_only:row.step='share_metadata_blocked' if blocked else 'share_metadata_updated'
            row.progress=100
            row.result={**request_context,'profiles':outcomes,'profile_errors':profile_errors,'profile_checks':checks,'relocation':relocation,'artwork':art_result}
            queue.finish_locked(row,'blocked' if blocked else 'succeeded')
