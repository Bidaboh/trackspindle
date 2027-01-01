"""Explicit cleanup of verified recovery copies, never raw or unknown music."""
import fcntl
import hashlib
import os
import stat
from contextlib import contextmanager
from pathlib import Path

from django.db import transaction
from django.utils import timezone
from . import retention
from .discovery import checked_path, observation_matches, path_key, signature, portable_signature
from .models import Event, FileOperation, Job, Location, MetadataCopy, Review


def _same_entry(parent, name, expected):
    current = retention.entry_info(parent, name)
    if (current is None or stat.S_IFMT(current.st_mode) != stat.S_IFMT(expected.st_mode)
            or signature(current) != signature(expected)):
        raise ValueError('Recovery entry changed. Stop and inspect the remaining contents.')


@contextmanager
def _verified_file(parent, name, sha, expected):
    """Keep the exact verified file open through the last name check."""
    if not stat.S_ISREG(expected.st_mode):
        raise ValueError('Not a regular recovery file')
    _same_entry(parent, name, expected)
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(name, flags, dir_fd=parent), 'rb') as stream:
        if (signature(os.fstat(stream.fileno())) != signature(expected)
                or hashlib.file_digest(stream, 'sha256').hexdigest() != sha):
            raise ValueError('Recovery file differs from the recorded bytes')
        _same_entry(parent, name, expected)
        yield


def metadata_entry(parent, path, record):
    """Match an original private stage, including its parent, without following links."""
    with retention.open_directory(path.parent) as current:
        directory = os.fstat(parent)
        if (record.get('stage_parent') != directory.st_ino
                or not os.path.samestat(directory, os.fstat(current))
                or path.name != record.get('relative')):
            raise ValueError('Original metadata stage parent unavailable or changed. Preserve this copy.')
    info = retention.entry_info(parent, path.name)
    if info is not None and (not stat.S_ISREG(info.st_mode)
            or record.get('stage_signature') != portable_signature(info)):
        raise ValueError('Original metadata stage identity unavailable or changed. Preserve this copy.')
    return info


@contextmanager
def verified_metadata(path, record, sha):
    """Pin parent and original file through the digest and caller's last check."""
    with retention.open_directory(path.parent) as parent:
        info = metadata_entry(parent, path, record)
        if info is None:
            yield parent, None
            return
        with _verified_file(parent, path.name, sha, info):
            confirm_metadata(parent, path, record, info)
            yield parent, info


def confirm_metadata(parent, path, record, expected):
    current = metadata_entry(parent, path, record)
    if (not current or not os.path.samestat(current, expected)
            or current.st_ctime_ns != expected.st_ctime_ns):
        raise ValueError('Metadata stage changed during verification.')


def unlink_metadata(path, record, sha, before_remove=None):
    with verified_metadata(path, record, sha) as (parent, info):
        if info is None:
            return
        if before_remove:
            before_remove(path)
        confirm_metadata(parent, path, record, info)
        os.unlink(path.name, dir_fd=parent)
        os.fsync(parent)


def _hold_owner(location, path):
    # Retries may share one hold. An earlier resolved case cannot release
    # one still referenced by a dismissed, active or otherwise unresolved case.
    references = Review.objects.filter(held_location=location)
    if references.exclude(state='resolved').exists():
        raise ValueError('A review may still need this held audio')
    jobs = list(references.values_list('job_id', flat=True).distinct()[:2])
    if len(jobs) != 1:
        raise ValueError('The resolved hold does not identify one source job')
    job = Job.objects.filter(pk=jobs[0], kind='raw', state='succeeded').first()
    if (not job or not job.result.get('track_id') or job.result.get('asset_id') != str(location.asset_id)
            or (job.result.get('analysis') or {}).get('sha256', location.asset.sha256) != location.asset.sha256):
        raise ValueError('A completed source job and matching placement are required')
    # Hold rows do not carry the managed flag. Require the actual no-replace
    # install receipt, not just matching bytes at an expected pathname.
    receipt = FileOperation.objects.filter(
        job=job, state='done', resource_key=location.path_key, destination=str(path),
        expected_sha256=location.asset.sha256, details__role='hold', details__root=location.root,
        details__relative=location.relative_path, details__asset=str(location.asset_id),
        details__manager_installed=True).order_by('-created_at').first()
    if not receipt:
        raise ValueError('Hold installation cannot be established. Keep the file for inspection.')
    return job, receipt.details


