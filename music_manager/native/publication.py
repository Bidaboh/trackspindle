"""Edition jobs in the common queue; complete staged albums installed without overwrite."""
from . import worker_runtime, publication_speed
from contextlib import ExitStack,contextmanager,nullcontext
import ctypes
from collections import Counter
import errno
import hashlib
import json
import logging
import os
import re
import stat
import uuid
from datetime import timedelta
from pathlib import Path
from django.db import transaction,connections
from django.db.models import Exists, OuterRef, Q
from django.utils import timezone
from . import conversion, retention, queue, artwork, upgrades, space, local_identity, metadata, portable_tags, output_metadata, metadata_policy, measurements
from .discovery import checked_path,path_key,signature,portable_signature,observation_matches,excluded_path,exclusion_patterns,invalidate_external
from .models import MetadataCopy, AudioAsset, Control, Edition, Event, ExternalIdentity, FileOperation, Job, Location, Profile, Publication, Track, MaintenanceEvent, MetadataRequestItem

log=logging.getLogger(__name__)

SOURCE_PROPERTIES = (('effective_bit_depth', 'effective bit depth'),
                     ('sample_rate', 'sample rate'), ('channels', 'channel count'))


def eligible_sources(config):
    """Current pre-share observations passing source_eligibility_issue in SQL.

    Use containment for exclusions so a missing historical key is not SQL
    UNKNOWN. Technical properties must be positive JSON integers. PostgreSQL
    sorts strings below numbers, and the text check excludes booleans, arrays
    and fractional values that a numeric JSONB comparison alone would admit.
    """
    genuine = {'album_eligible': True, 'verdict': 'GENUINE', 'verified_genuine': True}
    accepted = {'album_eligible': True, 'verdict': 'INCONCLUSIVE', 'verified_genuine': False,
                'scan_validated': True, 'screen_passed': True}
    rows = Location.objects.filter(
        Q(asset__quality__contains={'lossless': genuine}) |
        Q(asset__quality__contains={'lossless': accepted}),
        ~Q(asset__quality__contains={'pcm_precision': {'status': 'ANALYSIS_FAILED'}}),
        ~Q(asset__quality__has_key='publication_derivative') |
        Q(asset__quality__contains={'publication_derivative': False}),
        role='pre-share', root=config['PRE_SHARE_DIRECTORY_PATH'], present=True,
        asset__isnull=False)
    for field, _ in SOURCE_PROPERTIES:
        rows = rows.filter(**{f'asset__technical__{field}__gt': 0,
                              f'asset__technical__{field}__regex': '^[1-9][0-9]*$'})
    from .placement_proof import uncontested
    return uncontested(rows)


def source_eligibility_issue(asset):
    """Return the existing publication-screening issue, using recorded evidence only."""
    if asset.quality.get('publication_derivative', False) is not False or not upgrades.eligible_lossless(asset):
        return 'The retained copy lacks valid lossless screening for publication.'
    absent=[label for field,label in SOURCE_PROPERTIES if not upgrades.positive(asset.technical.get(field))]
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


def source_map(edition,config,*,preview=False,decisions=None,excluding_ids=()):
    """Use the same placement and non-downgrade rules for preview and publication."""
    if edition.local_state == 'draft' and not preview:
        raise ValueError('Confirm the expected tracklist before publication')
    tracks=Track.objects.filter(edition=edition).order_by('disc','position')
    rows=Location.objects.filter(track__edition=edition,role='pre-share',root=config['PRE_SHARE_DIRECTORY_PATH'],present=True,
        asset__quality__lossless__album_eligible=True).select_related('asset').order_by('pk')
    from .placement_proof import uncontested
    rows = uncontested(rows)
    if excluding_ids:
        rows=rows.exclude(pk__in=excluding_ids)
    if preview:
        rows=rows.only('track_id','relative_path','asset__technical','asset__quality','asset__pcm_sha256')
    else:
        tracks=tracks.select_related('recording__artist','edition__album_artist')
    tracks=list(tracks)
    by={}
    issues={}
    patterns=exclusion_patterns(config['DISCOVERY_EXCLUDE_GLOBS'])
    def unavailable(loc):
        try:return excluded_path(loc.relative_path,patterns)
        except ValueError:return True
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
        # Collapse identical bytes for the catalog decision only. The worker
        # may verify another current location of this exact placement and asset.
        options=by.setdefault(loc.track_id,{})
        first=options.setdefault(loc.asset_id,loc)
        if first is not loc and unavailable(first) and not unavailable(loc):
            options[loc.asset_id]=loc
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
            if unavailable(chosen):
                missing.append(key)
                try:
                    excluded_path(chosen.relative_path,patterns)
                except ValueError:
                    issues[key]='Selected pre-share path is unsafe. Check the permanent library.'
                else:
                    issues[key]='Discovery excludes the selected pre-share source. Check the file name and discovery exclusions.'
                continue
            if decisions is not None:
                decisions[track.pk]['why']=reason
            selected[track.pk]=chosen
            continue
        conflicts.append(key)
        issues[key]=reason
    return tracks,selected,missing,conflicts,issues


@transaction.atomic
def mark_profile_editions():
    """Continue one enable event outside Control. Scheduling remains independent."""
    event = (MaintenanceEvent.objects.filter(kind='profile_catchup', state='marking')
             .order_by('pk').select_for_update(skip_locked=True).first())
    if not event:
        return
    cursor = event.details['cursor']
    editions = Edition.objects.order_by('pk')
    if cursor:
        editions = editions.filter(pk__gt=cursor)
    # Scan *all* IDs in key order. Never skip a contested row in the saved
    # cursor or wait on its owner. Newly created editions start dirty and
    # draft confirmation sets its own flag.
    size = 256
    page = list(editions.values_list('pk', flat=True)[:size])
    locked = set(Edition.objects.filter(pk__in=page).order_by('pk')
                 .select_for_update(skip_locked=True, no_key=True).values_list('pk', flat=True))
    prefix = []
    for key in page:
        if key not in locked:
            break
        prefix.append(key)
    if prefix:
        Edition.objects.filter(pk__in=prefix, publication_dirty=False).update(publication_dirty=True)
        event.details = {**event.details, 'cursor': str(prefix[-1])}
    if len(prefix) == len(page) < size:
        event.state = 'done'
    if prefix or event.state == 'done':
        event.save(update_fields=['details', 'state', 'updated_at'])


def record_visibility(config, previous=None):
    """Called under Control on settings commit and at discovery admission (environment changes)."""
    from .models import Statistics
    key='publication-globs'
    current=config['DISCOVERY_EXCLUDE_GLOBS']
    saved=Statistics.objects.filter(pk=key).values_list('data',flat=True).first()
    old=saved.get('value') if saved else previous
    # If a UI change follows a restart before the first scan, preserve both
    # transitions. A second exclusion can otherwise obscure the first one.
    for value in ([previous,current] if previous is not None else [current]):
        if old is not None and old!=value:
            MaintenanceEvent.objects.create(kind='source_visibility',state='marking',details={
                'before':old,'after':value,'cursor':None,'root':config['PRE_SHARE_DIRECTORY_PATH']})
        old=value
    if not saved or saved.get('value')!=current:
        Statistics.objects.update_or_create(pk=key,defaults={'data':{'value':current}})


@transaction.atomic
def mark_visible_editions():
    event=(MaintenanceEvent.objects.filter(kind='source_visibility',state='marking')
           .order_by('pk').select_for_update(skip_locked=True).first())
    if not event:
        return False
    info=event.details
    before,after=(exclusion_patterns(info[key]) for key in ('before','after'))
    rows=Location.objects.filter(role='pre-share',root=info['root'],present=True,track__isnull=False)
    if info['cursor']:
        rows=rows.filter(pk__gt=info['cursor'])
    page=list(rows.order_by('pk').values_list('pk','relative_path','track__edition_id')[:512])
    ids=set()
    for _,path,edition in page:
        try:
            if excluded_path(path,before) != excluded_path(path,after):
                ids.add(edition)
        except ValueError:
            continue
    locked=set(Edition.objects.filter(pk__in=ids).order_by('pk').select_for_update(
        skip_locked=True,no_key=True).values_list('pk',flat=True))
    if ids-locked:
        return True
    Edition.objects.filter(pk__in=locked,publication_dirty=False).update(publication_dirty=True)
    invalidate_external(locked)
    if page:
        event.details={**info,'cursor':str(page[-1][0])}
    if len(page)<512:
        event.state='done'
    event.save(update_fields=['state','details','updated_at'])
    return event.state=='marking'


