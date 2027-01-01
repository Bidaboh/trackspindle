"""Staff-reviewed, database-only adoption after an unprovable first album rename."""
import json
import re
import uuid
from pathlib import Path

from django.core import signing
from django.db import transaction, IntegrityError
from django.utils import timezone
from django.utils.crypto import constant_time_compare

from . import association_guard, naming, publication as pub, retention
from .restore_dispatch import staff_allowed
from .discovery import observation_matches, path_key, portable_signature, signature
from .models import (AudioAsset, Control, Event, FileOperation, Job, Location,
                     MaintenanceEvent, Profile, Publication)


def _paths(op, config):
    d = op.details
    root = retention.role_root(config, 'share')
    dest = pub.recorded_directory(root, op.destination, d['profile'])
    stage = Path(op.source)
    reservation = d.get('install_reservation')
    if (op.job.kind != 'publish' or op.job.state not in ('failed','queued','blocked')
            or op.state != 'pending' or pub.scoped_result(op.job.result)
            or d.get('install_phase') != 'install_reserved' or d.get('album_move_version') != 1
            or d.get('manager_installed') or 'install_arrival' in d or d.get('external_copy')
            or d.get('old_manifest') or d.get('old_directory') != op.destination or d.get('relocation_approved')
            or not isinstance(reservation,dict) or reservation.get('path') != op.destination
            or any(type(reservation.get(k)) is not int for k in ('inode','mtime_ns'))):
        raise ValueError('Only a reserved, unregistered first installation can be adopted.')
    pub.album_journal(op, root, stage, dest, dest)
    if pub.present(stage):
        raise ValueError('Prepared album still exists. Preserve both locations.')
    return root, dest


def _review(op, config, actor, snapshot, *, lock=False):
    """Repeat catalog checks after hashing, under the association fence on confirmation."""
    root, dest = _paths(op, config)
    d = op.details
    pid, manifest = d['profile'], d['manifest']
    before = d['install_evidence']
    if (snapshot[1].st_mtime_ns != before['mtime_ns']
            or any(snapshot[2][v['name']].st_size != v['size'] for v in manifest)):
        raise ValueError('Directory time or file sizes differ from the recorded installation.')
    stages = MaintenanceEvent.objects.filter(kind='publication_stage', state='recorded',
        details__job=str(op.job_id), details__stage=op.source)
    profiles = Profile.objects.filter(pk=pid, enabled=True)
    albums = Publication.objects.filter(edition_id=op.job.edition_id, profile_id=pid)
    if lock:
        stages, profiles, albums = (qs.select_for_update() for qs in (stages,profiles,albums))
    journals = list(stages[:2])
    if len(journals) != 1 or journals[0].details.get('manifest') != manifest:
        raise ValueError('A unique matching stage journal is required.')
    journal = journals[0]
    # Alpha.5 did not collect file receipts. Never invent one or infer write permission.
    if 'stage_receipt' in journal.details:
        record = journal.details['stage_receipt']
        if (not isinstance(record,dict) or record.get('inode') != before['inode']
                or record.get('parent') != snapshot[0].st_ino or not isinstance(record.get('files'),dict)
                or record['files'].keys() != snapshot[2].keys()
                or not all(isinstance(v,str) and re.fullmatch('[0-9a-f]{64}',v) for v in record['files'].values())):
            raise ValueError('Original staging evidence is inconsistent.')
    album = albums.first()
    if (not profiles.exists() or not album or album.state in ('published','external')
            or any(album.details.get(k) for k in ('directory','manifest','previous_install','external_destination'))):
        raise ValueError('Profile disabled or previous publication requires review.')
    edition = pub._lock_sources(op.job.edition_id,config,{}, {}) if lock else op.job.edition
    tracks, selected, missing, conflicts, _ = pub.source_map(edition,config)
    entries = [v for v in manifest if v.get('track')]
    if (missing or conflicts or not tracks or len(entries) != len(tracks)
            or {v['track']: v['source_asset'] for v in entries} != {str(k):str(v.asset_id) for k,v in selected.items()}
            or root / pub.album_relative(edition,pid,config) != dest):
        raise ValueError('The current source selections, tracklist or destination changed.')
    if any(v.get('track') is None and v['name'] != 'cover.jpg' for v in manifest):
        raise ValueError('Unexpected non-track entry. Inspect the manifest.')
    pub.check_registration(root,dest,manifest)
    rows = Location.objects.filter(role='share',root=str(root),
        **retention.folder_prefix(str(dest.relative_to(root))+'/'))
    if lock:
        rows = rows.select_for_update(of=('self',))
    existing = {r.relative_path:r for r in rows.select_related('asset').order_by('pk')}
    targets = []
    for v in entries:
        rel = str((dest/v['name']).relative_to(root))
        naming.require_discoverable(rel,config)
        key = path_key('share',root,rel)
        info = snapshot[2][v['name']]
        loc = existing.pop(rel,None)
        if loc and (loc.managed or not loc.present or loc.path_key != key
                    or (loc.track_id and str(loc.track_id) != v['track'])
                    or (loc.asset_id and loc.asset.sha256 != v['sha256'])
                    or not observation_matches(info,loc.signature,loc.portable_signature)):
            raise ValueError('Existing catalog evidence conflicts with this adoption.')
        targets.append((v,rel,key,info,loc))
    if any(r.present for r in existing.values()):
        raise ValueError('Additional catalog placements require inspection.')
    pub._require_snapshot(dest,snapshot)
    evidence = [actor,op.pk,op.updated_at,op.details,op.job.updated_at,op.job.attempts,op.job.state,
                journal.pk,journal.updated_at,journal.details,album.pk,album.updated_at,album.details,
                pub._catalog_revision(edition,tracks,selected),pub._receipt(snapshot),
                snapshot[1].st_ctime_ns,sorted((n,i.st_ctime_ns) for n,i in snapshot[2].items()),
                [(r.pk,r.updated_at,r.generation,r.track_id,r.asset_id) if r else None for *_,r in targets]]
    revision = signing.Signer(salt='native.album.adoption').signature(
        json.dumps(evidence,sort_keys=True,default=str,separators=(',',':')))
    return revision, album, journal, targets