def _hold_successor(job, location, config):
    """Prove a current permanent source on this job's placement, independent of raw and staging."""
    from . import metadata
    track = job.result['track_id']
    # Match processing.source_for or the job's own verified metadata.resolve
    # output. A copy for another track or an unrelated tag revision cannot count.
    allowed = {str(location.asset_id): location.asset.sha256}
    for role in ('pre-share', 'jellyfin'):
        record = metadata.record_for(job, role)
        if (record and record.get('asset') and record.get('sha256')
                and record.get('source_asset', job.result['asset_id']) == job.result['asset_id']
                and record.get('track', track) == track
                and MetadataCopy.objects.filter(source_id=location.asset_id,
                                                output_id=record['asset'], track_id=track).exists()):
            allowed[record['asset']] = record['sha256']
    copies = Location.objects.filter(track_id=track, asset_id__in=allowed,
        role__in=['pre-share', 'jellyfin'], present=True).select_related('asset')
    for copy in copies.iterator():
        if (copy.asset.sha256 != allowed[str(copy.asset_id)]
                or any(part.startswith('.') for part in Path(copy.relative_path).parts)):
            continue
        try:
            candidate = checked_path(copy, config)
            with retention.open_directory(candidate.parent) as parent:
                info = retention.entry_info(parent, candidate.name)
                if not info or not observation_matches(info, copy.signature, copy.portable_signature):
                    continue
                with _verified_file(parent, candidate.name, copy.asset.sha256, info):
                    return candidate, info
        except (OSError, ValueError):
            continue
    raise ValueError('No verified permanent source for this job. Hold retained.')


def remove_hold(location,config,actor,*,before_remove=None):
    if not config['MEDIA_WRITE_ENABLED']:
        raise ValueError('Media writes are disabled')
    root=retention.role_root(config,'hold')
    if (location.role != 'hold' or not location.present or location.root != str(root)
            or Path(location.relative_path).parts[:1] != ('.review-hold',) or not location.asset_id
            or location.path_key != path_key('hold', root, location.relative_path)):
        raise ValueError('Not a managed review hold')
    path=retention.safe_path(root,location.relative_path)
    with retention.resource_lock('native-destination:'+str(path)), retention.open_directory(path.parent) as parent:
        fcntl.flock(parent, fcntl.LOCK_EX | fcntl.LOCK_NB)
        job, receipt = _hold_owner(location, path)
        successor, successor_info = _hold_successor(job, location, config)
        info = retention.entry_info(parent, path.name)
        if info is not None:
            if (not observation_matches(info, location.signature, location.portable_signature)
                    or not observation_matches(info, receipt.get('installed_signature'),
                                               receipt.get('installed_portable_signature', ''))):
                raise ValueError('Held file no longer matches its installation')
            with _verified_file(parent, path.name, location.asset.sha256, info):
                if Review.objects.filter(held_location=location).exclude(state='resolved', job=job).exists():
                    raise ValueError('Review references changed. Hold retained.')
                with retention.open_directory(successor.parent) as other:
                    _same_entry(other, successor.name, successor_info)
                if before_remove:
                    before_remove(path)
                if not os.path.samestat(os.fstat(parent), path.parent.lstat()):
                    raise ValueError('Hold directory changed')
                _same_entry(parent, path.name, info)
                os.unlink(path.name, dir_fd=parent)
                os.fsync(parent)
        with transaction.atomic():
            if not Location.objects.filter(pk=location.pk, present=True, generation=location.generation,
                    path_key=location.path_key, asset_id=location.asset_id, signature=location.signature).update(present=False):
                raise ValueError('Hold record changed. Inspect the file and cleanup history.')
            Event.objects.create(kind='review_hold_cleanup',message='Resolved hold released; permanent copy verified',data={'location':str(location.pk),'actor':actor})