@transaction.atomic
def schedule(config):
    from .configuration import effective
    control=Control.objects.select_for_update().get(pk=1)
    if MaintenanceEvent.objects.filter(kind='restore',state__in=['queued','running']).exists():return
    config=effective()
    record_visibility(config)
    if not (config['AUTOMATIC_ALBUM_COMPLETION'] and config['MEDIA_WRITE_ENABLED']):
        return
    if control.paused or not control.adoption_scanned or control.adoption_error or queue.current_jobs().filter(kind='adopt',blocking_adoption=True,state__in=['queued','running','failed']).exists():
        return
    active=Job.objects.filter(edition_id=OuterRef('pk'),kind__in=['publish','metadata_update'],state__in=['queued','running'])
    pending=FileOperation.objects.filter(job__edition_id=OuterRef('pk'),state__in=['pending','conflict'],job__kind__in=['publish','metadata_update'])
    held = Job.objects.filter(edition_id=OuterRef('pk'),kind='publish',state='blocked',step__in=queue.INDIVIDUAL_PUBLICATION_STEPS)
    # Do not schedule an edition while its explicit album-wide metadata
    # request is still expanding, even between child job transactions.
    expanding=list(MaintenanceEvent.objects.filter(kind='album_metadata_request',state__in=['queued','running']).values_list('details__edition',flat=True))
    request_active=MetadataRequestItem.objects.filter(kind='edition',edition_id=OuterRef('pk'),outcome='pending',request__state='running')
    ready=(Edition.objects.exclude(local_state="draft").exclude(pk__in=[v for v in expanding if v])
        .filter(~Exists(active),~Exists(pending),~Exists(held),~Exists(request_active))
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
    eligible=eligible_sources(config).filter(track_id=OuterRef('pk'))
    expected=Track.objects.filter(edition_id=OuterRef('pk'))
    missing=expected.annotate(has_source=Exists(eligible)).filter(has_source=False)
    # A read-only external observation has no active manifest. Keep it in
    # scope even without an eligible source so the worker reports missing
    # placements. Disabled profiles must not retain a stale positive result.
    prior=Publication.objects.filter(edition_id=OuterRef('pk')).filter(
        Q(details__has_key='manifest') | Q(profile__enabled=True, details__has_key='external_destination')
        | Q(profile__enabled=True, state='external'))
    candidates=set(Edition.objects.filter(pk__in=[e.pk for e in editions]).annotate(
        has_tracks=Exists(expected),has_missing=Exists(missing),has_history=Exists(prior)
    ).filter(Q(has_history=True)|Q(has_tracks=True,has_missing=False)).values_list('pk',flat=True))
    invalidate_external([e.pk for e in editions if e.publication_dirty])
    jobs=[]
    for edition in editions:
        artwork_due_only = not edition.publication_dirty
        edition.publication_dirty=False
        if edition.pk not in candidates and edition.artwork_retry_at and edition.artwork_retry_at<=now:
            jobs.append(Job(kind='publish',edition=edition,priority=-10,step='artwork_check_queued',
                            result={'artwork_due_only':True,'folder_only':True}))
            edition.artwork_retry_at=None
        elif edition.pk in candidates:
            jobs.append(Job(kind='publish',edition=edition,priority=-10,step='artwork_check_queued' if artwork_due_only else 'publication_queued',
                            result={'artwork_due_only': True} if artwork_due_only else {}))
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

def _identity(info):
    if not stat.S_ISDIR(info.st_mode):
        raise queue.PublicationMoveHold('ambiguous', 'Expected an ordinary album directory')
    return {'inode': info.st_ino, 'mtime_ns': info.st_mtime_ns}


def _move_record(op, phase, evidence, departure, snapshot):
    """An arrival is additional evidence. Never replace the intent or stage receipt."""
    body = {'version': 1, 'departure': departure, 'receipt': _receipt(snapshot),
            'identity': _identity(snapshot[1])}
    body['binding'] = manifest_hash([str(op.pk), phase, evidence, body])
    return body


def move_arrival(op, phase):
    """Return only a complete, operation-bound arrival for this move leg."""
    key = phase + '_arrival'
    d = op.details
    if key not in d:
        return None
    record = d[key]
    evidence = d.get(phase + '_evidence')
    if not isinstance(record, dict) or not isinstance(evidence, dict):
        raise queue.PublicationMoveHold('receipt', 'Missing album move evidence.')
    body = {k:v for k,v in record.items() if k != 'binding'}
    before, after, identity = (record.get(k) for k in ('departure','receipt','identity'))
    manifest = d.get('manifest' if phase in ('install','withdraw') else 'old_manifest')
    if (record.get('version') != 1 or record.get('binding') != manifest_hash([str(op.pk), phase, evidence, body])
            or not manifest or evidence.get('manifest') != manifest_hash(manifest)
            or not all(isinstance(r,dict) and type(r.get('parent')) is int and type(r.get('inode')) is int
                       and isinstance(r.get('files'),dict) and set(r['files']) == {v['name'] for v in manifest}
                       and all(isinstance(s,str) and re.fullmatch('[a-f0-9]{64}',s) for s in r['files'].values())
                       for r in (before,after))
            or before['parent'] != after['parent'] or before['inode'] != evidence.get('inode')
            or identity != {'inode':after['inode'],'mtime_ns':evidence.get('mtime_ns')}):
        raise queue.PublicationMoveHold('receipt', 'Album arrival receipt does not match the move record.')
    return record


def arrival_identity(op, phase):
    arrival = move_arrival(op, phase)
    return arrival['identity'] if arrival else op.details[phase + '_evidence']


def _record_move(op, **updates):
    details = {**op.details, **updates}
    with retention.move_guard(op):
        now = timezone.now()
        if not FileOperation.objects.filter(pk=op.pk, state=op.state, job_id=op.job_id,
                source=op.source, destination=op.destination, resource_key=op.resource_key,
                expected_sha256=op.expected_sha256, details=op.details, updated_at=op.updated_at).update(
                details=details, updated_at=now):
            raise ValueError('File operation changed before directory move')
    op.details, op.updated_at = details, now


def _rename_exclusive(src_fd, source, dst_fd, dest):
    rename = getattr(ctypes.CDLL(None, use_errno=True), 'renameat2', None)
    if rename is None:
        return errno.ENOSYS
    rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    rename.restype = ctypes.c_int
    return ctypes.get_errno() if rename(src_fd, os.fsencode(source), dst_fd, os.fsencode(dest), 1) else 0


def _install_reserved(parent, source, dest, original, op, phase, admission):
    """Cooperating writers must honor the parent lock. Never remove an uncertain reservation."""
    import fcntl
    fcntl.flock(parent, fcntl.LOCK_EX | fcntl.LOCK_NB)
    retention.require_claim(operation=op)
    os.mkdir(dest.name, mode=0o700, dir_fd=parent)
    fd = os.open(dest.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        reserved = os.fstat(fd)
        _record_move(op, install_phase=phase + '_reserved',
                     **{phase + '_reservation': {**_identity(reserved), 'path': str(dest)}})
        os.fsync(parent)
        retention.require_claim(operation=op)
        with admission():
            if (os.listdir(fd) or not os.path.samestat(reserved, dest.lstat())
                    or not os.path.samestat(original, source.lstat()) or _identity(source.lstat()) != _identity(original)
                    or not os.path.samestat(os.fstat(parent), dest.parent.lstat())):
                raise queue.PublicationMoveHold('ambiguous', 'Publication reservation changed. Preserve both paths for inspection.')
            # No unguarded retry or rmdir on any error. A previous empty target
            # (even one with a recorded inode) is never reused automatically.
            os.rename(source.name, dest.name, src_dir_fd=parent, dst_dir_fd=parent)
    finally:
        os.close(fd)


@contextmanager
def _pin_move(source, snapshot):
    """Keep the original directory and every entry open until arrival is recorded."""
    with ExitStack() as stack:
        folder = stack.enter_context(retention.open_directory(source))
        if not os.path.samestat(os.fstat(folder), snapshot[1]):
            raise queue.PublicationMoveHold('identity', 'Album changed before opening the move.')
        files = {}
        for name, info in snapshot[2].items():
            fd = os.open(name, os.O_PATH | os.O_NOFOLLOW, dir_fd=folder)
            stack.callback(os.close, fd)
            if not os.path.samestat(os.fstat(fd), info):
                raise queue.PublicationMoveHold('identity', 'Album file changed before opening the move.')
            files[name] = fd
        yield folder, files


def _observe_arrival(source, dest, manifest, snapshot, pins):
    # Only the live, successful rename may bridge different path identities.
    # The kernel must still report each open object at its new name. A copy
    # followed by unlink leaves a deleted or displaced descriptor instead.
    folder, files = pins
    arrived = _album_snapshot(dest)
    if (present(source) or not os.path.samestat(snapshot[0], arrived[0])
            or snapshot[1].st_mtime_ns != arrived[1].st_mtime_ns
            or snapshot[2].keys() != arrived[2].keys()):
        raise queue.PublicationMoveHold('identity', 'Moved directory identity changed. Preserve the operation.')
    remapped = _receipt(snapshot) != _receipt(arrived)
    if remapped:
        _verified_album(dest, manifest)
    for path, fd, old, current in [(dest,folder,snapshot[1],arrived[1]), *(
            (dest/name,files[name],info,arrived[2][name]) for name,info in snapshot[2].items())]:
        held = os.fstat(fd)
        if (old.st_mtime_ns != current.st_mtime_ns or held.st_mtime_ns != current.st_mtime_ns
                or (fd != folder and (old.st_size != current.st_size or held.st_size != current.st_size))
                or not (os.path.samestat(held,old) or os.path.samestat(held,current))
                or (not os.path.samestat(held,current) and
                    os.readlink(f'/proc/self/fd/{fd}') != str(path))):
            raise queue.PublicationMoveHold('identity', 'Moved album identities cannot be linked to the pinned source.')
    _require_snapshot(dest, arrived)
    return arrived


def install_directory(source, dest, *, op, manifest, phase='install', admission=nullcontext):
    if source.parent != dest.parent or source == dest or not manifest:
        raise queue.PublicationMoveHold('ambiguous', 'Expected distinct sibling album directories and a verified manifest')
    if admission is nullcontext and (phase=='archive' or (phase=='install' and not op.details.get('archive_evidence'))):
        raise queue.PublicationMoveHold('receipt', 'Missing authorization for the first album move.')
    with retention.open_directory(dest.parent) as parent:
        original = source.lstat()
        evidence = {**_identity(original), 'source': str(source), 'destination': str(dest),
                    'manifest': manifest_hash(manifest)}
        if retention.entry_info(parent, dest.name) is not None:
            raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), str(dest))
        _check_move_identity(op, phase, source, dest, manifest, evidence)
        if phase + '_evidence' in op.details and op.details[phase + '_evidence'] != evidence:
            raise queue.PublicationMoveHold('identity', 'Recorded directory identity changed. Inspect the operation.')
        snapshot = _verified_album(source, manifest)
        if phase in ('install', 'withdraw'):
            _require_stage(op, snapshot, phase='install' if phase=='withdraw' else None)
        if phase in ('withdraw','restore'):
            prior = move_arrival(op, 'install' if phase=='withdraw' else 'archive')
            if prior and prior['receipt'] != _receipt(snapshot):
                raise queue.PublicationMoveHold('identity', 'Rollback source changed after its arrival.')
        @contextmanager
        def guarded():
            with admission():
                _require_snapshot(source, snapshot)
                yield
        _record_move(op, install_phase=phase + '_prepared', **{phase + '_evidence': evidence})
        with _pin_move(source, snapshot) as pins:
            # The prepared proof must commit independently of the rename. Even
            # a disconnect during the final decision leaves that proof durable.
            with guarded():
                if (not os.path.samestat(os.fstat(parent), dest.parent.lstat())
                        or not os.path.samestat(original, source.lstat()) or _identity(source.lstat()) != _identity(original)):
                    raise queue.PublicationMoveHold('identity', 'Publication source or parent changed before move')
                code = _rename_exclusive(parent, source.name, parent, dest.name)
            if code in (errno.EINVAL, errno.EOPNOTSUPP, errno.ENOSYS):
                _install_reserved(parent, source, dest, original, op, phase, guarded)
            elif code:
                raise OSError(code, os.strerror(code), str(dest))
            os.fsync(parent)
            arrived = _observe_arrival(source, dest, manifest, snapshot, pins)
            arrival = _move_record(op, phase, evidence, _receipt(snapshot), arrived)
            _record_move(op, install_phase=phase + '_synced', **{phase + '_arrival':arrival})


def _album_move_version(details):
    # v0 predates the stage identity snapshot. It can resume only with the
    # original per-rename observations, never from a flag or matching bytes.
    version = details.get('album_move_version', 0)
    if type(version) is not int or version not in (0, 1):
        raise queue.PublicationMoveHold('receipt', 'Unknown album move journal. Preserve the operation.')
    return version


def _check_move_identity(op, phase, source, dest, manifest, evidence):
    version = _album_move_version(op.details)
    if (phase not in ('archive','install','withdraw','restore') or not isinstance(evidence, dict)
            or type(evidence.get('inode')) is not int or type(evidence.get('mtime_ns')) is not int
            or evidence.get('source') != str(source) or evidence.get('destination') != str(dest)
            or evidence.get('manifest') != manifest_hash(manifest)):
        raise queue.PublicationMoveHold('receipt', f'Cannot prove the album {phase} move. Preserve the operation for inspection.')
    identity = {key: evidence[key] for key in ('inode','mtime_ns')}
    if phase == 'install' and version == 1 and op.details.get('stage_identity') != identity:
        raise queue.PublicationMoveHold('identity', 'Album installation differs from the recorded stage.')
    if phase in ('withdraw','restore'):
        forward = 'install' if phase == 'withdraw' else 'archive'
        move_evidence(op, forward, dest, source, manifest)
        original = arrival_identity(op, forward)
        if any(original[key] != value for key, value in identity.items()):
            raise queue.PublicationMoveHold('identity', 'Album rollback differs from the original move.')


def move_evidence(op, phase, source, dest, manifest):
    """Check the immutable move record without relying on the current disk state."""
    evidence = op.details.get(phase + '_evidence')
    _check_move_identity(op, phase, source, dest, manifest, evidence)
    return evidence


def _verify_move(op, phase, source, dest, manifest):
    evidence = move_evidence(op, phase, source, dest, manifest)
    snapshot = _verified_album(dest, manifest)
    before = _identity(snapshot[1])
    arrival = move_arrival(op, phase)
    if arrival:
        evidence = arrival['identity']
        if _receipt(snapshot) != arrival['receipt']:
            raise queue.PublicationMoveHold('identity', 'Album file identities differ from the verified arrival.')
    if _identity(dest.lstat()) != before:
        raise queue.PublicationMoveHold('identity', 'Album directory changed during verification.')
    changed = [label for key,label in (('inode','directory identity'), ('mtime_ns','modification time'))
               if evidence[key] != before[key]]
    if changed:
        raise queue.PublicationMoveHold('identity',
            f"Album {phase} filenames and hashes match, but {' and '.join(changed)} changed. Inspect the operation.")
    if phase in ('install','withdraw'):
        _require_stage(op, snapshot, phase=phase)
    sync(dest.parent, True)
    return snapshot


def present(path):
    """An inaccessible name is never proof of absence."""
    with retention.open_directory(path.parent) as parent:
        return retention.entry_info(parent, path.name) is not None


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


def _album_snapshot(directory):
    """Short-lived no-follow observations. Never persist device IDs across mounts."""
    with retention.open_directory(directory.parent) as parent, retention.open_directory(directory) as fd:
        folder = os.fstat(fd)
        entries = {}
        for name in os.listdir(fd):
            info = retention.entry_info(fd, name)
            if not info or not stat.S_ISREG(info.st_mode):
                raise queue.PublicationMoveHold('content', 'Unexpected album entry. Inspect the directory.')
            entries[name] = info
        if not os.path.samestat(folder, directory.lstat()) or not os.path.samestat(os.fstat(parent), directory.parent.lstat()):
            raise queue.PublicationMoveHold('identity', 'Album path changed during inspection.')
        return os.fstat(parent), folder, entries


def _receipt(snapshot):
    parent, folder, files = snapshot
    return {'parent': parent.st_ino, 'inode': folder.st_ino,
            'files': {name: portable_signature(info) for name, info in files.items()}}


def _require_snapshot(directory, snapshot):
    parent, folder, files = _album_snapshot(directory)
    same = lambda a,b: signature(a) == signature(b) and a.st_ctime_ns == b.st_ctime_ns
    if (not os.path.samestat(parent, snapshot[0]) or not same(folder, snapshot[1])
            or files.keys() != snapshot[2].keys()
            or any(not same(info, snapshot[2][name]) for name, info in files.items())):
        raise queue.PublicationMoveHold('identity', 'Album changed after verification. Preserve the operation for inspection.')


def _require_stage(op, snapshot, *, phase=None, state='recorded'):
    expected = _receipt(snapshot)
    if phase:
        for leg in (('withdraw','install') if phase=='withdraw' else ('install',)):
            arrival = move_arrival(op, leg)
            if arrival:
                if expected != arrival['receipt']:
                    raise queue.PublicationMoveHold('identity', 'Album identities changed between moves.')
                expected = arrival['departure']
    records = list(MaintenanceEvent.objects.filter(kind='publication_stage', state=state,
        details__job=str(op.job_id), details__stage=op.details['stage'],
        details__manifest=op.details['manifest']).values_list('details__stage_receipt', flat=True)[:2])
    if records == [None]:
        raise queue.PublicationMoveHold('receipt', 'Original stage identities were not recorded. Inspect the operation.')
    if records != [expected]:
        raise queue.PublicationMoveHold('receipt', 'Original stage or file identities unavailable or changed. Inspect before proceeding.')


def _verified_album(directory, manifest):
    snapshot = _album_snapshot(directory)
    if not check_directory(directory, manifest):
        raise queue.PublicationMoveHold('content', 'Directory differs from the intended manifest')
    _require_snapshot(directory, snapshot)
    return snapshot


def check_directory(directory, manifest):
    try:
        before = directory.lstat()
    except FileNotFoundError:
        return False
    if not stat.S_ISDIR(before.st_mode):
        return False
    expected = {v['name']: v['sha256'] for v in manifest}
    if not expected or len(expected) != len(manifest):
        return False
    with retention.open_directory(directory) as fd:
        if not os.path.samestat(before, os.fstat(fd)) or set(os.listdir(fd)) != set(expected):
            return False
        for name, sha in expected.items():
            info = retention.entry_info(fd, name)
            if not info or not stat.S_ISREG(info.st_mode):
                return False
            with os.fdopen(os.open(name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=fd), 'rb') as stream:
                if not os.path.samestat(info, os.fstat(stream.fileno())):
                    return False
                if hashlib.file_digest(stream, 'sha256').hexdigest() != sha:
                    return False
                after = retention.entry_info(fd, name)
                if not after or signature(info) != signature(after):
                    return False
        return (os.path.samestat(before, directory.lstat()) and signature(before) == signature(os.fstat(fd))
                and set(os.listdir(fd)) == set(expected))


def state(pub,value,**details):
    pub.state=value
    # Evaluation messages are transient; manifests and ownership evidence are not.
    pub.details={**pub.details,'missing':[],'conflicts':[],'source_issues':{},'error':'','external_counts':{},**details}
    with retention.claim_guard():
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