def preview(op, config, actor):
    _, dest = _paths(op,config)
    snapshot = pub._verified_album(dest,op.details['manifest'])
    return _review(op,config,actor,snapshot)[0]


def apply(op, config, actor, token):
    """Rehash outside the transaction. No file changes, job dispatch or profile success."""
    root, dest = _paths(op,config)
    with pub.destination_locks(dest,Path(op.source)):
        snapshot = pub._verified_album(dest,op.details['manifest'])
        try:
            _commit(op,config,actor,token,root,dest,snapshot)
        except IntegrityError as exc:
            raise ValueError('Catalog registration changed. Inspect the album again.') from exc


@transaction.atomic
def _commit(op,config,actor,token,root,dest,snapshot):
    control = Control.objects.select_for_update().get(pk=1)
    if not control.paused or Job.objects.filter(state='running').exists():
        raise ValueError('Pause and drain processing first.')
    if not staff_allowed(actor,config,reconciled=True):
        raise ValueError('Administrator access, settings or restore status changed. Inspect again.')
    job = Job.objects.select_for_update().get(pk=op.job_id)
    row = FileOperation.objects.select_for_update().get(pk=op.pk)
    if (row.job_id != job.pk or row.updated_at != op.updated_at or row.details != op.details
            or job.updated_at != op.job.updated_at or row.state != op.state
            or row.resource_key != op.resource_key or row.source != op.source or row.destination != op.destination
            or row.expected_sha256 != op.expected_sha256):
        raise ValueError('The operation, job or settings changed. Inspect again.')
    row.job = job
    association_guard.fence(decision=True)
    revision, album, journal, targets = _review(row,config,actor,snapshot,lock=True)
    if not constant_time_compare(revision,token):
        raise ValueError('The reviewed album changed. Inspect again.')
    copies = []
    for v,rel,key,info,loc in targets:
        asset,_ = AudioAsset.objects.get_or_create(sha256=v['sha256'], defaults={
            'size':v['size'],'technical':v['technical'],
            'quality':{'publication_derivative':True,'lossless':{'album_eligible':False},
                       'source_asset':v['source_asset']}})
        if asset.size != v['size']:
            raise ValueError('Recorded asset size differs from the verified file.')
        if not loc:
            loc = Location(role='share',root=str(root),relative_path=rel,path_key=key,
                stable_since=timezone.now(),last_scan=uuid.uuid4(),managed=False)
        loc.asset = asset
        loc.track_id = v['track']
        loc.signature, loc.portable_signature = signature(info), portable_signature(info)
        loc.save()
        copies.append((v['track'], v['source_asset'], asset.pk))
    from .placement_proof import inherit
    inherit(copies)
    journal.state = 'adopted'
    journal.save(update_fields=['state','updated_at'])
    row.details['adoption'] = {'actor':actor,'receipt':pub._receipt(snapshot),'journal':journal.pk}
    row.state = 'cancelled'
    row.save(update_fields=['details','state','updated_at'])
    message = 'Adopted existing files without write permission. Retry individually to compare external audio.'
    pub.state(album,'conflict',error=message)
    job.step = 'publication_adopted'
    job.state, job.error, job.finished_at = 'blocked', message, timezone.now()
    job.save(update_fields=['state','step','error','finished_at','updated_at'])
    Event.objects.create(job=job,kind='album_adopted',message=message,
        data={'operation':str(row.pk),'actor':actor,'profile':album.profile_id})
    if pub.present(Path(row.source)):
        raise ValueError('Stage reappeared during adoption.')
    pub._require_snapshot(dest,snapshot)