def _exact(path,sha):
    return not path.is_symlink() and path.is_file() and retention.digest(path)==sha

def _managed(root,value):
    path=Path(value)
    if not path.is_absolute() or not path.is_relative_to(root):
        raise ValueError('Recovery path outside configured role')
    return retention.safe_path(root,str(path.relative_to(root)))

def _archive_update(op, **changes):
    """Commit the exact attempt before unlink. Never advance a stale operation."""
    details = {**op.details, **changes}
    now = timezone.now()
    if not FileOperation.objects.filter(pk=op.pk, state='done', job_id=op.job_id,
            resource_key=op.resource_key, source=op.source, destination=op.destination,
            expected_sha256=op.expected_sha256, details=op.details, updated_at=op.updated_at).update(
            details=details, updated_at=now):
        raise ValueError('Archive operation changed. Inspect the remaining copies.')
    op.details, op.updated_at = details, now


def _stage_available(event):
    from django.db.models import Q
    path = event.details['stage']
    if (not Job.objects.filter(pk=event.details['job'], kind='publish').exclude(
            state__in=['queued','running']).exists()
            or FileOperation.objects.filter(state__in=['pending','conflict']).filter(
                Q(source=path) | Q(destination=path) | Q(details__stage=path)).exists()):
        raise ValueError('The publication stage is active or its original job is unavailable.')


def _returned_stage(event):
    """Follow the cancelled operation back to the immutable original stage receipt."""
    from . import publication
    data = event.details
    ref = data['stage_return']
    if not isinstance(ref, dict) or not ref.get('operation') or not ref.get('binding'):
        raise ValueError('Missing returned stage reference.')
    op = FileOperation.objects.filter(pk=ref['operation'], state='cancelled', job_id=data['job'],
            source=data['stage'], details__stage=data['stage'], details__manifest=data['manifest'],
            expected_sha256=publication.manifest_hash(data['manifest'])).first()
    if not op:
        raise ValueError('The original withdrawal is unavailable. Preserve the stage.')
    stage, dest = Path(op.source), Path(op.destination)
    publication.move_evidence(op, 'withdraw', dest, stage, data['manifest'])
    arrival = publication.move_arrival(op, 'withdraw')
    install = publication.move_arrival(op, 'install')
    original = data.get('stage_receipt')
    if (not arrival or arrival['binding'] != ref['binding']
            or arrival['departure'] != (install['receipt'] if install else original)
            or (install and install['departure'] != original)):
        raise ValueError('Returned stage differs from its original move history.')
    return arrival


def _stage_progress(event, progress, *, finished=False):
    """Compare and advance only the exact reviewed journal. The next unlink waits for commit."""
    from .models import MaintenanceEvent
    _stage_available(event)
    if 'stage_return' in event.details:
        _returned_stage(event)
    now = timezone.now()
    details = {**event.details, 'stage_cleanup': progress}
    state = 'cleaned' if finished else event.state
    if not MaintenanceEvent.objects.filter(pk=event.pk, kind='publication_stage', state=event.state,
            updated_at=event.updated_at, details=event.details).update(details=details, state=state, updated_at=now):
        raise ValueError('Publication stage history changed. Review the remaining files.')
    event.details, event.state, event.updated_at = details, state, now