def _prior_cover(pub, root, old, manifest):
    """Only a proven installation can redistribute an earlier Share cover."""
    if pub.details.get('directory') != str(old) or pub.details.get('manifest') != manifest:
        raise ValueError('Previous cover placement changed.')
    snapshot = _album_snapshot(old)
    receipt = _receipt(snapshot)
    candidates = FileOperation.objects.filter(
        resource_key=publication_resource_key(root, old), state='done',
        job__kind='publish', job__edition_id=pub.edition_id, destination=str(old),
        expected_sha256=manifest_hash(manifest), details__profile=pub.profile_id,
        details__edition=str(pub.edition_id), details__manifest=manifest,
        details__manager_installed=True, details__install_phase='registration').filter(
            Q(details__install_evidence__inode=receipt['inode']) |
            Q(details__install_arrival__receipt__inode=receipt['inode']))
    for op in candidates.order_by('-created_at').iterator():
        stage = Path(op.source)
        if (stage.parent != old.parent or str(stage) != op.details.get('stage')
                or not stage.name.startswith('.mm-publish-'+str(op.job_id)+'-')):
            continue
        move_evidence(op, 'install', stage, old, manifest)
        try:
            _require_stage(op, snapshot, phase='install', state='installed')
        except ValueError:
            continue
        if 'cover.jpg' in snapshot[2]:
            _require_snapshot(old, snapshot)
            return snapshot[2]['cover.jpg']
    raise ValueError('Previous Share cover lacks installation proof. Existing album preserved.')


def prior_owned(pub,root,old,manifest,verify_legacy_bytes=True):
    return not ownership_issue(pub,root,old,manifest,verify_legacy_bytes=verify_legacy_bytes)


def album_journal(op, root, stage, dest, previous):
    """Validate the stage and move history before retry, recovery or archive cleanup."""
    d = op.details
    _album_move_version(d)
    manifest, old = d['manifest'], d.get('old_manifest')
    archive = previous.parent / ('.mm-previous-' + str(op.pk)) if old else None
    stage_state = 'installed' if op.state == 'done' else 'recorded'
    if (op.state not in ('pending','conflict','done') or op.job.kind != 'publish' or d['edition'] != str(op.job.edition_id)
            or op.source != str(stage) or d['stage'] != str(stage) or op.destination != str(dest)
            or stage.parent != dest.parent or not stage.name.startswith('.mm-publish-'+str(op.job_id)+'-')
            or stage.resolve(strict=False) != stage or manifest_hash(manifest) != op.expected_sha256
            or (op.resource_key != publication_resource_key(root, dest) and not legacy_measurement_key(op, manifest))
            or (previous != dest and not (old and d.get('relocation_approved') is True))
            or d.get('archive') != (str(archive) if old else None)
            or (archive is not None and archive.is_symlink())
            or not MaintenanceEvent.objects.filter(kind='publication_stage', state=stage_state,
                details__job=str(op.job_id), details__stage=str(stage), details__manifest=manifest).exists()):
        raise queue.PublicationMoveHold('receipt', 'Cannot match this operation to its recorded album and staging journal.')
    if publication_path_intents(root, dest, previous).exclude(pk=op.pk).exists():
        raise queue.PublicationMoveHold('ambiguous', 'Another pending or conflicting publication owns the destination.')

    # A prepared rename may have succeeded before the next journal write.
    # Neither a later phase nor a matching tree may stand in for that record.
    phase = d.get('install_phase', 'unmoved')
    legs = {'archive': (previous, archive, old), 'install': (stage, dest, manifest),
            'withdraw': (dest, stage, manifest), 'restore': (archive, previous, old)}
    recorded = {name for name in legs if name + '_evidence' in d}
    expected = set()
    if phase == 'verified_no_change':
        if not old or previous != dest or d.get('manager_installed') is not True:
            raise queue.PublicationMoveHold('receipt', 'Missing evidence for the unchanged album.')
    elif phase != 'unmoved':
        if phase == 'registration':
            leg = 'install'
        else:
            if not isinstance(phase, str) or not re.fullmatch(r'(archive|install|withdraw|restore)_(prepared|reserved|synced)', phase):
                raise queue.PublicationMoveHold('receipt', 'Unknown album move phase. Preserve the operation.')
            leg = phase.split('_')[0]
        if old:
            expected.add('archive')
        elif leg in ('archive','restore'):
            raise queue.PublicationMoveHold('receipt', 'Album move has no previous publication.')
        if leg in ('install','withdraw') or (leg == 'restore' and 'install' in recorded):
            expected.add('install')
        if leg == 'withdraw' or (leg == 'restore' and 'withdraw' in recorded):
            expected.add('withdraw')
        if leg == 'restore':
            expected.add('restore')
    if (expected != recorded or any(name + '_reservation' in d for name in legs if name not in recorded)
            or (d.get('manager_installed') and phase != 'verified_no_change' and 'install' not in recorded)):
        raise queue.PublicationMoveHold('receipt', 'Incomplete album move history. Preserve all paths for inspection.')
    for name in legs:
        if name in recorded:
            move_evidence(op, name, *legs[name])
            arrival = move_arrival(op, name)
            if arrival and name in ('withdraw','restore'):
                previous_leg = move_arrival(op, 'install' if name=='withdraw' else 'archive')
                if previous_leg and previous_leg['receipt'] != arrival['departure']:
                    raise queue.PublicationMoveHold('receipt', 'Rollback arrival chain changed.')
        elif name + '_arrival' in d:
            raise queue.PublicationMoveHold('receipt', 'Unexpected album arrival without move intent.')
    return archive


def check_unmoved_stage(op, stage):
    """A v0 stage still needs the independent matching staging journal above."""
    if not present(stage):
        raise queue.PublicationMoveHold('missing', 'Prepared album is missing. Inspect the destination and preserve the operation.')
    snapshot = _verified_album(stage, op.details["manifest"])
    _require_stage(op, snapshot)
    before = _identity(snapshot[1])
    if ((_album_move_version(op.details) and op.details.get('stage_identity') != before)
            or ('install_evidence' in op.details and any(
                op.details['install_evidence'][key] != value for key, value in before.items()))
            or _identity(stage.lstat()) != before):
        raise queue.PublicationMoveHold('identity', 'Prepared album is missing or changed. Preserve the operation.')


def catalog_destination_free(root,directory,edition):
    relative=str(directory.relative_to(root))
    return not Location.objects.filter(role='share',root=str(root),present=True,
        **retention.folder_prefix(relative+'/')).exclude(track__edition=edition,track__isnull=False).exists()

class RegistrationConflict(ValueError):
    """The exact output name has a different catalog placement."""


def check_registration(root, dest, manifest):
    expected = {}
    seen = set()
    for item in manifest:
        name = item['name']
        if not name or Path(name).name != name or name in ('.','..') or name in seen:
            raise queue.PublicationMoveHold('content', 'Invalid publication manifest path')
        seen.add(name)
        if item.get('track'):
            key = path_key('share', root, str((dest / name).relative_to(root)))
            expected[key] = item['track']
    if not expected:
        raise queue.PublicationMoveHold('content', 'Publication manifest contains no audio')
    # Absent historical locations remain subject to the same placement
    # rule as current paths. Never steal a path on the strength of absence.
    for key, track in Location.objects.filter(path_key__in=expected).values_list('path_key', 'track_id'):
        if track and str(track) != expected[key]:
            raise RegistrationConflict('Catalog destination belongs to a different track. Preserve the operation.')


@transaction.atomic
def register(job,pub,op,dest,config,snapshot):
    from .association_guard import fence
    fence()
    retention.require_claim(job, operation=op)
    manifest=op.details['manifest']
    root=retention.role_root(config,'share')
    check_registration(root,dest,manifest)
    if prior_external_busy(pub, operation=op.pk) or publication_path_intents(root, dest, Path(op.details.get('old_directory',str(dest)))).exclude(pk=op.pk).exists():
        raise queue.PublicationMoveHold('ambiguous', 'Another operation requires destination review before registration')
    _require_snapshot(dest, snapshot)
    if op.details.get('manager_installed') is not True:
        raise queue.PublicationMoveHold('receipt', 'Publication lacks verified installation evidence')
    copies = []
    for v in manifest:
        if not v.get('track'):
            continue
        file=dest/v['name'];relative=str(file.relative_to(root));key=path_key('share',root,relative)
        asset,_=AudioAsset.objects.get_or_create(sha256=v['sha256'],defaults={'size':v['size'],'technical':v['technical'],
            'quality':{'publication_derivative':True,'lossless':{'album_eligible':False},'source_asset':v['source_asset'],
                       'source_lossless':v.get('source_lossless',{}),'lossless_check':v.get('lossless_check')}})
        if v.get('measurements'):measurements.persist(asset,v['measurements'])
        info=snapshot[2][v['name']]
        sig=signature(info);portable=portable_signature(info)
        row,created=Location.objects.select_for_update().get_or_create(path_key=key,defaults={'role':'share','root':str(root),
            'relative_path':relative,'signature':sig,'portable_signature':portable,'stable_since':timezone.now(),'last_scan':uuid.uuid4()})
        if row.track_id and str(row.track_id)!=v['track']:
            raise queue.PublicationMoveHold('ambiguous', 'Catalog destination belongs to a different track')
        if not created and (not row.present or not observation_matches(info,row.signature,row.portable_signature)):
            row.generation+=1
            row.signature=sig
        row.asset=asset;row.track_id=v['track'];row.portable_signature=portable;row.present=True
        row.managed=bool(op.details.get('manager_installed'))
        row.save()
        copies.append((v['track'], v['source_asset'], asset.pk))
    from .placement_proof import inherit
    inherit(copies)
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
    _require_snapshot(dest, snapshot)

def complete_intent(job,pub,op,dest,config):
    details=op.details
    if details.get('withdraw_evidence'):
        raise queue.PublicationMoveHold('ambiguous', 'Album rollback started. Resume the confirmed rollback from System recovery.')
    if details.get('restore_evidence'):
        raise queue.PublicationMoveHold('ambiguous', 'Album restoration was started. Resume cancellation in System before retrying.')
    if (op.state!='pending' or op.job_id!=job.pk or pub.edition_id!=job.edition_id
            or details['profile']!=pub.profile_id):
        raise queue.PublicationMoveHold('ambiguous', 'Publication intent no longer matches destination')
    stage=Path(details['stage'])
    manifest=details['manifest']
    old_manifest=details.get('old_manifest')
    root=retention.role_root(config,'share')
    old=recorded_directory(root,details.get('old_directory',str(dest)),pub.profile_id)
    relocated=old!=dest
    archive=album_journal(op,root,stage,dest,old)
    phase=details.get('install_phase','unmoved')

    if not catalog_destination_free(root,dest,job.edition) or (old_manifest and not catalog_destination_free(root,old,job.edition)):
        raise queue.PublicationMoveHold('ambiguous', 'Publication directory contains another or unresolved catalog placement')
    check_registration(root,dest,manifest)

    def authorize_first_move():
        from . import naming
        from .configuration import effective
        current=effective()
        if not current['MEDIA_WRITE_ENABLED'] or current['SHARE_DIRECTORY_PATH']!=str(root):
            raise ValueError('Publication storage settings changed. Staged album preserved.')
        for item in manifest:
            if item.get('track'):
                naming.require_discoverable(str((dest/item['name']).relative_to(root)),current)
        return recheck_unmoved(job,pub,op,current)

    archived = archive is not None and present(archive)
    installed = check_directory(dest,manifest)
    if archive is not None and not archived:
        if phase not in ('unmoved','archive_prepared','verified_no_change'):
            raise queue.PublicationMoveHold('missing', 'Recorded archive missing. Preserve the operation for inspection.')
        if not check_directory(old,old_manifest):
            raise queue.PublicationMoveHold('content', 'Previous publication missing or changed. Preserve the operation.')
        if issue:=ownership_issue(pub,root,old,old_manifest):
            raise queue.PublicationMoveHold('receipt', 'Prior manager ownership cannot be established: '+issue)
        if relocated and present(dest):
            raise queue.PublicationMoveHold('ambiguous', 'Replacement target occupied')
        check_unmoved_stage(op,stage)
        admission=authorize_first_move()
        if not relocated and installed:
            # Proven managed, byte-identical prior publication. No filesystem move.
            if phase == 'archive_prepared':
                raise queue.PublicationMoveHold('ambiguous', 'Prepared archive conflicts with an unchanged album.')
            snapshot = _verified_album(dest, manifest)
            proof = _receipt(snapshot)
            if phase == 'verified_no_change' and details.get('unchanged_receipt') != proof:
                raise queue.PublicationMoveHold('identity', 'Cannot confirm original unchanged album. Preserve for inspection.')
            if issue := ownership_issue(pub, root, old, old_manifest):
                raise ValueError(issue)
            sync(dest.parent, True)
            with admission():
                _require_snapshot(dest, snapshot)
                _record_move(op, manager_installed=True, install_phase='verified_no_change', unchanged_receipt=proof)
            register(job,pub,op,dest,config,snapshot)
            return True
        if phase == 'verified_no_change':
            raise queue.PublicationMoveHold('identity', 'Previously verified album changed. Preserve the operation.')
        install_directory(old,archive,op=op,phase='archive',manifest=old_manifest,admission=admission)
        archived = True
    if archived:
        _verify_move(op,'archive',old,archive,old_manifest)
        if relocated and present(old):
            raise queue.PublicationMoveHold('ambiguous', 'Former publication path unexpectedly occupied')
    if present(dest):
        if not installed or present(stage):
            with retention.claim_guard(job, operation=op):
                state(pub,'conflict',error='Occupied or ambiguous album destination. Inspect both locations.')
                op.state='conflict'
                op.save(update_fields=['state','updated_at'])
            return False
    else:
        if phase not in ('unmoved','archive_prepared','archive_reserved','archive_synced','install_prepared') or details.get('manager_installed'):
            raise queue.PublicationMoveHold('missing', 'Recorded installation is missing. Preserve the operation.')
        check_unmoved_stage(op,stage)
        admission=nullcontext if archived else authorize_first_move()
        install_directory(stage,dest,op=op,manifest=manifest,admission=admission)
    if present(stage):
        raise queue.PublicationMoveHold('ambiguous', 'Both stage and destination exist. Inspect ownership before proceeding.')
    snapshot = _verify_move(op,'install',stage,dest,manifest)
    if archived:
        _verify_move(op,'archive',old,archive,old_manifest)
        if relocated and present(old):
            raise queue.PublicationMoveHold('ambiguous', 'Former publication location occupied')
    _record_move(op, manager_installed=True, install_phase='registration')
    register(job,pub,op,dest,config,snapshot)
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


