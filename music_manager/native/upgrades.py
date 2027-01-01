"""Conservative known-track replacement; journal before any visible change."""
import os
import errno
import hashlib
import stat
import uuid
from pathlib import Path
from django.db import transaction
from django.utils import timezone
from . import retention, queue, naming
from .discovery import checked_path, observation_matches, path_key, signature, portable_signature
from .models import AudioAsset, FileOperation, Location, Edition, Event

def eligible_lossless(asset):
    # Historical GENUINE assets already have a validated eligibility projection.
    # New INCONCLUSIVE assets must have passed a real scan and precision checks.
    q=asset.quality
    lossless=q.get('lossless',{})
    return (not q.get('publication_derivative') and lossless.get('album_eligible') is True
            and (q.get('pcm_precision') or {}).get('status')!='ANALYSIS_FAILED'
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


def confirmed_lossy_rank(asset):
    """Accept only stream-derived ranks on both sides of a playback comparison.

    Older AAC and Vorbis observations could be marked non-estimated after
    reading arbitrary tags. Preserve that evidence without acting on it.
    """
    family = asset.quality.get('audio', {}).get('format_family')
    evidence = asset.quality.get('quality') or {}
    if evidence.get('estimated') is not False or not positive(evidence.get('rank')):
        return False
    method = evidence.get('method')
    if family == 'mp3':
        return method in ('confirmed_cbr', 'confirmed_cbr_low_bitrate', 'encoder_settings')
    if family == 'aac':
        return method == 'aac_stream_vbr'
    if family == 'ogg':
        return method == 'vorbis_stream_quality'
    return False


def matched_lossy_quality(new, old):
    """Quality parity is not audio identity or permission to clean up."""
    if not (lossy(new) and lossy(old)):
        return False
    a,b = new.technical,old.technical
    q,r = new.quality['quality'],old.quality['quality']
    return bool(a.get('codec') and a['codec']==b.get('codec')
                and confirmed_lossy_rank(new) and confirmed_lossy_rank(old)
                and q['rank']==r['rank']
                and all(positive(a.get(k)) and a[k]==b.get(k)
                        for k in ('sample_rate','channels','bitrate','duration_ms')))


def quality_summary(asset):
    technical = asset.technical
    quality = asset.quality.get('quality') or {}
    return dict(codec=str(technical.get('codec') or '')[:32],
                estimated=not confirmed_lossy_rank(asset) if lossy(asset) else quality.get('estimated'),
                rank=quality.get('rank'),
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
    if not (confirmed_lossy_rank(new) and confirmed_lossy_rank(old)):
        return False,'Estimated or unconfirmed quality cannot establish an upgrade'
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


def previous_layout(track,old):
    details=FileOperation.objects.filter(resource_key=old.path_key,state='done',
        expected_sha256=old.asset.sha256,details__track=str(track.pk)).order_by('-created_at').values_list('details',flat=True).first()
    return retention.recorded_layout(track,old.relative_path,details or {})


@transaction.atomic
def plan(job,old,source,asset,role,relative,config,track,metadata_only=False,*,layout=None):
    from .placement_proof import require_uncontested
    queue.owned(job)
    require_uncontested(track.pk, asset.pk, old.asset_id, job.result.get('asset_id'))
    if not old.managed or old.track_id!=track.pk or not old.present or not old.asset_id:
        raise ValueError('Previous path is not an explicitly manager-installed current track')
    naming.require_discoverable(relative,config)
    if Path(relative)!=Path(old.relative_path).with_suffix(Path(relative).suffix):
        raise ValueError('A track upgrade cannot change the managed folder or basename')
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
        details={'kind':'track_upgrade','file_move_version':1,'role':role,'root':str(root),'relative':relative,'track':str(track.pk),
                 'layout':layout or previous_layout(track,old),'placement':retention.placement(track),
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


def _verified_file(parent, name, sha):
    before = retention.entry_info(parent, name)
    if not before or not stat.S_ISREG(before.st_mode):
        raise ValueError('Expected an ordinary file for the recorded move')
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(name, flags, dir_fd=parent), 'rb') as source:
        if (not os.path.samestat(before, os.fstat(source.fileno()))
                or hashlib.file_digest(source, 'sha256').hexdigest() != sha):
            raise ValueError('File identity or bytes changed during a track move')
        after = retention.entry_info(parent, name)
        if not after or signature(before) != signature(after) or before.st_ctime_ns != after.st_ctime_ns:
            raise ValueError('File changed during a track move')
        return after


def _present(path):
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    return True


def _file_record(source, dest, sha, observation):
    return {'source': str(source), 'destination': str(dest),
            'signature': observation, 'sha256': sha}


def arrival_signature(op, phase):
    """A live rename can produce a separate target observation. Hardlinks cannot."""
    from .publication import manifest_hash
    key = 'file_' + phase
    evidence = op.details.get(key, {})
    record = op.details.get(key + '_arrival')
    if key + '_arrival' not in op.details:
        return evidence.get('signature')
    if (not isinstance(record,dict) or not evidence.get('signature')
            or not isinstance(record.get('signature'),str) or len(record['signature']) != 64
            or record.get('binding') != manifest_hash([str(op.pk),phase,evidence,record['signature']])):
        raise ValueError('Invalid track arrival receipt. Inspect the operation.')
    return record['signature']


def _archive_owner(previous):
    return [str(previous.pk),previous.generation,previous.signature,previous.portable_signature]


def _matches_departure(op, previous):
    if 'archive_owner' in op.details:
        return op.details['archive_owner'] == _archive_owner(previous)
    return previous.portable_signature == op.details['file_archive']['signature']


def _check_archived(op, archive, previous):
    if 'file_archive_arrival' not in op.details:
        _check_original(archive, previous)
    elif (not _matches_departure(op,previous)
            or portable_signature(archive.lstat()) != arrival_signature(op,'archive')):
        raise ValueError('Archive does not match the original managed observation.')


def refresh_restored_location(op):
    """Under the final cancellation lock, only rebind the original managed row."""
    previous = _previous(op,lock=True)
    restored = Path(previous.root) / previous.relative_path
    info = restored.lstat()
    if (not stat.S_ISREG(info.st_mode) or not _matches_departure(op,previous)
            or portable_signature(info) != arrival_signature(op,'restore')):
        raise ValueError('Restored track identity changed. Keep the operation open.')
    previous.signature,previous.portable_signature = signature(info),portable_signature(info)
    previous.generation += 1
    previous.save(update_fields=['signature','portable_signature','generation','updated_at'])


def _validate_moves(op, dest, old, stage, archive):
    """Version 0 is the unversioned journal. Never infer a missing leg from content."""
    d = op.details
    version = d.get('file_move_version', 0)
    if (type(version) is not int or version not in (0, 1)
            or d.get('kind') != 'track_upgrade' or d.get('role') not in ('pre-share', 'jellyfin')
            or op.resource_key != path_key(d['role'], d['root'], d['relative'])
            or dest != old.with_suffix(dest.suffix) or (d.get('metadata_only') and dest != old)
            or d['old_sha'] == op.expected_sha256):
        raise ValueError('Unknown or inconsistent track upgrade. Preserve the operation.')
    for leg, source, target, sha in (
        ('archive', old, archive, d['old_sha']),
        ('install', stage, dest, op.expected_sha256),
        ('restore', archive, old, d['old_sha']),
    ):
        key = 'file_' + leg
        arrival_signature(op,leg)
        if key in d:
            record = d[key]
            if (not isinstance(record, dict) or not record.get('signature')
                    or record != _file_record(source, target, sha, record['signature'])):
                raise ValueError('Recorded track move differs from this operation.')
    if 'file_stage' in d:
        record = d['file_stage']
        if (not isinstance(record, dict) or not record.get('source') or not record.get('signature')
                or record != _file_record(record['source'], stage, op.expected_sha256, record['signature'])
                or ('file_install' in d and record['signature'] != d['file_install']['signature'])):
            raise ValueError('Track staging and installation evidence disagree.')
    if 'file_restore' in d:
        phases = {'restore_prepared', 'restore_synced'}
        if not version:
            # Earlier interrupted two-name rollbacks recorded the reverse
            # link before advancing the archive phase.
            phases.add('archive_prepared')
        if d['file_restore']['signature'] != arrival_signature(op,'archive'):
            raise ValueError('Missing matching archive evidence for track restoration.')
    elif 'file_install' in d:
        phases = {'install_prepared', 'install_synced'}
    elif 'file_archive' in d:
        phases = {'archive_prepared', 'archive_synced'}
    else:
        phases = {None}
    if (d.get('install_phase') not in phases
            or ('file_install' in d and 'file_archive' not in d)
            or (version and 'file_archive' in d and 'file_stage' not in d)):
        raise ValueError('Incomplete track move history. Preserve all copies for inspection.')


def archive_matches(op, archive):
    d = op.details
    prior = Path(d['root']) / d['old_relative']
    return (same(archive, d['old_sha']) and d.get('file_archive') ==
            _file_record(prior, archive, d['old_sha'], d.get('file_archive',{}).get('signature'))
            and arrival_signature(op,'archive') == portable_signature(archive.lstat()))


def require_completed_moves(op, dest, old, stage, archive):
    _validate_moves(op, dest, old, stage, archive)
    if op.details.get('install_phase') != 'install_synced':
        raise ValueError('The track archive and installation are not both proven.')


def _previous(op, *, lock=False):
    d = op.details
    rows = Location.objects.select_related('asset', 'track')
    if lock:
        rows = rows.select_for_update(of=('self',))
    row = rows.filter(pk=d['old_location']).first()
    if (not row or not row.managed or not row.present or str(row.asset_id) != d['old_asset']
            or not row.asset_id or row.asset.sha256 != d['old_sha'] or str(row.track_id) != d['track']
            or row.generation != d.get('old_generation', row.generation)
            or row.root != d['root'] or row.role != d['role'] or row.relative_path != d['old_relative']
            or row.path_key != path_key(row.role, row.root, row.relative_path)):
        raise ValueError('Previous catalog ownership or observation changed.')
    return row


def _check_original(path, previous):
    if not observation_matches(path.lstat(), previous.signature, previous.portable_signature):
        raise ValueError('Previous track differs from the recorded managed file.')


def require_cancellable(op, dest, old, stage, archive):
    """Under destination locks, distinguish an unmoved original from a proven reverse move."""
    _require_current(op)
    _validate_moves(op, dest, old, stage, archive)
    previous = _previous(op)
    d = op.details
    if dest != old and _present(dest):
        raise ValueError('Replacement path occupied. Preserve both versions.')
    if 'file_install' in d:
        if (d.get('install_phase') == 'install_synced' or not same(stage, op.expected_sha256)
                or portable_signature(stage.lstat()) != d['file_install']['signature']):
            raise ValueError('Track installation may have started. Preserve the operation.')
    if _present(archive):
        if (d.get('install_phase') == 'restore_synced'
                or (_present(old) and d.get('install_phase') not in ('archive_prepared', 'restore_prepared'))):
            raise ValueError('Track names disagree with the completed move. Preserve both copies.')
        if not archive_matches(op, archive):
            raise ValueError('Previous track archive lacks a matching move record.')
        _check_archived(op, archive, previous)
    else:
        if 'file_archive' in d and 'file_restore' not in d and d.get('install_phase') != 'archive_prepared':
            raise ValueError('Recorded track archive is missing. Preserve the operation.')
        if not same(old, d['old_sha']):
            raise ValueError('Previous managed track is missing or changed.')
        if 'file_restore_arrival' in d:
            if (not _matches_departure(op,previous)
                    or portable_signature(old.lstat()) != arrival_signature(op,'restore')):
                raise ValueError('Restored identity changed.')
            return
        _check_original(old, previous)
        if 'file_archive' in d and portable_signature(old.lstat()) != d['file_archive']['signature']:
            raise ValueError('Original does not match the recorded archive move.')


def _require_current(op, *, lock=False):
    rows = FileOperation.objects
    if lock:
        rows = rows.select_for_update()
    if not rows.filter(pk=op.pk, job_id=op.job_id, state=op.state, resource_key=op.resource_key,
                       source=op.source, destination=op.destination, expected_sha256=op.expected_sha256,
                       updated_at=op.updated_at, details=op.details).exists():
        raise ValueError('Track upgrade changed. Inspect the current operation.')


def _prepare_stage(op, config, stage, source_override):
    from .publication import _record_move, sync
    d = op.details
    exists = _present(stage)
    record = d.get('file_stage') or d.get('file_install')
    if not exists and ('file_archive' in d or 'file_install' in d):
        raise ValueError('Upgrade stage missing after the first move was prepared.')
    if exists and not record and d.get('file_move_version'):
        raise ValueError('Occupied staging path without a recorded link.')
    if not exists or not record:
        # An older stage without a receipt needs the independent original
        # hardlink. A matching digest at the stage alone cannot authorize it.
        source = Path(record['source'] if record else (source_override or op.source))
        if source == stage:
            source = Path(op.source)
        parent = next((retention.role_root(config, r) for r in ('raw', 'pre-share', 'jellyfin')
                       if source.is_relative_to(retention.role_root(config, r))), None)
        if (source == stage or parent is None or retention.safe_path(parent, str(source.relative_to(parent))) != source
                or not same(source, op.expected_sha256)):
            raise ValueError('Upgrade source missing or changed.')
        original = source.lstat()
        from .metadata import require_stage_source
        require_stage_source(op.job, op, config, source, original)
        expected = _file_record(source, stage, op.expected_sha256, portable_signature(original))
        if (record and expected != record) or (exists and not os.path.samestat(original, stage.lstat())):
            raise ValueError('Cannot establish ownership of the staged track.')
        if not record:
            _record_move(op, file_stage=expected)
            record = expected
        if not exists:
            retention.require_claim(operation=op)
            _require_current(op)
            require_stage_source(op.job, op, config, source, original)
            if signature(source.lstat()) != signature(original):
                raise ValueError('Upgrade source changed before staging.')
            os.link(source, stage, follow_symlinks=False)
    with retention.open_directory(stage.parent) as parent:
        staged = _verified_file(parent, stage.name, op.expected_sha256)
    if portable_signature(staged) != record['signature']:
        raise ValueError('Staged track differs from its recorded identity or bytes.')
    sync(stage)
    sync(stage.parent, True)
    return staged


def _admit_archive(op, source, archive, staged):
    """Recheck the first move under the folder and path locks, after both hashes."""
    d = op.details
    root = Path(d['root'])
    role = d['role']
    dest = Path(op.destination)
    previous = _previous(op)
    track = previous.track
    if d.get('placement') != retention.placement(track):
        raise ValueError('Track placement changed or lacks an original receipt. Keep both copies.')
    if d.get('metadata_only'):
        # An explicit edit may cover several same-track copies. No new path is claimed.
        retention.check_album_folder(root, role, source.parent, track, {source})
    else:
        layout = retention.recorded_layout(track, d['old_relative'], d)
        retention.check_target(root, role, dest, track, layout, previous=source)
    current = retention.authorize_install(root, role, d['relative'], previous=d['old_relative'])
    target, old, stage, backup = intent_paths(op, current)
    if (target, old, backup) != (dest, source, archive):
        raise ValueError('Upgrade paths changed before archival.')
    if (FileOperation.objects.filter(resource_key__in=[op.resource_key, previous.path_key],
                                     state__in=['pending','conflict']).exclude(pk=op.pk).exists()
            or Location.objects.filter(path_key=op.resource_key).exclude(pk=previous.pk)
                .filter(present=True).exists()
            or Location.objects.filter(path_key=op.resource_key, track__isnull=False)
                .exclude(track_id=d['track']).exists()):
        raise ValueError('Upgrade paths now have competing operations or registrations.')
    latest = _previous(op)
    if retention.placement(latest.track) != d['placement']:
        raise ValueError('Track placement changed during upgrade admission.')
    _check_original(source, latest)
    info = stage.lstat()
    if (staged is None or not stat.S_ISREG(info.st_mode) or signature(info) != signature(staged)
            or info.st_ctime_ns != staged.st_ctime_ns or (dest != source and _present(dest))):
        raise ValueError('Stage or destination changed before archival. Keep both copies.')


def move_file(op, source, dest, sha, phase, *, previous=None, staged=None):
    """Journal the source observation before a no-replace move, including both-link recovery."""
    from .publication import _rename_exclusive, _record_move, manifest_hash
    from contextlib import ExitStack
    if (op.details.get('kind') != 'track_upgrade' or op.details.get('role') not in ('pre-share','jellyfin')
            or source == dest or phase not in ('archive', 'install', 'restore')):
        raise ValueError('Unexpected track move')
    key = 'file_' + phase
    evidence = op.details.get(key)
    with retention.open_directory(source.parent) as src, retention.open_directory(dest.parent) as dst, ExitStack() as pins:
        moved = False
        original = retention.entry_info(src, source.name)
        target = retention.entry_info(dst, dest.name)
        if original:
            original = _verified_file(src, source.name, sha)
            current = _file_record(source, dest, sha, portable_signature(original))
            if phase == 'archive' and (not previous or not observation_matches(
                    original, previous.signature, previous.portable_signature)):
                raise ValueError('Archive source no longer matches the managed track.')
            if phase == 'restore' and not archive_matches(op,source):
                raise ValueError('Restoration requires the original archive receipt.')
            if phase == 'install' and op.details.get('file_stage', current)['signature'] != current['signature']:
                raise ValueError('Installation source is not the recorded stage.')
            if evidence is None:
                if target is not None:
                    raise ValueError('Occupied track destination without a recorded move')
                owner = {'archive_owner':_archive_owner(previous)} if phase=='archive' else {}
                _record_move(op, **{key: current}, **owner, install_phase=phase + '_prepared')
                evidence = current
            elif evidence != current:
                raise ValueError('Track move no longer matches its recorded source')
            if target is None:
                if phase == 'archive':
                    if 'archive_owner' in op.details and not _matches_departure(op,previous):
                        raise ValueError('Original catalog observation changed before archival.')
                    _admit_archive(op, source, dest, staged)
                retention.require_claim(operation=op)
                _require_current(op)
                current_info = source.lstat()
                if (signature(original) != signature(current_info) or original.st_ctime_ns != current_info.st_ctime_ns
                        or not os.path.samestat(os.fstat(src), source.parent.lstat())
                        or not os.path.samestat(os.fstat(dst), dest.parent.lstat())):
                    raise ValueError('Track path changed before installation')
                pin = os.open(source.name,os.O_PATH | os.O_NOFOLLOW,dir_fd=src)
                pins.callback(os.close,pin)
                if not os.path.samestat(original,os.fstat(pin)):
                    raise ValueError('Track source changed before the rename.')
                code = _rename_exclusive(src, source.name, dst, dest.name)
                moved = code == 0
                if code in (errno.EINVAL, errno.EOPNOTSUPP, errno.ENOSYS):
                    os.link(source.name, dest.name, src_dir_fd=src, dst_dir_fd=dst, follow_symlinks=False)
                elif code:
                    raise OSError(code, os.strerror(code), str(dest))
        observed = _verified_file(dst, dest.name, sha)
        updates = {}
        expected = arrival_signature(op,phase)
        actual = portable_signature(observed)
        if not evidence or evidence != _file_record(source,dest,sha,evidence['signature']):
            raise ValueError('Track move evidence changed')
        if moved:
            held = os.fstat(pin)
            if (not os.path.samestat(os.fstat(src),source.parent.lstat())
                    or not os.path.samestat(os.fstat(dst),dest.parent.lstat())
                    or not (os.path.samestat(held,original) or os.path.samestat(held,observed))
                    or (not os.path.samestat(held,observed) and os.readlink(f'/proc/self/fd/{pin}') != str(dest))
                    or original.st_size != observed.st_size or original.st_mtime_ns != observed.st_mtime_ns
                    or key+'_arrival' in op.details):
                raise ValueError('Track rename lost its original identity.')
            if actual != expected or (phase=='restore' and 'file_archive_arrival' in op.details):
                updates[key+'_arrival'] = {'signature':actual,
                    'binding':manifest_hash([str(op.pk),phase,evidence,actual])}
        elif actual != expected:
            raise ValueError('Cannot prove the destination belongs to this track move')
        os.fsync(dst)
        remaining = retention.entry_info(src, source.name)
        if remaining:
            # The link is durable before the original name is released. A
            # crash between link and unlink can leave both names in place.
            retention.require_claim(operation=op)
            _require_current(op)
            remaining = retention.entry_info(src, source.name)
            if (moved or not original or not remaining or signature(remaining) != signature(original)
                    or not os.path.samestat(remaining, observed)
                    or not os.path.samestat(observed, dest.lstat())
                    or not os.path.samestat(os.fstat(src), source.parent.lstat())
                    or not os.path.samestat(os.fstat(dst), dest.parent.lstat())):
                raise ValueError('Ambiguous track move. Both names preserved.')
            os.unlink(source.name, dir_fd=src)
        os.fsync(src)
        if not os.path.samestat(observed, dest.lstat()):
            raise ValueError('Installed track changed before registration')
        _record_move(op, install_phase=phase + '_synced', **updates)


def execute(job,op,config,source_override=None):
    from .publication import destination_locks
    d=op.details;root=retention.role_root(config,d['role'])
    dest,oldpath,stage,archive=intent_paths(op,config)
    with retention.resource_lock('native-album-folder:'+str(dest.parent)),destination_locks(dest,oldpath,stage,archive):
        if op.job_id != job.pk or op.state != 'pending' or 'file_restore' in d:
            raise ValueError('Invalid or reversing track operation. Inspect before retrying.')
        from .placement_proof import require_uncontested
        require_uncontested(d['track'], d['asset'], d['old_asset'], job.result.get('asset_id'))
        _require_current(op)
        _validate_moves(op, dest, oldpath, stage, archive)
        previous = _previous(op)
        if Location.objects.filter(path_key=op.resource_key,track__isnull=False).exclude(track_id=d['track']).exists():
            raise ValueError('Destination belongs to another track')
        archived = _present(archive)
        if archived:
            if not archive_matches(op, archive):
                raise ValueError('Occupied archive without matching move evidence. Preserve both versions.')
            _check_archived(op, archive, previous)
        elif 'file_archive' in d and d.get('install_phase') != 'archive_prepared':
            raise ValueError('Recorded track archive disappeared. Preserve the operation.')
        installed = same(dest,op.expected_sha256)
        if installed and ('file_install' not in d or not archived):
            raise ValueError('Occupied target without proof of both moves. Inspect all copies.')
        if d.get('install_phase') == 'install_synced' and (not installed or _present(stage)):
            raise ValueError('Track paths disagree with the completed installation.')
        if not installed:
            if dest!=oldpath and _present(dest):
                raise ValueError('Unknown upgrade destination occupied')
            if _present(oldpath):
                if archived and d.get('install_phase') != 'archive_prepared':
                    raise ValueError('Previous track returned after archival. Inspect both copies.')
                _check_original(oldpath, previous)
            elif not archived:
                raise ValueError('Previous managed track and its archive are missing.')
            if not archived:
                naming.require_discoverable(d['old_relative'],config)
                naming.require_discoverable(d['relative'],config)
                if 'placement' in d and d['placement']!=retention.placement(previous.track):
                    raise ValueError('Recorded track position changed before replacement')
                if not d.get('metadata_only'):
                    layout=retention.recorded_layout(previous.track,d['old_relative'],d)
                    retention.check_target(root,d['role'],dest,previous.track,layout,previous=oldpath)
            retention.require_claim(job, operation=op)
            intent_paths(op,config,create=True)
            staged = _prepare_stage(op, config, stage, source_override)
            if not archived or d.get('install_phase') == 'archive_prepared':
                move_file(op,oldpath,archive,d['old_sha'],'archive',previous=previous,staged=staged)
        if not archive_matches(op, archive) or (dest != oldpath and _present(oldpath)):
            raise ValueError('Previous track archive or original destination changed')
        move_file(op,stage,dest,op.expected_sha256,'install')
        require_completed_moves(op, dest, oldpath, stage, archive)
        if (not same(dest,op.expected_sha256) or not archive_matches(op, archive)
                or _present(stage) or (dest != oldpath and _present(oldpath))):
            raise ValueError('Upgrade recovery bytes do not match intent')
        info = dest.lstat()
        if not stat.S_ISREG(info.st_mode) or portable_signature(info) != arrival_signature(op,'install'):
            raise ValueError('Installed track no longer matches the recorded move.')
        with retention.claim_guard(job, operation=op):
            from .association_guard import fence
            fence()
            _require_current(op, lock=True)
            previous = _previous(op, lock=True)
            _check_archived(op, archive, previous)
            if previous.path_key!=op.resource_key:
                previous.present=False;previous.managed=False;previous.save(update_fields=['present','managed','updated_at'])
            loc,created=Location.objects.select_for_update().get_or_create(path_key=op.resource_key,defaults={
                'role':d['role'],'root':str(root),'relative_path':d['relative'],'signature':signature(info),
                'stable_since':timezone.now(),'last_scan':uuid.uuid4()})
            if loc.track_id and str(loc.track_id)!=d['track']:
                raise ValueError('Destination owned by another track')
            loc.asset_id=d['asset'];loc.track_id=d['track'];loc.present=True;loc.managed=True
            normalized=job.result.get('metadata_copies',{}).get(d['role'],{}) if 'metadata_copies' in job.result else job.result.get('metadata_copy',{})
            if normalized.get('asset')==d['asset']:loc.observed_tags=normalized.get('observed_tags',{})
            elif job.result.get('asset_id')==d['asset']:loc.observed_tags=(job.result.get('analysis') or {}).get('tags',{})
            else:loc.observed_tags={}
            loc.signature=signature(info)
            loc.portable_signature=portable_signature(info)
            if not created:loc.generation+=1
            loc.save()
            from .placement_proof import inherit
            inherit([(d['track'], job.result.get('asset_id'), d['asset'])])
            op.state='done';op.save(update_fields=['state','updated_at'])
            if not d.get('metadata_only'):
                from .identity_progress import permanent_audio
                permanent_audio(job,loc)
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

def retain_best(job,source,role,relative,asset,config,track,reasons,comparisons=None,*,extension):
    # Historical ordinary hardlinks omit kind altogether. A negated JSON
    # lookup loses those rows on PostgreSQL. Resolve type after selection.
    intents=list(FileOperation.objects.filter(job=job,state__in=['pending','conflict'],
                                              details__role=role).order_by('pk')[:2])
    if intents:
        pending=intents[0]
        d=pending.details
        if (len(intents)!=1 or pending.state!='pending' or pending.expected_sha256!=asset.sha256
                or d.get('track')!=str(track.pk) or d.get('asset')!=str(asset.pk)):
            raise ValueError('Multiple, conflicting or changed retention intents. Inspect the recorded operations.')
        if d.get('kind')=='track_upgrade':
            return execute(job,pending,config,source_override=source),'upgraded'
        if d.get('kind','hardlink')!='hardlink' or pending.resource_key!=path_key(role,d['root'],d['relative']):
            raise ValueError('Unrecognized retention operation or destination')
        with retention.resource_lock('native-album-folder:'+str(Path(pending.destination).parent)),retention.resource_lock('native-destination:'+pending.destination):
            return retention.execute(job,pending,config,source_override=source),'retained'
    rows=list(Location.objects.filter(track=track,role=role,root=str(retention.role_root(config,role)),present=True).select_related('asset'))
    # Discovery exclusions leave managed observations intact. They do not
    # authorize overwriting or moving the unobserved original on upgrade.
    for row in rows:
        try:naming.require_discoverable(row.relative_path,config)
        except ValueError:
            reasons[role]='An existing path is excluded by discovery. Review exclusions and reconcile before retention.'
            return None,'destination_conflict'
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
        if not relative:
            raise ValueError('Previously recorded destination disappeared before retention')
        try:
            return retention.retain(job,source,role,relative,asset,config,track),'retained'
        except retention.DestinationConflict as exc:
            reasons[role]=str(exc)
            return None,'destination_conflict'
    old=rows[0]
    oldpath=checked_path(old,config)
    if not same(oldpath,old.asset.sha256):
        raise ValueError('Existing catalog file changed')
    from .metadata import equivalent
    from .return_review import restored_copy
    if (old.asset_id==asset.pk or equivalent(old.asset,asset,track.pk)
            or restored_copy(job,old) and not authenticity_downgrade(asset,old.asset)
               and not authenticity_downgrade(old.asset,asset)):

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
        relative=str(Path(old.relative_path).with_suffix(extension))
        # Only a catalog-owned old path and no unknown new target can be replaced.
        root=retention.role_root(config,role)
        dest=retention.safe_path(root,relative)
        if dest!=oldpath and os.path.lexists(dest):
            return None,'destination_conflict'
        with retention.resource_lock('native-album-folder:'+str(dest.parent)):
            layout=previous_layout(track,old)
            try:
                naming.require_discoverable(relative,config)
                retention.check_target(root,role,dest,track,layout,previous=oldpath)
            except ValueError as exc:
                reasons[role]=str(exc)
                return None,'destination_conflict'
            op=plan(job,old,source,asset,role,relative,config,track,layout=layout)
            return execute(job,op,config,source_override=source),'upgraded'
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