def _remove_manifest(path, manifest, before_remove, *, archive_op=None, stage_event=None):
    """Resume an archive or stage from a durable, ordered deletion attempt.

    Directory locks coordinate cooperating writers. Filesystem changes from
    other writers cannot be excluded atomically by a portable unlink call.
    """
    expected = {}
    for item in manifest:
        name = item['name']
        if not name or Path(name).name != name or name in ('.', '..') or name in expected:
            raise ValueError('Invalid recovery manifest')
        expected[name] = item['sha256']
    names = list(expected)
    progress = None
    index = 0
    arrival = None
    if archive_op is not None:
        from .publication import move_arrival
        arrival = move_arrival(archive_op, 'archive')
        evidence = archive_op.details['archive_evidence']
        if arrival:
            evidence = {**evidence, **arrival['identity'], 'arrival': arrival['binding']}
        if 'archive_cleanup' in archive_op.details:
            progress = archive_op.details['archive_cleanup']
            if (not isinstance(progress, dict) or progress.get('version') != 1
                    or progress.get('move') != evidence or type(progress.get('index')) is not int
                    or not 0 <= progress['index'] <= len(names)
                    or not isinstance(progress.get('signatures'), dict)
                    or progress['signatures'].keys() != expected.keys()):
                raise ValueError('Incomplete archive cleanup history. Preserve the remaining copies.')
            index = progress['index']
    else:
        from .publication import manifest_hash
        stage_receipt = stage_event.details.get('stage_receipt')
        if (not isinstance(stage_receipt, dict) or not isinstance(stage_receipt.get('files'), dict)
                or type(stage_receipt.get('parent')) is not int or type(stage_receipt.get('inode')) is not int):
            raise ValueError('Original publication stage receipt unavailable. Inspect before cleanup.')
        evidence = manifest_hash([stage_receipt, manifest])
        if 'stage_return' in stage_event.details:
            arrival = _returned_stage(stage_event)
            stage_receipt = arrival['receipt']
            evidence = manifest_hash([evidence, arrival['binding']])
        if 'stage_cleanup' in stage_event.details:
            progress = stage_event.details['stage_cleanup']
            if (not isinstance(progress, dict) or progress.get('version') != 1
                    or progress.get('evidence') != evidence or progress.get('names') != names
                    or type(progress.get('index')) is not int or not 0 <= progress['index'] <= len(names)):
                raise ValueError('Incomplete publication stage cleanup history. Preserve the remaining copies.')
            index = progress['index']
    with retention.resource_lock('native-destination:' + str(path)), retention.open_directory(path.parent) as parent:
        fcntl.flock(parent, fcntl.LOCK_EX | fcntl.LOCK_NB)
        directory = retention.entry_info(parent, path.name)
        if arrival and arrival['receipt']['parent'] != os.fstat(parent).st_ino:
            raise ValueError('Moved recovery directory parent changed. Preserve it.')
        if archive_op is None and (stage_receipt['parent'] != os.fstat(parent).st_ino
                or directory is not None and stage_receipt['inode'] != directory.st_ino):
            raise ValueError('Original stage directory identity unavailable or changed. Preserve it.')
        if directory is None:
            if not progress or index != len(names):
                raise ValueError('Recovery directory missing without a recorded directory removal.')
            os.fsync(parent)
            return
        if archive_op is not None and evidence['inode'] != directory.st_ino:
            raise ValueError('Recovery directory differs from the recorded move')
        if not stat.S_ISDIR(directory.st_mode):
            raise ValueError('Unsafe recovery directory')
        with retention.open_directory(path) as fd:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

            def check_directory(previous):
                if (not os.path.samestat(os.fstat(parent), path.parent.lstat())
                        or signature(os.fstat(fd)) != signature(previous)):
                    raise ValueError('Recovery directory changed. Inspect the remaining contents.')
                _same_entry(parent, path.name, previous)

            check_directory(directory)
            existing = set(os.listdir(fd))
            if archive_op is not None or progress or arrival:
                # Only the last attempted entry may have vanished between
                # unlink and recording the next attempt. A restored journal
                # further behind the disk must stop for inspection.
                if progress and index < len(names) and names[index] not in existing:
                    index += 1
                    os.fsync(fd)
                elif directory.st_mtime_ns != (progress or (arrival['identity'] if arrival else evidence)).get('mtime_ns'):
                    raise ValueError('Recovery directory changed since its last recorded observation.')
                if (archive_op is not None and not names) or existing != set(names[index:]):
                    raise ValueError('Recovery contents differ from the recorded cleanup progress.')
            else:
                # A legacy cleanup could have removed a prefix in manifest order
                # without recording progress, including all files in the stage.
                index = len(names) - len(existing)
                if index < 0 or existing != set(names[index:]):
                    raise ValueError('Incomplete or unknown stage contents. Inspect before cleanup.')
            # Check the entire remaining set before removing any entry. A
            # later listing can only veto removal, never authorize a new name.
            approved = {}
            for name, sha in expected.items():
                if name not in existing:
                    continue
                info = retention.entry_info(fd, name)
                if info is None:
                    raise ValueError('Recovery file disappeared during inspection')
                if archive_op is None and stage_receipt.get('files', {}).get(name) != portable_signature(info):
                    raise ValueError('Staged file differs from the recorded installation. Preserve it.')
                if arrival and arrival['receipt']['files'][name] != portable_signature(info):
                    raise ValueError('Recovery entry differs from the verified move arrival.')
                if archive_op is not None and progress and progress['signatures'][name] != portable_signature(info):
                    raise ValueError('A remaining archive entry differs from its approved identity.')
                with _verified_file(fd, name, sha, info):
                    approved[name] = info
            if set(os.listdir(fd)) != existing:
                raise ValueError('Recovery contents changed during inspection')

            def record_attempt(position, entry):
                if archive_op is not None:
                    _archive_update(archive_op, archive_cleanup={
                        **progress, 'index':position, 'mtime_ns':directory.st_mtime_ns})
                if before_remove:
                    before_remove(entry)
                if stage_event is not None:
                    _stage_progress(stage_event, {'version':1, 'evidence':evidence, 'names':names,
                        'index':position, 'mtime_ns':directory.st_mtime_ns})

            if archive_op is not None and not progress:
                progress = {'version':1, 'move':evidence,
                            'signatures':{name:portable_signature(info) for name,info in approved.items()}}
            for position, (name, info) in enumerate(approved.items(), start=index):
                check_directory(directory)
                with _verified_file(fd, name, expected[name], info):
                    record_attempt(position, path / name)
                    check_directory(directory)
                    _same_entry(fd, name, info)
                    os.unlink(name, dir_fd=fd)
                os.fsync(fd)
                directory = os.fstat(fd)
            os.fsync(fd)
            if os.listdir(fd):
                raise ValueError('Unexpected recovery entries remain. Inspect the directory.')
            record_attempt(len(names), path)
            check_directory(directory)
            os.rmdir(path.name, dir_fd=parent)
            os.fsync(parent)