def quality_history(pub):
    """Historical installations constrain quality even when they confer no authority."""
    if pub.details.get('manifest'):
        return pub.details['manifest']
    if 'previous_install' in pub.details:
        history = pub.details['previous_install'].get('manifest')
        if not history:
            raise ValueError('Historical installation evidence incomplete. Inspect before publication.')
        return history
    return []


def quality_revision(pub, assets):
    return {'manifest': manifest_hash(quality_history(pub)),
            'assets': {str(a.pk): _asset_revision(a) for a in assets.values()}}


def prior_issue(pid,tracks,selected,manifest,assets,refresh_only,directory,*,withdrawn=False):
    if not isinstance(manifest,list) or any(not isinstance(item,dict) for item in manifest):
        return 'Previous publication manifest is malformed. Review before rebuilding.'
    entries=[item for item in manifest if item.get('track')]
    by_track={item['track']:item for item in entries}
    if len(entries)!=len(tracks) or set(by_track)!={str(t.pk) for t in tracks}:
        return 'Track manifest changed. Resolve the track list before replacing this album.'
    ids={v.get('source_asset') for v in entries}
    assets.update({str(a.pk):a for a in AudioAsset.objects.filter(pk__in=ids)})
    disputed = set()
    if directory is None and withdrawn:
        # A rejected placement cannot establish the quality baseline for a
        # different song. Keep it for every other track and restored source.
        from .models import PlacementReturn
        disputed = set(PlacementReturn.objects.filter(track_id__in=[t.pk for t in tracks],
            asset_id__in=ids, restored_at=None).values_list('track_id', 'asset_id'))
    for track in tracks:
        item=by_track[str(track.pk)]
        old=assets.get(item.get('source_asset'))
        loc=selected[track.pk]
        if old and (track.pk, old.pk) in disputed and old.pk != loc.asset_id:
            continue
        new=loc.asset
        prefix=track_label(track)+' — '
        if directory is None and (not old or not all(old.technical.get(field)
                for field in ('effective_bit_depth','sample_rate','channels'))):
            return prefix+'historical source evidence is incomplete'
        equivalent=bool(old and metadata.equivalent(new,old,track.pk))
        action,reason=prior_source_decision(new,old,item,equivalent)
        if action=='blocked':return prefix+reason
        if action=='upgrade':
            if refresh_only:return prefix+'metadata refresh cannot replace or re-encode audio'
            continue
        if directory is None:
            # Rebuilding a missing album never reuses a historical derivative.
            # Its placement, source lineage and quality still govern the rebuild.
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


def _verified_source(track,selected,config,*,observations=None):
    """Resolve the chosen bytes without letting path order decide quality or identity."""
    first=selected[track.pk]
    root=config['PRE_SHARE_DIRECTORY_PATH']
    patterns=exclusion_patterns(config['DISCOVERY_EXCLUDE_GLOBS'])

    def locations():
        yield first
        # A healthy first observation needs no extra database round trip.
        yield from Location.objects.filter(track_id=track.pk,asset_id=first.asset_id,
            role='pre-share',root=root,present=True).exclude(pk=first.pk).select_related('asset').order_by('pk').iterator()

    for loc in locations():
        if (loc.track_id!=track.pk or loc.role!='pre-share' or loc.root!=root or not loc.present
                or loc.asset_id!=first.asset_id or loc.asset.sha256!=first.asset.sha256
                or source_eligibility_issue(loc.asset)):
            continue
        try:
            if excluded_path(loc.relative_path,patterns):continue
            path=checked_path(loc,config)
            with os.fdopen(os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK),'rb') as stream:
                info=os.fstat(stream.fileno())
                if (not stat.S_ISREG(info.st_mode) or not observation_matches(info,loc.signature,loc.portable_signature)
                        or hashlib.file_digest(stream,'sha256').hexdigest()!=first.asset.sha256
                        or signature(info)!=signature(os.fstat(stream.fileno()))
                        or checked_path(loc,config)!=path or signature(path.lstat())!=signature(info)
                        or path.lstat().st_ctime_ns!=info.st_ctime_ns):
                    continue
        except (ValueError,OSError):
            continue
        selected[track.pk]=loc
        if observations is not None:
            observations[loc.pk]=(loc.track_id,loc.asset_id,loc.generation,loc.relative_path,
                loc.signature,loc.portable_signature,signature(info),info.st_ctime_ns)
        return loc,path
    raise ValueError(track_label(track)+' — no current verified path for the selected pre-share bytes. Reconcile the library.')


def _profile_inputs(edition,pid,tracks,selected,config,*,observations=None,sources=None,timing=None):
    """Use the original manifest signature format for both staging and recovery."""
    policy=metadata_policy.for_output(pid)
    family='vorbis' if pid.startswith('flac') else 'id3'
    rule=policy['artwork']['front']
    candidates,_=artwork.candidates(edition,config,remote=rule['mode'] not in ('ignore','force_remove'),
        targets=bool(metadata_policy.artwork_target(rule) and (rule['size_kb'] or rule['dimensions'])))
    totals=Counter(t.disc for t in tracks)
    discs=max(totals)

    def plan_for(track,source):
        asset=selected[track.pk].asset
        inventory,pictures = ((portable_tags.read(source), None) if sources is None else
                              sources.inventory(track,selected[track.pk],source,timing))
        return output_metadata.plan(track,asset,inventory,pid,source_pictures=pictures,
            family=family,policy=policy,derivative=True,marker=lossless_marker(asset,pid),
            totals=(discs,totals[track.disc]),path=source,candidates=candidates,
            analysis_mode=config['LOCAL_AUDIO_ANALYSIS'])

    signatures={}
    for track in tracks:
        _,source=_verified_source(track,selected,config,observations=observations)
        signatures[track.pk]=plan_for(track,source)['signature']
    sig=manifest_hash([{'track':str(t.pk),'asset':str(selected[t.pk].asset_id),
                        'metadata':signatures[t.pk]} for t in tracks])
    return sig,signatures,plan_for,policy,family


def _publication_name(track,pid,rule,previous=None):
    if previous:
        return previous
    from . import naming
    suffix='.'+conversion.PROFILES[pid][0]
    if rule['preset']=='custom':
        return naming.filename(track,suffix,rule)
    return f'{track.disc}-{track.position:02d} - '+retention.component(track.title)+suffix


def publication_names(relative,pid,rule,tracks,config,previous=None):
    """Preview and installation share the same output checks, including profile and suffix."""
    from . import naming
    names={}
    for track in tracks:
        old_name=(previous or {}).get(str(track.pk),{}).get('name')
        name=_publication_name(track,pid,rule,old_name)
        if not name or Path(name).name!=name:
            raise ValueError('Invalid publication filename. Existing audio preserved.')
        naming.require_discoverable(str(Path(relative)/name),config)
        names[track.pk]=name
    if len({name.casefold() for name in names.values()})!=len(names):
        raise ValueError('Publication filename collision. Existing audio preserved.')
    return names


PUBLICATION_SETTINGS=('MEDIA_WRITE_ENABLED','PRE_SHARE_DIRECTORY_PATH','JELLYFIN_MUSIC_LIBRARY_DIRECTORY_PATH',
                      'SHARE_DIRECTORY_PATH','SHARE_NAMING_POLICY','LOCAL_AUDIO_ANALYSIS','DISCOVERY_EXCLUDE_GLOBS')


def _asset_revision(asset):
    return manifest_hash([str(asset.pk),asset.sha256,asset.size,asset.pcm_sha256,asset.technical,asset.quality])


def _input_revision(tracks,selected,config,policy):
    # Bind bytes and screening, not the first pathname. Another verified
    # copy of the same bytes on this placement remains a valid source.
    return {'version':1,
            'sources':manifest_hash([[str(t.pk),_asset_revision(selected[t.pk].asset)] for t in tracks]),
            'policy':manifest_hash([policy,{k:config[k] for k in PUBLICATION_SETTINGS}])}


def _catalog_revision(edition,tracks,selected):
    """Compact revision of the inputs read by the tag planner, without media I/O."""
    from .models import MetadataFact,MetadataLink,Medium
    tids=[t.pk for t in tracks]
    recordings={t.recording_id for t in tracks}
    artists={t.recording.artist_id for t in tracks} | {edition.album_artist_id}
    artists.discard(None)
    works=list(MetadataLink.objects.filter(recording_id__in=recordings,role='performance',
        target_work__isnull=False).order_by('pk').values_list('pk','target_work_id'))
    subjects=(Q(track_id__in=tids)|Q(recording_id__in=recordings)|Q(edition=edition)|Q(album_id=edition.album_id)
              |Q(artist_id__in=artists)|Q(asset_id__in={v.asset_id for v in selected.values()})
              |Q(medium_id__in=list(Medium.objects.filter(edition=edition).values_list('pk',flat=True)))
              |Q(work_id__in={work for _,work in works}))
    facts=MetadataFact.objects.filter(subjects,selected=True).order_by('pk').values_list('pk','digest')
    ids=set(tids)|recordings|artists|{edition.pk,edition.album_id}
    mappings=ExternalIdentity.objects.filter(provider='musicbrainz',entity_id__in=ids).order_by('pk').values_list(
        'kind','entity_id','external_id')
    return manifest_hash([
        [edition.roster_revision,edition.local_state,edition.title,edition.date,edition.country,
         str(edition.album_id),str(edition.album_artist_id),edition.album_artist_credit,edition.manual_fields,
         edition.album_artist.name if edition.album_artist else '',edition.provenance.get('artwork_review')],
        [[str(t.pk),t.disc,t.position,t.title,t.manual_fields,t.provenance,str(t.recording_id),
          t.recording.title,t.recording.manual_fields,t.recording.provenance,str(t.recording.artist_id),
          t.recording.artist.name if t.recording.artist else ''] for t in tracks],
        [[pk,str(work)] for pk,work in works],list(facts),[[k,str(pk),v] for k,pk,v in mappings]])


def _lock_sources(edition_id,config,prior,observations):
    """Follow analysis writers' asset order. Include competitors and prior versions."""
    from . import identity
    rows=Location.objects.filter(track__edition_id=edition_id,role='pre-share',
        root=config['PRE_SHARE_DIRECTORY_PATH'],present=True,asset__isnull=False)
    ids=rows.values('asset_id')
    if prior:
        ids=ids.union(AudioAsset.objects.filter(pk__in=prior).values('pk'),all=True)
    assets=AudioAsset.objects.filter(pk__in=ids).select_for_update().order_by('pk')
    locked=set()
    for asset in assets.iterator():
        locked.add(asset.pk)
        if asset.pk in prior and prior[asset.pk]!=_asset_revision(asset):
            raise ValueError('Previous source evidence changed. Staged album preserved.')
    found=set()
    for loc in rows.select_for_update(of=('self',)).order_by('pk').defer('observed_tags').iterator():
        if loc.asset_id not in locked:
            raise ValueError('Competing publication sources changed. Staged album preserved.')
        if loc.pk in observations:
            if observations[loc.pk][:6]!=(loc.track_id,loc.asset_id,loc.generation,loc.relative_path,
                                          loc.signature,loc.portable_signature):
                raise ValueError('Verified source observation changed. Staged album preserved.')
            found.add(loc.pk)
    if found!=observations.keys() or not locked.issuperset(prior):
        raise ValueError('Verified publication source missing. Staged album preserved.')
    # Registration and enrichment take this lock before editing identities,
    # provider mappings and selected tag evidence.
    identity.lock_key('native-catalog-identity')
    return Edition.objects.select_for_update(of=('self',)).select_related('album_artist','album').get(pk=edition_id)


def recheck_unmoved(job,pub,op,config):
    """Validate an existing stage before its first move. Never replan an installation in progress."""
    from . import naming
    from .configuration import effective
    pid=pub.profile_id
    d=op.details
    if not Profile.objects.filter(pk=pid,enabled=True).exists():
        raise ValueError('Publication profile disabled. Staged album preserved.')
    edition=Edition.objects.select_related('album_artist','album').get(pk=job.edition_id)
    decision=edition.provenance.get('artwork_review',{})
    if decision.get('choice')=='upload' and any(item['name']=='cover.jpg' and item['sha256']!=decision.get('sha256')
                                               for item in d['manifest']):
        raise ValueError('Staged cover differs from the selected upload. Review artwork before retrying.')
    stage=Path(d['stage'])
    stage_identity=_identity(stage.lstat())
    tracks,selected,missing,conflicts,_=source_map(edition,config)
    if not tracks or missing or conflicts:
        raise ValueError('Current edition has missing or conflicting publication sources. Stage preserved.')
    if (check:=profile_summary(pid,tracks,selected))['blocked']:
        raise ValueError(check['error'])
    root=retention.role_root(config,'share')
    dest=root/album_relative(edition,pid,config)
    if str(dest)!=op.destination:
        raise ValueError('Publication destination changed since staging. Review the recorded operation.')
    rule=naming.policy(config,'share')
    previous=d.get('old_manifest')
    history=pub.details.get('manifest')
    if bool(history)!=bool(pub.details.get('directory')):
        raise ValueError('Previous publication evidence is incomplete. Staged album preserved.')
    relocated=d.get('old_directory',str(dest))!=str(dest)
    refresh='refresh_profiles' in job.result
    if refresh and (not previous or relocated or pid not in job.result['refresh_profiles']):
        raise ValueError('Staged album no longer matches the explicit metadata refresh.')
    if previous and (previous!=history or d.get('old_directory',str(dest))!=pub.details.get('directory')):
        raise ValueError('Recorded previous publication changed since staging.')
    prior_assets={}
    if history:
        old=recorded_directory(root,pub.details['directory'],pid)
        if old!=dest:
            expected={'old':str(old),'new':str(dest),'manifest':manifest_hash(history)}
            if rule['preset']=='custom':expected['naming']=rule
            if not relocated or (job.result.get('relocation') or {}).get(pid)!=expected:
                raise ValueError('Relocation no longer matches the approved paths and previous manifest.')
        if issue:=prior_issue(pid,tracks,selected,history,prior_assets,refresh,old if previous else None):
            raise ValueError(issue)
    elif quality_history(pub):
        if issue:=prior_issue(pid,tracks,selected,quality_history(pub),prior_assets,refresh,None,
                withdrawn='withdrawn_tracks' in pub.details['previous_install']):
            raise ValueError(issue)
    quality = quality_revision(pub, prior_assets)
    if 'prior_quality' in d and quality != d['prior_quality']:
        raise ValueError('Previous source quality changed since staging. Review the operation.')
    entries=[item for item in d['manifest'] if item.get('track')]
    staged={item['track']:item for item in entries}
    if len(entries)!=len(tracks) or set(staged)!={str(t.pk) for t in tracks}:
        raise ValueError('The staged track list differs from the current edition.')
    names={v['track']:v['name'] for v in (previous or []) if v.get('track') and not relocated}
    for track in tracks:
        key=str(track.pk)
        item=staged[key]
        asset=selected[track.pk].asset
        if (item.get('source_asset')!=str(asset.pk)
                or item.get('name')!=_publication_name(track,pid,rule,names.get(key))
                or item.get('lossless_check')!=lossless_marker(asset,pid)
                or item.get('source_lossless')!=asset.quality['lossless']):
            raise ValueError(track_label(track)+' — staged source, screening or filename changed.')
    prior={a.pk:_asset_revision(a) for a in prior_assets.values()}
    catalog=_catalog_revision(edition,tracks,selected)
    observations={}
    screened={t.pk:_asset_revision(selected[t.pk].asset) for t in tracks}
    sig,_,_,policy,_=_profile_inputs(edition,pid,tracks,selected,config,observations=observations)
    revision=_input_revision(tracks,selected,config,policy)
    # Older stages retain the original signature and per-track comparisons.
    # Do not invent a historical revision for them.
    if (sig!=d.get('source_signature') or ('input_revision' in d and d['input_revision']!=revision)
            or any(screened[t.pk]!=_asset_revision(selected[t.pk].asset) for t in tracks)):
        raise ValueError('Source metadata or publication policy changed. Staged album preserved.')

    @contextmanager
    def admission():
        # Conversion, hashing, probing, provider calls and directory sync all
        # run outside this lock. Keep writers fenced through the first rename.
        with transaction.atomic():
            Control.objects.select_for_update().get(pk=1)
            with retention.claim_guard(job,operation=op):
                current=effective()
                if (any(current[k]!=config[k] for k in PUBLICATION_SETTINGS)
                        or not Profile.objects.select_for_update().filter(pk=pid,enabled=True).exists()
                        or metadata_policy.for_output(pid)!=policy):
                    raise ValueError('Publication settings changed. Staged album preserved.')
                locked=_lock_sources(edition.pk,current,prior,observations)
                current_pub = Publication.objects.select_for_update().get(pk=pub.pk)
                if (current_pub.updated_at != pub.updated_at or quality_revision(current_pub, prior_assets) != quality
                        or publication_path_intents(root,dest,Path(d.get('old_directory',str(dest)))).exclude(pk=op.pk).exists()):
                    raise ValueError('Previous publication or destination changed during admission.')
                _require_copy_review(job, current_pub, locked, current, op)
                roster,choices,missing,conflicts,_=source_map(locked,current)
                if (not roster or missing or conflicts or _input_revision(roster,choices,current,policy)!=revision
                        or _catalog_revision(locked,roster,choices)!=catalog):
                    raise ValueError('Publication sources or catalog evidence changed. Staged album preserved.')
                if not FileOperation.objects.select_for_update().filter(pk=op.pk,job=job,state='pending',
                        updated_at=op.updated_at,details=op.details,source=op.source,destination=op.destination,
                        expected_sha256=op.expected_sha256,resource_key=op.resource_key).exists():
                    raise ValueError('Publication operation changed. Staged album preserved.')
                check_registration(root,dest,d['manifest'])
                for loc in selected.values():
                    info=checked_path(loc,current).lstat()
                    if observations[loc.pk][-2:]!=(signature(info),info.st_ctime_ns):
                        raise ValueError('Source changed after verification. Staged album preserved.')
                _require_stage(op, _album_snapshot(stage))
                if _identity(stage.lstat())!=stage_identity:
                    raise ValueError('Staged album changed during publication checks.')
                yield
    return admission


def prior_external_busy(pub, *, operation=None):
    prior = pub.details.get('external_destination')
    if not prior or pub.details.get('manifest'):
        return False
    root = Path(prior['root'])
    return publication_path_intents(root, root / prior['relative']).exclude(pk=operation).exists()


def observe_external(job, pub, tracks, selected, config, root, dest):
    """A successful observation records audio satisfaction only, never installation."""
    from . import external_publication as ext
    from .configuration import effective
    import subprocess

    pid = pub.profile_id
    report = {}
    proofs = {}
    observations = {}
    previous = pub.details.get('external_proofs') or {}
    if not isinstance(previous, dict):
        previous = {}
    def placements(items):
        return [(t.pk, t.disc, t.position, t.recording_id) for t in items]
    reason = 'Destination could not be inspected safely'
    try:
        history = quality_history(pub)
        prior_assets = {}
        if history and (issue := prior_issue(pid, tracks, selected, history, prior_assets, False, None)):
            state(pub, 'upgrade_pending', error=issue)
            return
        prior = {a.pk: _asset_revision(a) for a in prior_assets.values()}
        inventory = ext.inspect(root, dest, tracks, config, history=history)
        report = {**inventory.counts, **inventory.issues}
        if inventory.issues:
            reason = 'Existing album needs review: ' + ', '.join(sorted(inventory.issues))
            raise ValueError()
        if prior_external_busy(pub) or publication_path_intents(root, dest).exists():
            reason = 'Unresolved destination operation'
            raise ValueError()
        for track in tracks:
            retention.require_claim(job)
            reason = track_label(track) + ' — source or existing audio could not be verified'
            loc, source = _verified_source(track, selected, config, observations=observations)
            path, row = inventory.audio[track.pk]
            key = str(track.pk)
            proofs[key] = ext.verify_track(pid, source, loc, path, row,
                inventory.snapshot[path.name], config, previous.get(key))

        reason = 'Catalog, source or destination changed during verification'
        if ext.revision(ext.snapshot(dest)) != inventory.snapshot:
            raise ValueError()
        with transaction.atomic():
            Control.objects.select_for_update().get(pk=1)
            with retention.claim_guard(job):
                current = effective()
                if (any(current[k] != config[k] for k in PUBLICATION_SETTINGS)
                        or not Profile.objects.select_for_update().filter(pk=pid, enabled=True).exists()):
                    raise ValueError()
                from .association_guard import fence
                fence(decision=True)
                locked = _lock_sources(job.edition_id, current, prior, observations)
                roster, choices, missing, conflicts, _ = source_map(locked, current)
                if (missing or conflicts or placements(roster) != placements(tracks)
                        or any(_asset_revision(choices[t.pk].asset) != _asset_revision(selected[t.pk].asset)
                               for t in roster)
                        or root / album_relative(locked, pid, current) != dest
                        or prior_external_busy(pub) or publication_path_intents(root, dest).exists()
                        or ext.registration_revision(ext.registrations(root, dest, lock=True)) != inventory.registrations
                        or not Publication.objects.select_for_update().filter(pk=pub.pk, updated_at=pub.updated_at).exists()):
                    raise ValueError()
                for loc in selected.values():
                    info = checked_path(loc, current).lstat()
                    if observations[loc.pk][-2:] != (signature(info), info.st_ctime_ns):
                        raise ValueError()
                if (ext.stamp(dest.lstat()) != inventory.snapshot['']
                        or any(ext.stamp(path.lstat()) != inventory.snapshot[path.name]
                               for path, _ in inventory.audio.values())):
                    raise ValueError()
                if pub.details.get('manifest'):
                    # Retain the original evidence outside the active write contract.
                    previous_install = {k: pub.details[k] for k in (
                        'manifest','directory','source_signature','metadata_summary') if k in pub.details}
                    pub.details = {k:v for k,v in pub.details.items() if k not in previous_install}
                    pub.details['previous_install'] = previous_install
                    Event.objects.create(job=job, kind='publication_ownership_changed',
                        message='Earlier installation retained as read-only history',
                        data={'profile': pid, 'publication': pub.pk, 'previous_install': previous_install})
                from . import naming
                observation = {
                    'root': str(root), 'relative': str(dest.relative_to(root)), 'profile': pid,
                    'edition': str(locked.pk), 'naming': naming.policy(current,'share'),
                    'verified_at': timezone.now().isoformat(),
                    'registrations': dict(Counter('managed' if row.managed else 'adopted'
                                                  for _, row in inventory.audio.values())),
                    'placements': [{'track': str(t.pk), 'disc': t.disc, 'position': t.position,
                                    'recording': str(t.recording_id),
                                    'relative': inventory.audio[t.pk][1].relative_path,
                                    'generation': inventory.audio[t.pk][1].generation}
                                   for t in roster],
                }
                prior = pub.details.get('external_destination')
                if prior and (prior['root'], prior['relative']) != (observation['root'], observation['relative']):
                    Event.objects.create(job=job, kind='previous_external_destination',
                        message='Another external destination verified. Previous destination remains unmodified.',
                        data={'previous': prior, 'current': str(dest)})
                from .ownership import Ownership
                state(pub, Ownership.EXTERNAL.value, external_counts=report, external_proofs=proofs,
                      external_destination=observation)
                return
    except (OSError, ValueError, subprocess.SubprocessError, KeyError, TypeError) as exc:
        if isinstance(exc, ext.AudioMismatch):
            reason = track_label(track) + ' — ' + str(exc)
        elif isinstance(exc, subprocess.SubprocessError):
            reason += '. Audio tool could not complete the comparison'
        elif isinstance(exc, OSError) and exc.errno:
            reason += f' (file access error {exc.errno})'
        with retention.claim_guard(job):
            latest = Publication.objects.select_for_update().get(pk=pub.pk)
            if latest.updated_at != pub.updated_at:
                pub.details = latest.details
                reason = 'Publication changed during the check. Review current evidence'
            state(pub, 'conflict', error=reason + '. Existing files preserved.',
                  external_counts=report)


def external_copy_proposal(pub, edition, config, *, operation=None):
    """Describe a separate new installation. Never open or authorize the old path."""
    from . import naming
    prior = pub.details.get('external_destination')
    if (not isinstance(prior,dict) or not all(isinstance(prior.get(k),str) and prior[k] for k in ('root','relative'))
            or pub.details.get('manifest') or pub.details.get('directory')
            or prior.get('edition') != str(edition.pk) or prior.get('profile') != pub.profile_id
            or not config['MEDIA_WRITE_ENABLED'] or edition.local_state == 'draft'):
        return None
    root = retention.role_root(config, 'share')
    dest = retention.safe_path(root, album_relative(edition, pub.profile_id, config))
    previous_root = Path(prior['root'])
    old = previous_root / prior['relative']
    if (not previous_root.is_absolute() or Path(prior['relative']).is_absolute()
            or '..' in old.parts or old == dest or dest in old.parents or old in dest.parents):
        return None
    try:
        info = dest.lstat()
    except FileNotFoundError:
        pass
    else:
        # Only the fallback rename's own pinned reservation may exist.
        # A pre-existing empty directory never qualifies as a free path.
        if (not operation or operation.details.get('install_phase')!='install_reserved'
                or operation.details.get('install_reservation')!={**_identity(info),'path':str(dest)}):
            return None
        with retention.open_directory(dest) as fd:
            if not os.path.samestat(info,os.fstat(fd)) or os.listdir(fd):
                return None
    if (Location.objects.filter(role='share', root=str(root), present=True,
            **retention.folder_prefix(str(dest.relative_to(root))+'/')).exists()
            or publication_path_intents(previous_root, old).exists()
            or publication_path_intents(root, dest).exclude(pk=operation.pk if operation else None).exists()):
        return None
    return {'old': str(old), 'new': str(dest), 'naming': naming.policy(config, 'share'),
            'observation': manifest_hash(prior)}


def _require_copy_review(job, pub, edition, config, op):
    prior = pub.details.get('external_destination')
    expected = op.details.get('external_copy')
    if prior and not pub.details.get('manifest') and str(Path(prior['root'])/prior['relative']) != op.destination and not expected:
        raise ValueError('New external copy requires staff review.')
    if expected and ((job.result.get('external_copy') or {}).get(pub.profile_id) != expected or
            external_copy_proposal(pub, edition, config, operation=op) != expected):
        raise ValueError('Reviewed external copy changed. Preserve the stage and inspect both paths.')