def remove_archive(op,config,actor,*,before_remove=None):
    """Remove only a recorded former version after proving current successor bytes.
    A retry must agree with the last durable deletion attempt. History remains."""
    from .models import AudioAsset, Publication
    from . import upgrades, publication, metadata
    if not config['MEDIA_WRITE_ENABLED'] or op.state!='done':
        raise ValueError('Completed operation and writable media required')
    d=op.details
    if d.get('archive_cleaned'):
        return
    if d.get('install_phase') == 'verified_no_change':
        raise ValueError('This publication made no archive. No files can be released.')
    if d.get('kind')=='track_upgrade':
        root=retention.role_root(config,d['role'])
        dest,previous,stage,archive=upgrades.intent_paths(op,config)
        upgrades.require_completed_moves(op, dest, previous, stage, archive)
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
        attempt = {'version':1, 'move':d['file_archive']}
        if 'file_archive_arrival' in d:
            attempt['arrival'] = d['file_archive_arrival']
        if 'archive_cleanup' in d and d['archive_cleanup'] != attempt:
            raise ValueError('Track cleanup history differs from the recorded move.')
        with publication.destination_locks(archive), retention.open_directory(archive.parent) as parent:
            fcntl.flock(parent, fcntl.LOCK_EX | fcntl.LOCK_NB)
            info = retention.entry_info(parent, archive.name)
            if info is None:
                if 'archive_cleanup' not in d:
                    raise ValueError('Track archive missing without a recorded removal.')
                os.fsync(parent)
            else:
                if upgrades.arrival_signature(op,'archive') != portable_signature(info):
                    raise ValueError('Archive differs from the recorded track move')
                with _verified_file(parent, archive.name, d['old_sha'], info):
                    _archive_update(op, archive_cleanup=attempt)
                    if before_remove:
                        before_remove(archive)
                    if not os.path.samestat(os.fstat(parent), archive.parent.lstat()):
                        raise ValueError('Archive directory changed')
                    _same_entry(parent, archive.name, info)
                    os.unlink(archive.name, dir_fd=parent)
                    os.fsync(parent)
    elif d.get('old_manifest') and d.get('archive'):
        if d.get('install_phase') != 'registration' or d.get('manager_installed') is not True:
            raise ValueError('No completed album replacement. Preserve the archive for inspection.')
        root=retention.role_root(config,'share')
        dest=publication.recorded_directory(root,op.destination,d['profile'])
        previous=publication.recorded_directory(root,d.get('old_directory',str(dest)),d['profile'])
        stage=_managed(root,d['stage'])
        archive=publication.album_journal(op, root, stage, dest, previous)
        pub=Publication.objects.filter(edition_id=op.job.edition_id,profile_id=d['profile'],state='published').first()
        if not pub or not pub.details.get('manifest') or not pub.details.get('directory'):
            raise ValueError('No current managed publication. External verification cannot release an archive.')
        latest=pub.details['manifest']
        current=publication.recorded_directory(root,pub.details['directory'],d['profile'])
        if (current==archive or publication.publication_path_intents(root, current).exists()
                or publication.ownership_issue(pub,root,current,latest)):
            raise ValueError('The current album lacks verified management evidence. Archive preserved.')
        verified = publication._verified_album(current, latest)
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
        # Check the full selection after the long archive read. Later unlinks
        # can legitimately change ctime on shared tracks and the folder cover.
        installed = {item.get('track'): item['name'] for item in latest}
        successors = {item['name']: installed.get(item.get('track')) for item in d['old_manifest']}
        first = True

        def guard_successor(path):
            nonlocal first
            if (not Publication.objects.filter(pk=pub.pk,state='published',updated_at=pub.updated_at).exists()
                    or publication.publication_path_intents(root,current).exists()):
                raise ValueError('Successor changed during cleanup. Remaining archive preserved.')
            if first:
                publication._require_snapshot(current, verified)
                first = False
            elif path != archive and (name := successors[path.name]):
                with retention.open_directory(current) as fd:
                    info = retention.entry_info(fd,name)
                    if (not os.path.samestat(verified[1],os.fstat(fd)) or not info
                            or not stat.S_ISREG(info.st_mode) or signature(info)!=signature(verified[2][name])):
                        raise ValueError('Successor entry changed. Remaining archive preserved.')
            if before_remove:
                before_remove(path)
        _remove_manifest(archive, d['old_manifest'], guard_successor, archive_op=op)
    else:
        raise ValueError('Operation has no managed recovery archive')
    with transaction.atomic():
        _archive_update(op, archive_cleaned=True)
        Event.objects.create(job_id=op.job_id,kind='archive_cleanup',message='Verified successor; managed recovery copy released',data={'operation':str(op.pk),'actor':actor})