@worker_runtime.decorate('Build and verify publication profile')
def profile_run(job,pub,tracks,selected,config,cover,refresh_only=False,*,destinations,timing,sources):
    root=retention.role_root(config,'share')
    if bool(pub.details.get('manifest'))!=bool(pub.details.get('directory')):
        state(pub,'upgrade_pending',error='Previous publication evidence is incomplete. Review before rebuilding.')
        return
    relative=album_relative(job.edition,pub.profile_id,config)
    from . import naming
    naming_rule=naming.policy(config,'share')
    destination=retention.safe_path(root,relative)
    old=recorded_directory(root,pub.details['directory'],pub.profile_id) if pub.details.get('manifest') else destination
    destinations[pub.profile_id] = str(old)
    prior_external = pub.details.get('external_destination')
    changed_external = (prior_external and not pub.details.get('manifest') and not refresh_only
                        and (prior_external.get('root'), prior_external.get('relative')) != (str(root), str(relative)))
    approval = job.result.get('external_copy', {}).get(pub.profile_id)
    if changed_external:
        paths = {'old': str(Path(prior_external['root']) / prior_external['relative']), 'new': str(destination)}
        pub.details = {**pub.details, 'external_paths': paths}
        if not approval:
            destinations[pub.profile_id] = paths['old']
    if prior_external_busy(pub):
        state(pub, 'conflict', error='Previous external destination has an unresolved operation.')
        return
    if approval and external_copy_proposal(pub, job.edition, config) != approval:
        state(pub, 'upgrade_pending', error='Separate copy review changed. Inspect both locations again.')
        return
    if changed_external and not approval and not os.path.lexists(destination):
        state(pub, 'upgrade_pending', error='External album path changed. Review the last verified location and current naming before creating another copy.')
        return
    relocated=old!=destination
    relocation=job.result.get('relocation',{})
    # Reject drift before even creating destination parents. A relocation
    # that no longer changes directories cannot become a normal rebuild.
    if relocation or relocated:
        expected={'old':str(old),'new':str(destination),'manifest':manifest_hash(pub.details.get('manifest'))}
        if naming_rule['preset']=='custom':expected['naming']=naming_rule
        if not relocated or relocation.get(pub.profile_id)!=expected:
            state(pub,'upgrade_pending',error='Album naming or publication changed. Review share relocation again on the album page.')
            return
    # Reject excluded folder components before creating any parents. Actual
    # filenames, including retained historical names, are checked below.
    from .discovery import excluded
    patterns=exclusion_patterns(config['DISCOVERY_EXCLUDE_GLOBS'])
    if any(excluded(part,patterns) for part in Path(relative).parts):
        raise ValueError('Publication folder is excluded by discovery. Review naming and exclusion settings.')
    # A new nested custom layout must not create an album beneath an existing album.
    if naming_rule['preset']=='custom':
        for parent in destination.parents:
            if parent in (root,root/pub.profile_id):break
            if parent.is_dir() and any(p.is_file() for p in parent.iterdir()):
                raise ValueError('A parent directory already contains files; choose a non-overlapping layout')
    # Make only parent directories; the album directory is created by atomic rename.
    retention.require_claim(job)
    dest=retention.safe_path(root,str(Path(relative).parent/'placeholder'),create=not refresh_only).parent/Path(relative).name
    destination_key=publication_resource_key(root,dest)
    with destination_locks(dest,old,Path(paths['old']) if changed_external else old):
        if approval and external_copy_proposal(pub, job.edition, config) != approval:
            state(pub, 'conflict', error='Reviewed copy destination changed. Both locations preserved.')
            return
        # Occupied ordinary targets go through the same inventory as staff preview.
        ordinary = not refresh_only and not relocated and not approval
        occupied = present(dest) if ordinary else False
        if not (ordinary and occupied) and not catalog_destination_free(root,dest,job.edition):
            state(pub,'conflict',error='Another or unresolved catalog placement requires inspection')
            return
        pending=FileOperation.objects.filter(job=job,destination=str(dest),details__profile=pub.profile_id,state='pending').first()
        if pending:
            complete_intent(job,pub,pending,dest,config)
            return
        if publication_path_intents(root, dest, old).exists():
            state(pub, 'conflict', error='Another operation requires destination review')
            return

        def unchanged(message=''):
            with retention.claim_guard(job):
                if publication_path_intents(root, dest, old).exists():
                    state(pub,'conflict',error='Another operation requires destination review')
                else:
                    timing.add('unchanged')
                    state(pub,'published',error=message)

        prior_assets={}
        if refresh_only and (relocated or not pub.details.get('manifest') or not os.path.lexists(old)):
            state(pub,'upgrade_pending',error='Metadata refresh requires the existing unchanged manager-owned album directory')
            return
        verified_old = None
        if ordinary and occupied:
            history = pub.details.get('manifest')
            if history and not ownership_issue(pub, root, dest, history) and stat.S_ISDIR(dest.lstat().st_mode):
                try:
                    verified_old = _verified_album(dest, history)
                except queue.PublicationMoveHold:
                    pass
            if verified_old is None:
                destinations[pub.profile_id] = str(dest)
                observe_external(job, pub, tracks, selected, config, root, dest)
                return
        if changed_external and not approval:
            state(pub, 'upgrade_pending', error='External destination unavailable. Review previous location.')
            return
        # Snapshot the same desired text used by conversion and the read-back
        # check. Per-profile category/inheritance changes affect this signature.
        analysis_mode=config['LOCAL_AUDIO_ANALYSIS']
        with timing.measure('planning'):
            sig,signatures,plan_for,policy,family=_profile_inputs(job.edition,pub.profile_id,tracks,selected,config,sources=sources,timing=timing)
        input_revision=_input_revision(tracks,selected,config,policy)
        old_manifest=None
        artwork_only=False
        if relocated:
            if os.path.lexists(dest) or not prior_owned(pub,root,old,pub.details['manifest']) or not catalog_destination_free(root,old,job.edition):
                state(pub,'conflict',error='New path occupied or previous manager installation cannot be established; original preserved')
                return
        if os.path.lexists(old):
            if verified_old is not None:
                _require_snapshot(old, verified_old)
                timing.add('album_hash_passes_saved')
            elif not pub.details.get('manifest') or not check_directory(old,pub.details['manifest']):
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
                    unchanged()
                    return
                artwork_only=True
        if (relocated or refresh_only) and not old_manifest:
            state(pub,'conflict',error='Previous publication missing. Cannot relocate or refresh.')
            return
        if old_manifest is None and quality_history(pub):
            if issue:=prior_issue(pub.profile_id,tracks,selected,quality_history(pub),prior_assets,False,None,
                    withdrawn=not pub.details.get('manifest') and 'withdrawn_tracks' in pub.details.get('previous_install', {})):
                state(pub,'upgrade_pending',error=issue)
                return
        if publication_path_intents(root,dest,old).exists():
            state(pub,'conflict',error='Another publication owns pending destination')
            return
        old_tracks={v['track']:v for v in (old_manifest or []) if v.get('track')}
        # Match the album tags that are already on verified derivatives. Only
        # carry analysis forward when the complete ordered audio set is intact.
        reusable = {t.pk for t in tracks if (prior:=old_tracks.get(str(t.pk)))
                    and (asset:=prior_assets.get(prior['source_asset']))
                    and metadata.equivalent(selected[t.pk].asset,asset,t.pk)}
        same_sources = bool(tracks) and len(reusable)==len(tracks) and list(old_tracks)==[str(t.pk) for t in tracks]
        prior_album = {}
        if same_sources and metadata_policy.includes(policy,'analysis'):
            candidate = next(iter(old_tracks.values())).get('album_measurements',{})
            if (isinstance(candidate,dict) and set(candidate)=={'replaygain_album_gain','replaygain_album_peak'}
                    and all(v.get('album_measurements')==candidate and (analysis_mode=='none' or
                        (v.get('measurements',{}).get('version')==measurements.VERSION
                         and v['measurements'].get('mode')==analysis_mode)) for v in old_tracks.values())):
                prior_album = candidate
        names=publication_names(relative,pub.profile_id,naming_rule,tracks,config,None if relocated else old_tracks)
        stage=dest.parent/('.mm-publish-'+str(job.pk)+'-'+uuid.uuid4().hex)
        with retention.claim_guard(job):
            journal=MaintenanceEvent.objects.create(kind='publication_stage',state='staging',details={'job':str(job.pk),'stage':str(stage),'manifest':[]})
        def save_stage(*fields):
            with retention.claim_guard(job):
                with timing.measure('journal'):
                    journal.save(update_fields=[*fields,'updated_at'])
        stage.mkdir(mode=0o755)
        receipt = {'parent': stage.parent.lstat().st_ino, 'inode': _identity(stage.lstat())['inode'], 'files': {}}
        journal.details['stage_receipt'] = receipt
        save_stage('details')

        def remember(path):
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode):
                raise ValueError('Unexpected staging entry')
            receipt['files'][path.name] = portable_signature(info)

        manifest=[]
        used_names=set()

        def save_output(item):
            # Until installation, cleanup requires the ordered names, byte hashes
            # and exact stage receipt. Persist the full evidence once at sealing.
            compact = {'name': item['name'], 'sha256': item['sha256']}
            journal.details['manifest'].append(compact)
            save_stage('details')
        try:
            if artwork_only:
                # Already verified by the existing manifest, no audio encoding.
                for item in old_manifest:
                    if item['name']=='cover.jpg':continue
                    source=old/item['name'];out=stage/item['name']
                    if source.is_symlink() or retention.digest(source)!=item['sha256']:
                        raise ValueError('Existing publication changed during artwork staging')
                    retention.require_claim(job)
                    os.link(source,out,follow_symlinks=False)
                    remember(out)
                    manifest.append(item)
                    save_output(item)
                    timing.add('staged')
                    timing.add('reused')
                    timing.progress()
            def prepare(track):
                with timing.measure('track_preparation'):
                    return prepare_track(track)

            def prepare_track(track):
                retention.require_claim(job)
                loc,source=_verified_source(track,selected,config)
                name=names[track.pk]
                if not name or name.casefold() in used_names or (stage/name).exists():
                    raise ValueError('Publication filename collision; existing audio preserved')
                used_names.add(name.casefold())
                out=stage/name
                tag_plan=plan_for(track,source)
                if tag_plan['signature']!=signatures[track.pk]:
                    raise ValueError('Source metadata or policy changed during publication')
                connections.close_all()
                prior=old_tracks.get(str(track.pk))
                edited = None
                if track.pk in reusable:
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
                    measurements.apply(tag_plan,measured,family,policy,album=prior_album)
                    original = previous.lstat()
                    before=metadata.proof(previous)
                    linked = output_metadata.matches(previous,tag_plan)
                    if linked:
                        retention.require_claim(job)
                        os.link(previous,out,follow_symlinks=False)
                        if not os.path.samestat(original,out.lstat()) or not stat.S_ISREG(original.st_mode):
                            raise ValueError('Prior derivative changed during reuse')
                        timing.add('linked')
                    else:
                        with space.reserve(config,path=stage,media=previous.stat().st_size+sum(len(p['data']) for p in tag_plan['pictures'])+2*1024*1024):
                            created = output_metadata.private_copy(previous, out, receipt['inode'])
                            with output_metadata.private_edit(out, created, receipt['inode']) as pinned:
                                output_metadata.write(pinned, tag_plan)
                                edited = pinned.stat()
                    if ((not linked and metadata.proof(out)!=before)
                            or retention.digest(previous)!=prior['sha256'] or not output_metadata.matches(out,tag_plan)
                            or (linked and (not os.path.samestat(original,previous.lstat())
                                            or not os.path.samestat(original,out.lstat())))):
                        raise ValueError('Share text correction changed derivative audio or failed read-back')
                    result={k:v for k,v in prior.items() if k not in ('name','sha256','size','track','source_asset','omitted_source_tags')}
                    result['metadata_only_proof']=before
                    result['metadata_report']=tag_plan['report']
                    result['metadata_signature']=tag_plan['signature']
                    result['measurements']=measured
                    timing.add('reused')
                    return (track,loc,source,out,tag_plan), (result,edited)
                if refresh_only:
                    raise ValueError('Source equivalence changed; refusing explicit share re-encoding')
                return (track,loc,source,out,tag_plan), None

            def build(track, loc, source, out, tag_plan):
                from .erase_paths import temporary_directory
                artwork_bytes=sum(len(p['data']) for p in tag_plan['pictures'])
                try:
                    with ExitStack() as stack:
                        with timing.measure('admission'):
                            depth = conversion.PROFILES[pub.profile_id][1]
                            reduced = depth and loc.asset.technical['effective_bit_depth'] > depth
                            stack.enter_context(space.conversion(stage,loc.asset,config,artwork_bytes,reduced=reduced))
                        # Only the coordinator owns the worker claim and stage journal.
                        timing.add('active')
                        try:
                            with timing.measure('build'), temporary_directory(prefix='mm-pcm-') as work:
                                result = conversion.build(source,out,loc.asset.technical,pub.profile_id,
                                    tag_plan,Path(work),policy,analysis_mode,stage_inode=receipt['inode'],
                                    independent=bool(approval), facts=sources.facts(track,loc,source), timing=timing)
                            timing.add('built')
                            return result
                        finally:
                            timing.add('active', -1)
                finally:
                    connections.close_all()

            def record(item, built):
                retention.require_claim(job)
                track,loc,source,out,_ = item
                name = out.name
                result,edited = built
                with timing.measure('source_recheck'):
                    current_hash = retention.digest(source)
                if current_hash!=loc.asset.sha256:
                    raise publication_speed.SourceChanged('Source changed during conversion')
                sync(out)
                remember(out)
                if edited is not None:
                    output_metadata.check_private(out, edited, receipt['inode'])
                before = out.lstat()
                output_hash = retention.digest(out)
                after = out.lstat()
                if signature(after)!=signature(before) or after.st_ctime_ns!=before.st_ctime_ns:
                    raise ValueError('Output changed during hashing')
                if edited is None:
                    prior = old_tracks[str(track.pk)] if track.pk in reusable else None
                    origin = old/prior['name'] if prior else source
                    expected = prior['sha256'] if prior else loc.asset.sha256
                    if not os.path.samestat(origin.lstat(),after) or output_hash!=expected:
                        raise ValueError('Linked audio changed before journaling')
                manifest.append({'name':name,'sha256':output_hash,'size':out.stat().st_size,
                                 'track':str(track.pk),'source_asset':str(loc.asset_id),**result,
                                 'lossless_check':lossless_marker(loc.asset,pub.profile_id),
                                 'source_lossless':dict(loc.asset.quality['lossless'])})
                save_output(manifest[-1])
                timing.add('staged')

            if not artwork_only:
                width = min(4, len(tracks), space.conversion_limit(config))
                publication_speed.stage_tracks(tracks, prepare, build, record, width, timing.progress,
                                               reuse_candidate=lambda t: t.pk in reusable)
                timing.progress(force=True)
            if not artwork_only and metadata_policy.includes(policy,'analysis'):
                with timing.measure('album_analysis'):
                    album = prior_album or measurements.album([stage/v['name'] for v in manifest],
                                                              [v['technical'] for v in manifest],analysis_mode)
                for index,item in enumerate(manifest):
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
                            created = output_metadata.private_copy(out, temp, receipt['inode'])
                            with output_metadata.private_edit(temp, created, receipt['inode']) as pinned:
                                portable_tags.write(pinned, tags)
                                edited = pinned.stat()
                            if metadata.proof(temp)!=before or not portable_tags.matches(portable_tags.read(temp),tags):
                                raise ValueError('Album measurement tags changed audio or failed read-back')
                            sync(temp)
                            retention.require_claim(job)
                            with retention.open_directory(stage) as parent:
                                if (os.fstat(parent).st_ino != receipt['inode']
                                        or portable_signature(os.stat(out.name, dir_fd=parent, follow_symlinks=False)) != receipt['files'][out.name]):
                                    raise ValueError('Publication staging file changed before tag replacement')
                                output_metadata.check_private(temp, edited, receipt['inode'])
                                os.replace(temp.name, out.name, src_dir_fd=parent, dst_dir_fd=parent)
                            remember(out)
                            output_metadata.check_private(out, edited, receipt['inode'], after_edit=True)
                            sync(out)
                            item['sha256']=retention.digest(out);item['size']=out.stat().st_size
                        journal.details['manifest'][index]['sha256'] = item['sha256']
                        save_stage('details')
                    timing.progress()
                    item['metadata_signature']=manifest_hash({'base':item['metadata_signature'],'album':album,'measured':item['measurements']})
            # Use a validated safe master only; if it disappears during
            # staging, fall back to the recorded safe previous cover.
            try:picture=artwork.managed_picture(job.edition,config,cover)
            except artwork.ProtectedCover:picture=None
            if picture:
                retention.require_claim(job)
                out=stage/'cover.jpg';os.link(cover,out,follow_symlinks=False)
                artwork.master_record(job.edition, config, cover)
                if not os.path.samestat(cover.lstat(), out.lstat()):
                    raise ValueError('Cover link differs from the recorded Jellyfin installation')
                if out.is_symlink() or retention.digest(out)!=hashlib.sha256(picture['data']).hexdigest():raise ValueError('Jellyfin cover changed during staging')
                remember(out)
                manifest.append({'name':'cover.jpg','sha256':hashlib.sha256(picture['data']).hexdigest(),'size':len(picture['data'])})
            elif old_manifest and any(v['name']=='cover.jpg' for v in old_manifest):
                prior_cover=next(v for v in old_manifest if v['name']=='cover.jpg')
                previous=old/'cover.jpg'
                original = _prior_cover(pub, root, old, old_manifest)
                pic=artwork.read_cover(previous, prior_cover['sha256'])
                if pic and pic['mime']=='image/jpeg' and hashlib.sha256(pic['data']).hexdigest()==prior_cover['sha256']:
                    retention.require_claim(job)
                    linked=stage/'cover.jpg'
                    with retention.open_directory(old) as src, retention.open_directory(stage) as dst:
                        if (not os.path.samestat(original, retention.entry_info(src, previous.name))
                                or os.fstat(dst).st_ino != receipt['inode']):
                            raise ValueError('Cover or publication stage changed before linking.')
                        os.link(previous.name, linked.name, src_dir_fd=src, dst_dir_fd=dst, follow_symlinks=False)
                    if (not os.path.samestat(original, linked.lstat()) or
                            not os.path.samestat(original, _prior_cover(pub, root, old, old_manifest))
                            or retention.digest(linked)!=prior_cover['sha256']):
                        raise ValueError('Previous cover changed during staging')
                    remember(linked)
                    manifest.append(prior_cover)
                else:raise ValueError('Previous folder cover cannot be safely preserved. Existing publication left untouched.')
            if artwork_only and not any(v['name']=='cover.jpg' for v in manifest):
                # No audio or metadata change was required; do not replace a
                # published album merely because optional cover retrieval failed.
                journal.state='abandoned'
                save_stage('state')
                unchanged('Optional folder cover unavailable; previous publication preserved')
                return
            manifest=stored_manifest(manifest)
            journal.details={**journal.details,'manifest':manifest}
            save_stage('details')
            sync(stage,True);sync(stage.parent,True)
            stage_identity=_identity(stage.lstat())
            if (receipt['parent'] != stage.parent.lstat().st_ino or receipt['inode'] != stage_identity['inode']
                    or set(receipt['files']) != {item['name'] for item in manifest}
                    or any(portable_signature((stage/name).lstat()) != sig for name,sig in receipt['files'].items())):
                raise ValueError('Publication stage identity changed. Preserve all copies.')
            with retention.claim_guard(job):
                row=queue.owned(job)
                if publication_path_intents(root,dest,old).exists():
                    raise ValueError('Another pending or conflicting publication owns the destination')
                uid=uuid.uuid4()
                op=FileOperation.objects.create(id=uid,job=row,resource_key=destination_key,source=str(stage),destination=str(dest),
                    expected_sha256=manifest_hash(manifest),details={'edition':str(job.edition_id),'profile':pub.profile_id,
                        'stage':str(stage),'stage_identity':stage_identity,'album_move_version':1,
                        'manifest':manifest,'manifest_hash_version':2,'source_signature':sig,'input_revision':input_revision,
                        'old_manifest':old_manifest,'prior_quality':quality_revision(pub,prior_assets),
                        'external_copy':approval,
                        'old_directory':str(old) if old_manifest else str(dest),'relocation_approved':relocated,
                        'archive':str(old.parent/('.mm-previous-'+str(uid))) if old_manifest else None})
                journal.state='recorded';journal.save(update_fields=['state','updated_at'])
                state(pub,'installing',error='')
            with timing.measure('install'):
                complete_intent(job,pub,op,dest,config)
        except Exception:
            if journal.state=='staging':
                journal.state='abandoned'
                save_stage('state')
            # Unknown or partial unrecorded outputs are not removed automatically.
            raise

def scoped_result(result):
    return bool(result.get('relocation') or result.get('external_copy')
                or 'refresh_profiles' in result or result.get('metadata_request_id'))


def profile_blocker(value, scoped=False):
    return value != 'published' if scoped else value in ('conflict', 'upgrade_pending', 'failed')


def review_jobs():
    return Job.objects.filter(kind='publish').filter(
        Q(state='blocked') | Q(result__has_key='open_publication_history') | Q(result__unresolved_destinations__0__isnull=False))


def destination_history(job, *, retry=False, result=None):
    """Carry forward each attempt separately. Missing legacy paths stay unknown."""
    result = job.result if result is None else result
    history = [dict(item) for item in result.get('destination_history', [])]
    if 'destination_history' not in result:
        previous = dict(result.get('previous_blocks') or {})
        for pid in result.get('unresolved_destinations') or []:
            previous.setdefault(pid, None)
        for pid, path in previous.items():
            history.append(dict(attempt=None, profile=pid, path=path, outcome='previous block',
                                message='Earlier publication attempt', status='open'))
    attempt = result.get('profile_attempt', job.attempts - int(retry))
    known = {(entry['attempt'],entry['profile']) for entry in history}
    for pid, outcome in (result.get('profiles') or {}).items():
        if (attempt,pid) in known or not profile_blocker(outcome, scoped_result(result)):
            continue
        history.append(dict(attempt=attempt, profile=pid, path=(result.get('profile_destinations') or {}).get(pid),
                            outcome=outcome, message=(result.get('profile_errors') or {}).get(pid,''),
                            status='open'))
    return history


def save_history(job, history, *, result=None):
    result = job.result if result is None else result
    result['destination_history'] = history
    result.pop('previous_blocks', None)
    opened = {e['profile'] for e in history if e['status']=='open'}
    result['unresolved_destinations'] = sorted(opened)
    result['resolved_destinations'] = sorted({e['profile'] for e in history if e['status']=='resolved'} - opened)
    if opened:
        result['open_publication_history'] = True
    else:
        result.pop('open_publication_history', None)


def _satisfied_paths(row):
    """Recheck live eligibility and both job and path intents before resolving history."""
    from .configuration import effective
    if FileOperation.objects.filter(job=row, state__in=('pending','conflict')).exists():
        return {}
    edition = Edition.objects.select_for_update().only('local_state','publication_dirty').get(pk=row.edition_id)
    if edition.local_state=='draft' or edition.publication_dirty:
        return {}
    paths = row.result.get('profile_destinations') or {}
    outcomes = row.result.get('profiles') or {}
    config = effective()
    root = retention.role_root(config,'share')
    verified = {}
    pubs = Publication.objects.filter(edition_id=row.edition_id, profile__enabled=True,
                                      profile_id__in=paths).select_for_update(of=('self','profile')).select_related('profile')
    for pub in pubs.order_by('profile_id'):
        pid = pub.profile_id
        if row.finished_at and pub.updated_at > row.finished_at:
            continue
        if pub.state not in ('published','external') or pub.state != outcomes.get(pid):
            continue
        if pub.state == 'published':
            path = pub.details.get('directory') if pub.details.get('manifest') else None
        else:
            prior = pub.details.get('external_destination') or {}
            if (prior.get('root') != str(root) or prior.get('profile') != pid
                    or prior.get('edition') != str(row.edition_id) or not prior.get('relative')):
                continue
            path = str(root / prior['relative'])
        if (path and path == paths[pid] and Path(path).is_relative_to(root)
                and '..' not in Path(path).parts and not publication_path_intents(root,Path(path)).exists()):
            verified[pid] = path
    return verified


def _resolve(history, successor, paths):
    for entry in history:
        if entry['status']=='open' and entry['path'] and entry['path']==paths.get(entry['profile']):
            entry.update(status='resolved', resolved_by=str(successor.pk), resolved_attempt=successor.attempts)


def reconcile_blocks(row, outcomes):
    """Completion records a continuation, never locks the full publication history."""
    if (scoped_result(row.result) or not any(v in ('published','external') for v in outcomes.values())
            or not review_jobs().filter(edition_id=row.edition_id).exclude(pk=row.pk).exists()):
        return
    MaintenanceEvent.objects.create(kind='publication_history', state='pending',
        details={'job':str(row.pk),'attempt':row.attempts})


@transaction.atomic
def reconcile_batch():
    """One keyset page. A locked row is revisited even if no later job succeeds."""
    task = MaintenanceEvent.objects.select_for_update(skip_locked=True).filter(
        kind='publication_history',state='pending').order_by('updated_at','pk').first()
    if not task:
        return False
    data = task.details
    row = Job.objects.select_for_update(skip_locked=True).filter(pk=data['job']).first()
    if not row:
        task.save(update_fields=['updated_at'])
        return True
    task.state = 'done'
    if (row.state=='succeeded' and row.attempts==data['attempt'] and row.finished_at
            and not scoped_result(row.result) and (paths := _satisfied_paths(row))):
        candidates = review_jobs().filter(edition_id=row.edition_id, finished_at__lte=row.finished_at,
            state__in=['blocked','succeeded','failed']).exclude(pk=row.pk)
        if data.get('cursor'):
            candidates = candidates.filter(pk__gt=data['cursor'])
        page = list(candidates.order_by('pk').values_list('pk',flat=True)[:25])
        locked = {j.pk:j for j in candidates.filter(pk__in=page).select_for_update(skip_locked=True).order_by('pk')}
        pending = set(FileOperation.objects.filter(job_id__in=locked, state__in=['pending','conflict'])
                      .values_list('job_id',flat=True))
        for key in page:
            older = locked.get(key)
            if older is None:
                task.state = 'pending'
                continue
            if task.state != 'pending':
                data['cursor'] = str(key)
            if (key in pending or scoped_result(older.result)
                    or older.state=='blocked' and older.step!='publication_blocked'):
                continue
            history = destination_history(older)
            if not history:
                continue
            before = manifest_hash(older.result)
            _resolve(history, row, paths)
            save_history(older, history)
            if older.state=='blocked' and all(e['status']=='resolved' for e in history):
                older.state='superseded'
            elif manifest_hash(older.result)==before:
                continue
            older.save(update_fields=['state','result','updated_at'])
            Event.objects.create(job=older, kind='superseded' if older.state=='superseded' else 'destination_review',
                message='Compared historical destinations with a later publication',
                data={'replacement':str(row.pk),'unresolved':older.result['unresolved_destinations']})
        if len(page)==25:
            task.state='pending'
    task.save(update_fields=['details','state','updated_at'])
    return True