def remove_stage(event,config,actor,*,before_remove=None):
    """Only delete known completed outputs; unrecorded bytes are never guessed."""
    if not config['MEDIA_WRITE_ENABLED'] or event.kind!='publication_stage' or event.state not in ('staging','abandoned'):
        raise ValueError('No abandoned managed staging directory')
    d=event.details
    root=retention.role_root(config,'share')
    stage=_managed(root,d['stage'])
    if not stage.name.startswith('.mm-publish-'+d['job']+'-'):
        raise ValueError('Invalid staging directory name')
    _stage_available(event)
    _remove_manifest(stage, d.get('manifest', []), before_remove, stage_event=event)
    with transaction.atomic():
        _stage_progress(event, event.details['stage_cleanup'], finished=True)
        Event.objects.create(job_id=d['job'],kind='staging_cleanup',message='Managed abandoned staging released',
                             data={'actor':actor,'maintenance':event.pk})


def _require_metadata_candidate(event):
    from .bulk_cleanup import candidates
    if not candidates('metadata').filter(pk=event.pk, state=event.state, details=event.details).exists():
        raise ValueError('Metadata stage is active, changed or lacks original evidence. Preserve it for inspection.')


def _finish_metadata_cleanup(event, job, actor, basis):
    from .models import MaintenanceEvent
    prior = event.state
    details = {**event.details, 'cleanup_basis': basis, 'cleanup_from': prior}
    with transaction.atomic():
        if not MaintenanceEvent.objects.filter(pk=event.pk, kind='metadata_stage',
                state=prior, details=event.details).update(state='cleaned', details=details, updated_at=timezone.now()):
            raise ValueError('Metadata journal changed. Inspect the cleanup result.')
        Event.objects.create(job=job, kind='metadata_stage_cleanup',
            message='Verified redundant metadata stage released',
            data={'actor': actor, 'maintenance': event.pk, 'from': prior, 'basis': basis})
    event.state, event.details = 'cleaned', details


def remove_abandoned_original_stage(event,job,config,actor,*,before_remove=None):
    """A detached interrupted copy can only match an independent, still-present original."""
    from . import metadata
    from .models import AudioAsset
    from django.db.models import Q
    d = event.details
    path = metadata.stage_path(config, d)
    original = AudioAsset.objects.filter(pk=d['source_asset']).first()
    if original is None:
        raise ValueError('Recorded original audio asset is missing')
    candidates = Location.objects.filter(asset=original, present=True).filter(
        Q(pk=job.location_id) | Q(role='hold', review__job=job)
        | Q(role__in=['pre-share','jellyfin'], track_id=d['track'])).distinct()
    with verified_metadata(path, d, original.sha256) as (parent, info):
        for candidate in candidates.iterator():
            try:
                source = checked_path(candidate, config)
                if source == path:
                    continue
                with retention.open_directory(source.parent) as directory:
                    proof = retention.entry_info(directory, source.name)
                    if (not proof or (info and os.path.samestat(info, proof))
                            or not observation_matches(proof, candidate.signature, candidate.portable_signature)):
                        continue
                    with _verified_file(directory, source.name, original.sha256, proof):
                        if not os.path.samestat(os.fstat(directory), source.parent.lstat()):
                            continue
            except (OSError, ValueError):
                continue
            break
        else:
            raise ValueError('No independent verified original remains. Preserve the stage.')
        _require_metadata_candidate(event)
        if info is not None:
            if before_remove:
                before_remove(path)
            current = checked_path(candidate, config).lstat()
            if signature(current) != signature(proof) or proof.st_ctime_ns != current.st_ctime_ns:
                raise ValueError('Original copy changed. Preserve the stage.')
            confirm_metadata(parent, path, d, info)
            os.unlink(path.name, dir_fd=parent)
            os.fsync(parent)
        elif metadata_entry(parent, path, d) is not None:
            raise ValueError('Metadata stage appeared during inspection.')
    _finish_metadata_cleanup(event, job, actor, 'exact_original_copy')


def remove_metadata_stage(event,config,actor,*,before_remove=None):
    """Explicit release of redundant verified staging only; never guess bytes."""
    from . import metadata
    from .models import AudioAsset
    if not config['MEDIA_WRITE_ENABLED'] or event.kind != 'metadata_stage':
        raise ValueError('Metadata cleanup is unavailable.')
    _require_metadata_candidate(event)
    d=event.details
    job=Job.objects.filter(pk=d['job']).first()
    if job is None:
        raise ValueError('Recorded metadata job is missing')
    if not d.get('sha256') or not d.get('asset') or not d.get('track') or not d.get('source_asset'):
        return remove_abandoned_original_stage(event,job,config,actor,before_remove=before_remove)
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
    def authorize(stage):
        _require_metadata_candidate(event)
        if before_remove:
            before_remove(stage)
    unlink_metadata(path, d, output.sha256, authorize)
    _finish_metadata_cleanup(event, job, actor, 'verified_equivalent')