@worker_runtime.decorate('Publish eligible edition')
def process(job,config):
    if 'review_withdrawal' in job.result:
        from . import review_withdrawal
        return review_withdrawal.process(job, config)
    if not config['MEDIA_WRITE_ENABLED']:
        with transaction.atomic():
            row=queue.owned(job);row.step='publication_writes_disabled';queue.finish_locked(row,'blocked')
        return
    refresh_only='refresh_profiles' in job.result
    refresh_profiles=job.result.get('refresh_profiles',[])
    if refresh_only and (not isinstance(refresh_profiles,list) or not refresh_profiles or any(v not in conversion.PROFILES for v in refresh_profiles)):
        raise ValueError('Invalid metadata refresh profile selection')
    relocation=job.result.get('relocation',{})
    if not isinstance(relocation,dict) or (relocation and refresh_only):
        raise ValueError('Invalid share relocation scope')
    copies=job.result.get('external_copy', {})
    if (not isinstance(copies,dict) or copies and (len(copies)!=1 or refresh_only or relocation
            or any(k not in conversion.PROFILES or not isinstance(v,dict) or not v for k,v in copies.items()))):
        raise ValueError('Invalid independent copy scope')
    if job.result.get('metadata_request_id') and not refresh_only:
        raise ValueError('Metadata publication request is missing its profile scope')
    scoped=scoped_result(job.result)
    request_context={k:job.result[k] for k in ('refresh_profiles','metadata_request_id','external_copy') if k in job.result}
    edition=Edition.objects.select_related('album_artist','album').get(pk=job.edition_id)
    job.edition=edition
    with retention.resource_lock('native-edition:'+str(edition.pk)):
        edition.refresh_from_db()
        if FileOperation.objects.filter(job__edition=edition, details__kind='review_withdrawal',
                                        state__in=['pending','conflict']).exists():
            with transaction.atomic():
                row = queue.owned(job)
                row.step = 'withdrawal_blocked'
                queue.finish_locked(row, 'blocked', 'Finish the pending Share withdrawal first.')
            return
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
        fresh = not scoped and job.attempts == 1 and not FileOperation.objects.filter(job=job).exists()
        scheduled_art = not scoped and job.result.get('artwork_due_only') is True
        artwork_only = scheduled_art and not edition.publication_dirty and not job.result.get('artwork_expanded')
        if fresh and not scheduled_art:
            Edition.objects.filter(pk=edition.pk).update(publication_dirty=False)
        tracks,selected,missing,conflicts,issues=source_map(edition,config)
        request_context.update(track_count=len(tracks),missing=missing,conflicts=conflicts,source_issues=issues)
        pending_profiles=FileOperation.objects.filter(job=job,state__in=['pending','conflict']).values_list('details__profile',flat=True)
        from django.db.models import Q
        pending_names=list(pending_profiles)
        # Existing intents retain independent recovery authority. For new
        # work a signed move authorizes only the named published profiles.
        eligible=Q(enabled=True)
        if relocation or copies:
            eligible &= Q(name__in=list(relocation or copies))
        profiles=Profile.objects.filter(eligible|Q(name__in=pending_names))
        if refresh_only:profiles=profiles.filter(name__in=refresh_profiles)
        profiles=list(profiles.order_by('name'))
        if scheduled_art:
            request_context['folder_only']=job.result.get('folder_only') is True
            # Persist the decision before cover retrieval, including on the first
            # attempt. A resumed full evaluation must never shrink to a timer miss.
            revision = None
            if artwork_only and tracks and not missing and not conflicts and not pending_names:
                revision = manifest_hash([
                    _catalog_revision(edition, tracks, selected),
                    [[str(loc.pk),loc.generation,loc.relative_path,loc.signature,loc.portable_signature]
                     for loc in (selected[t.pk] for t in tracks)],
                    _input_revision(tracks, selected, config, [
                        [profile.name, profile.options, metadata_policy.for_output(profile.name)]
                        for profile in profiles])])
            artwork_only = bool(revision and job.result.get('artwork_revision',revision)==revision)
            request_context.update(artwork_due_only=True,artwork_revision=revision,
                                   artwork_expanded=not artwork_only)
            queue.checkpoint(job, 'artwork_checking', 0, {**job.result, **request_context})
        cover=None
        art_result={'status':'not evaluated','message':'Complete eligible sources are required.'}
        folder_only=bool(scheduled_art and (missing or conflicts or not tracks)
                         and job.result.get('folder_only') and not pending_names)
        if folder_only or (tracks and not missing and not conflicts):
            try:
                if scoped:
                    candidate=artwork.cover_path(edition,config)
                    cover=candidate if artwork.managed_picture(edition,config,candidate) else None
                else:cover=artwork.master(edition,config)
                if cover:
                    art_result={'status':'available','path':str(cover)}
                else:
                    art_result={'status':'unavailable','message':'No usable cover was installed. See the album artwork search history.'}
            except artwork.FrontDecisionNeeded as exc:
                local=edition.provenance.get('artwork_review',{}).get('choice')=='local'
                art_result={'status':'local only' if local else 'review artwork','message':str(exc)}
            except artwork.ProtectedCover as exc:
                art_result={'status':'protected','message':str(exc)}
            except Exception as exc:
                art_result={'status':'unavailable','message':'Cover retrieval or installation failed. Existing files were preserved.'}
                log.warning('Cover unavailable for %s (%s)',edition.pk,type(exc).__name__)
                Event.objects.create(job=job,kind='artwork_unavailable',message=art_result['message'])
        if not scoped:
            retry=bool(not edition.local_state and tracks and not cover and art_result['status']=='unavailable'
                       and (not missing and not conflicts or folder_only and Location.objects.filter(
                           track__edition=edition,role='jellyfin',managed=True,present=True,
                           root=config['JELLYFIN_MUSIC_LIBRARY_DIRECTORY_PATH'],asset__isnull=False).exists()))
            Edition.objects.filter(pk=edition.pk).update(
                artwork_retry_at=timezone.now()+timedelta(days=1) if retry else None)
        # A daily cover miss cannot clear or repeat an unchanged publication block.
        # Leave concurrent dirty notifications for the normal scheduler.
        if folder_only or (artwork_only and not cover and tracks and not missing and not conflicts):
            with transaction.atomic():
                row = queue.owned(job)
                row.step = 'artwork_checked'
                row.progress = 100
                row.result = {**request_context, 'artwork': art_result, 'artwork_only': True}
                queue.finish_locked(row, 'succeeded')
            return
        if scheduled_art and artwork_only:
            request_context['artwork_expanded'] = True
            queue.checkpoint(job, 'artwork_available', 0, {**job.result, **request_context})
        # A checkpoint for an earlier profile must not erase the check for
        # another profile whose recorded operation still needs recovery.
        checks={name:{**check,'basis':'recorded_before_recovery'}
                for name,check in job.result.get('profile_checks',{}).items()
                if name in pending_names and check}
        outcomes={}
        request_context['destination_counts'] = {}
        destinations = {}
        request_context['profile_destinations'] = destinations
        history = destination_history(job, retry=True)
        sources = publication_speed.Sources()
        request_context['publication_timing'] = {}
        request_context['profile_attempt'] = job.attempts
        if history:
            request_context.update(destination_history=history,
                unresolved_destinations=sorted({e['profile'] for e in history if e['status']=='open'}))
            if request_context['unresolved_destinations']:
                request_context['open_publication_history'] = True
        profile_errors={name:error for name,error in job.result.get('profile_errors',{}).items()
                        if name in pending_names and error}
        def checkpoint(profile,progress):
            result = {**request_context,'profiles':dict(outcomes),'profile_errors':dict(profile_errors),
                      'profile_checks':checks,'relocation':relocation,'artwork':art_result}
            if any(profile_blocker(value,scoped) for value in outcomes.values()):
                # Early failure can terminate this attempt before the final summary.
                save_history(job, destination_history(job, result=result), result=result)
            queue.checkpoint(job,'publishing_'+profile.name,progress,result)
        for i,profile in enumerate(profiles):
            if scoped:
                pub=Publication.objects.filter(edition=edition,profile=profile).first()
                if not pub:
                    outcomes[profile.name]='unavailable'
                    profile_errors[profile.name]='No recorded publication for this profile'
                    continue
            else:pub,_=Publication.objects.get_or_create(edition=edition,profile=profile)
            progress=round(100*i/max(1,len(profiles)))
            operations=FileOperation.objects.filter(job=job,details__profile=profile.name)
            pending=operations.filter(state='pending').first()
            if (copies and not pending and profile.name in copies and not operations.filter(state='conflict').exists()
                    and (completed := operations.filter(state='done', details__external_copy=copies[profile.name]).first())):
                # Completed copy recovery must never reissue a changed-path request.
                destination = copies[profile.name]['new']
                prior = pub.details.get('external_destination') or {}
                root = retention.role_root(config,'share')
                if (pub.details.get('directory') == completed.destination == destination and pub.state == 'published'
                        and pub.details.get('manifest') and pub.details['manifest']==completed.details.get('manifest')
                        and completed.details.get('manager_installed') is True and Path(destination).is_relative_to(root)
                        and manifest_hash(prior)==copies[profile.name]['observation']
                        and not publication_path_intents(Path(prior['root']), Path(copies[profile.name]['old'])).exists()
                        and not publication_path_intents(root,Path(destination)).exists()):
                    outcomes[profile.name]='published'
                    destinations[profile.name]=destination
                else:
                    outcomes[profile.name]='unavailable'
                    profile_errors[profile.name]='Independent copy changed after installation'
                continue
            if relocation and not pending and not operations.filter(state='conflict').exists():
                if profile.name not in relocation:
                    continue
                # Another profile may have failed after this relocation was
                # registered. Never reissue it as a new publication on retry.
                completed=operations.filter(state='done',details__relocation_approved=True).first()
                if completed:
                    if (pub.details.get('directory')==completed.destination and
                            pub.details.get('manifest')==completed.details.get('manifest') and
                            completed.destination==relocation[profile.name].get('new') and
                            not publication_path_intents(retention.role_root(config,'share'),
                                Path(completed.destination), Path(completed.details['old_directory'])).exists()):
                        outcomes[profile.name]='published'
                        if pub.details.get('profile_check'):
                            checks[profile.name]=pub.details['profile_check']
                    else:
                        outcomes[profile.name]='unavailable'
                        profile_errors[profile.name]='Publication changed after the recorded relocation'
                    continue
            if profile.name in pending_names and pub.details.get('profile_check'):
                checks.setdefault(profile.name,{**pub.details['profile_check'],'basis':'recorded_before_recovery'})
            if pending and pub.details.get('error'):
                profile_errors.setdefault(profile.name,pub.details['error'])
            checkpoint(profile,progress)
            phase='recovery' if pending else 'profile evaluation'
            try:
                if not pending and tracks and not missing and not conflicts:
                    checks[profile.name]=profile_summary(profile.name,tracks,selected)
                check=checks.get(profile.name,{})
                pub.details={**pub.details,'profile_check':check}
                if pending:
                    root=retention.role_root(config,'share')
                    recorded=Path(pending.destination)
                    if not recorded.is_absolute() or not recorded.is_relative_to(root):
                        raise ValueError('Recorded publication is outside configured share root')
                    dest=recorded_directory(root,str(recorded),profile.name)
                    destinations[profile.name] = str(dest)
                    previous=recorded_directory(root,pending.details.get('old_directory',str(dest)),profile.name)
                    with destination_locks(dest,previous):
                        complete_intent(job,pub,pending,dest,config)
                    phase='path follow-up'
                    try:changed_path=str(dest)!=str(root/album_relative(edition,profile.name,config))
                    except ValueError:changed_path=True
                    if changed_path:Edition.objects.filter(pk=edition.pk).update(publication_dirty=True)
                elif operations.filter(state='conflict').exists():
                    state(pub,'conflict',error='Recorded destination conflict; resolve and retry from job details')
                elif not tracks or missing or conflicts:
                    state(pub,'incomplete',missing=missing,conflicts=conflicts,source_issues=issues)
                elif check['blocked']:
                    state(pub,'incompatible',error=check['error'])
                else:
                    phase='profile preparation'
                    def report(sample):
                        # This is transient progress, never a recovery checkpoint.
                        request_context['publication_timing'][profile.name] = sample
                        fraction = sample['staged'] / (sample['total'] + 1)
                        percent = min(99, round(100 * (i + fraction) / len(profiles)))
                        with retention.claim_guard(job):
                            row = queue.owned(job)
                            row.result = {**row.result, 'publication_timing': request_context['publication_timing']}
                            row.progress = percent
                            row.save(update_fields=['progress','result','updated_at'])
                        space.release_worker_connection()

                    timing = publication_speed.ProfileTiming(len(tracks), report)
                    timing.progress()
                    try:
                        profile_run(job,pub,tracks,selected,config,cover,refresh_only=refresh_only,
                                    destinations=destinations,timing=timing,sources=sources)
                    finally:
                        request_context['publication_timing'][profile.name] = timing.snapshot()
            except Exception as exc:
                from .logfiles import diagnostic
                with transaction.atomic():
                    owner=queue.owned(job)
                    # A rolled-back registration can leave both Python
                    # instances ahead of the committed manifest and flags.
                    pub=Publication.objects.select_for_update().get(pk=pub.pk)
                    op=(operations.filter(pk=pending.pk).first() if pending else
                        operations.filter(state__in=['pending','conflict']).first())
                    if op and phase!='path follow-up':
                        step=op.details.get('install_phase')
                        phase=(step if isinstance(step,str) and re.fullmatch(r'[A-Za-z][A-Za-z0-9 _-]{0,79}',step)
                               else 'recovery' if pending else 'installation')
                    code=exc.errno if isinstance(exc,OSError) else None
                    failure={'profile':profile.name,'attempt':owner.attempts,'phase':phase,
                             'operation':str(op.pk) if op else None,'errno':code,'recovery':bool(pending)}
                    if isinstance(exc,queue.PublicationMoveHold):
                        failure['move_review'] = exc.code
                    label=phase
                    if op:label+=f' · operation {op.pk}'
                    if code is not None:label+=f' · errno {code}'
                    detail=diagnostic(exc).replace('\x00','') or type(exc).__name__
                    message=f'{label}\n{detail}'[:2000]
                    if not op or op.state=='pending':
                        state(pub,'failed',error=message,profile_check=checks.get(profile.name,{}))
                    outcomes[profile.name]=pub.state
                    profile_errors[profile.name]=message
                    Event.objects.create(job=owner,kind='publication_failure',message='Publication profile failed',data=failure)
                    checkpoint(profile,progress)
                raise
            outcomes[profile.name]=pub.state
            if pub.details.get('external_counts'):
                request_context['destination_counts'][profile.name] = pub.details['external_counts']
            if pub.details.get('error'):profile_errors[profile.name]=pub.details['error']
            else:profile_errors.pop(profile.name,None)
            # Preserve the last evaluated profile even if the next claim is interrupted.
            checkpoint(profile, min(99,round(100*(i+1)/len(profiles))))
        with transaction.atomic():
            row=queue.owned(job)
            if scoped:
                for name in relocation or copies or refresh_profiles:
                    if name not in outcomes:
                        outcomes[name]='not_enabled';profile_errors[name]='Profile is no longer enabled'
            blocked=any(profile_blocker(v,scoped) for v in outcomes.values())
            row.step='publication_blocked' if blocked else 'publication_incomplete' if not tracks or missing or conflicts else 'publication_complete' if 'published' in outcomes.values() else 'publication_evaluated'
            if not blocked and not scoped and 'external' in outcomes.values():
                row.step = 'publication_external'
            if refresh_only:row.step='share_metadata_blocked' if blocked else 'share_metadata_updated'
            row.progress=100
            row.result={**request_context,'profiles':outcomes,'profile_errors':profile_errors,'profile_checks':checks,'relocation':relocation,'artwork':art_result}
            history = destination_history(row)
            if history or row.attempts > 1:
                Event.objects.create(job=row, kind='publication_observation',
                    message='Publication attempt destinations and outcomes',
                    data={'attempt':row.attempts,'destinations':destinations,'profiles':outcomes,
                          'profile_errors':profile_errors})
            if history:
                if not scoped:
                    _resolve(history, row, _satisfied_paths(row))
                save_history(row, history)
            if (not scoped and not blocked and tracks and not missing and not conflicts
                    and not FileOperation.objects.filter(job=row,state__in=['pending','conflict']).exists()):
                reconcile_blocks(row, outcomes)
            queue.finish_locked(row,'blocked' if blocked else 'succeeded')
